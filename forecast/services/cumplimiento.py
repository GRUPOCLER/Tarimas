"""Cumplimiento del plan: lo que Planeacion dejo como plan (forecast oficial del mes + ajustes aprobados al inicio del mes)
contra lo realmente facturado, por canal (area / unidad de negocio). Se mide en piezas y en pesos, y tambien si la venta
corresponde a los productos planeados (mezcla). Solo lectura."""
import os
from collections import defaultdict
from datetime import datetime
from sqlalchemy import select, func, and_
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.models import ForecastCorrida, ForecastValor, Venta, Ajuste
from forecast.services import forecast
from forecast.services.util import ultimo_mes_cerrado, sumar_meses, rango_periodos

TOL = float(os.getenv("CUMPLIMIENTO_TOL", "0.05"))        # holgura para dar por cumplida una meta (5 %)
MEZCLA = float(os.getenv("CUMPLIMIENTO_MEZCLA", "0.80"))  # parte de las piezas planeadas que si se vendieron para decir que la mezcla coincide

ESTADOS = {
    "cumplio": "Cumplió el plan (piezas, pesos y productos)",
    "supero": "Superó el plan",
    "mezcla_distinta": "Alcanzó el monto con otra mezcla de productos",
    "debajo": "Por debajo del plan",
    "sin_plan": "Sin plan",
}


def clasificar(plan_q: float, real_q: float, plan_m: float, real_m: float, cubierto_q: float) -> dict:
    """Las tres situaciones: (1) monto alcanzado con otros productos, (2) plan cumplido en piezas y pesos, (3) monto superado."""
    if plan_m <= 0 and plan_q <= 0:
        return {"estado": "sin_plan", "cumpl_q": None, "cumpl_m": None, "mezcla": None}
    cq = real_q / plan_q if plan_q > 0 else None
    cm = real_m / plan_m if plan_m > 0 else None
    mezcla = cubierto_q / plan_q if plan_q > 0 else None
    if cm is None:
        estado = "debajo" if (cq or 0) < 1 - TOL else "cumplio"
    elif cm < 1 - TOL:
        estado = "debajo"
    elif (cq is not None and cq < 1 - TOL) or (mezcla is not None and mezcla < MEZCLA):
        estado = "mezcla_distinta"
    elif cm > 1 + TOL:
        estado = "supero"
    else:
        estado = "cumplio"
    return {"estado": estado, "cumpl_q": cq, "cumpl_m": cm, "mezcla": mezcla}


async def _corridas(db) -> dict:
    """Corrida de referencia por mes: la oficial; si no hubo, la primera del mes (nunca una recalculada despues)."""
    out = {}
    for c in (await db.execute(select(ForecastCorrida).order_by(ForecastCorrida.id))).scalars():
        if c.ultimo_mes_cerrado not in out or (c.oficial and not out[c.ultimo_mes_cerrado].oficial):
            out[c.ultimo_mes_cerrado] = c
    return out


async def celdas(db: AsyncSession, fin: str = None, meses: int = 1, corte: str = "inicio", canales=None) -> dict:
    """Una celda por (mes, sku, canal) con plan, forecast estadistico y real. corte='inicio': solo cuentan los ajustes aprobados
    hasta el primer dia del mes planeado (el plan con el que arranco el mes); 'final': todos los aprobados."""
    hasta = ultimo_mes_cerrado()
    fin = min(fin or hasta, hasta)
    meses = max(1, min(12, int(meses)))
    periodos = rango_periodos(sumar_meses(fin, -(meses - 1)), fin)
    corridas = await _corridas(db)
    precio = await forecast.precios_reales(db)
    out, sin_forecast = [], []
    for per in periodos:
        c = corridas.get(sumar_meses(per, -1))
        if not c:
            sin_forecast.append(per)
            continue
        fc = {}
        fq = select(ForecastValor.sku, ForecastValor.canal, ForecastValor.p50).where(and_(ForecastValor.corrida_id == c.id, ForecastValor.periodo == per))
        for s, ca, v in (await db.execute(fq)).all():
            fc[(s, ca)] = float(v or 0)
        if not fc:
            sin_forecast.append(per)       # los valores de esa corrida ya se depuraron
            continue
        tope = datetime(int(per[:4]), int(per[5:7]), 1, 23, 59, 59) if corte == "inicio" else None
        from forecast.services.forecast import ajustes_vigentes
        aj = {(k[0], k[1]): a for k, a in (await ajustes_vigentes(db, periodo=per, corte=tope)).items()}
        rq = select(Venta.sku, Venta.canal, func.sum(Venta.cantidad), func.sum(Venta.monto)).where(Venta.periodo == per).group_by(Venta.sku, Venta.canal)
        real = {(s, ca): (float(q or 0), float(mo or 0)) for s, ca, q, mo in (await db.execute(rq)).all()}
        for k in set(fc) | set(real) | set(aj):
            if canales is not None and k[1] not in canales:
                continue
            a = aj.get(k)
            est = fc.get(k, 0.0)
            plan_q = float(a.cantidad) if a else est
            rq_, rm_ = real.get(k, (0.0, 0.0))
            p = precio(k[0])
            out.append({"periodo": per, "sku": k[0], "canal": k[1], "estadistico": est, "plan_q": plan_q, "plan_m": plan_q * p, "est_m": est * p,
                        "real_q": rq_, "real_m": rm_, "ajuste": a})
    return {"periodos": periodos, "celdas": out, "sin_forecast": sin_forecast, "corte": corte}


def _acumular(g: dict, x: dict):
    rq, rm = max(x["real_q"], 0.0), max(x["real_m"], 0.0)
    g["plan_q"] += x["plan_q"]; g["plan_m"] += x["plan_m"]
    g["real_q"] += x["real_q"]; g["real_m"] += x["real_m"]
    g["cubierto_q"] += min(x["plan_q"], rq)
    g["cubierto_m"] += min(x["plan_m"], rm)
    g["fuera_plan_m"] += max(0.0, x["real_m"] - x["plan_m"])
    g["error_q"] += abs(x["real_q"] - x["plan_q"])
    g["error_est_q"] += abs(x["real_q"] - x["estadistico"])
    g["est_q"] += x["estadistico"]
    if x["ajuste"] is not None:
        g["ajustes"] += 1
        g["suben"] += x["plan_q"] > x["estadistico"] + 1e-9
        g["bajan"] += x["plan_q"] < x["estadistico"] - 1e-9


def _vacio():
    return {k: 0.0 for k in ("plan_q", "plan_m", "real_q", "real_m", "cubierto_q", "cubierto_m", "fuera_plan_m", "error_q", "error_est_q", "est_q", "ajustes", "suben", "bajan")}


def _cerrar(nombre: str, g: dict) -> dict:
    k = clasificar(g["plan_q"], g["real_q"], g["plan_m"], g["real_m"], g["cubierto_q"])
    wape = g["error_q"] / g["real_q"] if g["real_q"] > 0 else None
    wape_est = g["error_est_q"] / g["real_q"] if g["real_q"] > 0 else None
    return {"canal": nombre, "estado": k["estado"], "estado_txt": ESTADOS[k["estado"]],
            "plan_q": round(g["plan_q"], 1), "real_q": round(g["real_q"], 1), "cumpl_q": None if k["cumpl_q"] is None else round(k["cumpl_q"], 4),
            "plan_m": round(g["plan_m"], 2), "real_m": round(g["real_m"], 2), "cumpl_m": None if k["cumpl_m"] is None else round(k["cumpl_m"], 4),
            "mezcla": None if k["mezcla"] is None else round(k["mezcla"], 4),
            "cubierto_q": round(g["cubierto_q"], 1), "cubierto_m": round(g["cubierto_m"], 2), "fuera_plan_m": round(g["fuera_plan_m"], 2),
            "exactitud": None if wape is None else round(max(0.0, 1 - wape), 4), "wape": None if wape is None else round(wape, 4),
            "wape_estadistico": None if wape_est is None else round(wape_est, 4),
            "ajustes": int(g["ajustes"]), "suben": int(g["suben"]), "bajan": int(g["bajan"]),
            "mejora_ajustes": None if wape is None or not g["ajustes"] else round(wape_est - wape, 4)}


def _lecturas(total: dict, canales: list, meses: int) -> list:
    pesos = lambda n: f"${n / 1e6:,.1f} M" if abs(n) >= 1e6 else f"${n / 1e3:,.0f} mil" if abs(n) >= 1e3 else f"${n:,.0f}"
    lect = []
    if total["plan_q"] <= 0 and total["plan_m"] <= 0:
        return ["No hay plan de ese periodo con qué comparar: hace falta un forecast calculado el mes anterior."]
    lect.append(f"Se planearon {total['plan_q']:,.0f} piezas ({pesos(total['plan_m'])}) y se vendieron {total['real_q']:,.0f} ({pesos(total['real_m'])}): "
                f"{(total['cumpl_q'] or 0) * 100:.0f} % en piezas y {(total['cumpl_m'] or 0) * 100:.0f} % en pesos.")
    if total["mezcla"] is not None:
        lect.append(f"De las piezas planeadas, {total['mezcla'] * 100:.0f} % corresponde a productos que sí se vendieron; el resto del monto vino de otros productos o de ventas no planeadas ({pesos(total['fuera_plan_m'])}).")
    for est, txt in (("mezcla_distinta", "Alcanzaron el monto con otra mezcla de productos"), ("supero", "Superaron el plan"), ("debajo", "Quedaron por debajo del plan")):
        n = [c["canal"] for c in canales if c["estado"] == est]
        if n:
            lect.append(f"{txt} ({len(n)}): {', '.join(n[:5])}{'…' if len(n) > 5 else ''}.")
    if total["ajustes"]:
        m = total["mejora_ajustes"]
        if m is not None:
            lect.append(f"Planeación modificó {total['ajustes']} ajustes ({total['suben']} al alza, {total['bajan']} a la baja); "
                        + (f"en conjunto redujeron el error {m * 100:.1f} puntos contra el forecast estadístico." if m > 0 else f"en conjunto aumentaron el error {abs(m) * 100:.1f} puntos: conviene revisar en qué se basaron."))
    return lect


async def resumen(db: AsyncSession, fin: str = None, meses: int = 1, corte: str = "inicio", canales=None) -> dict:
    d = await celdas(db, fin, meses, corte, canales)
    por = defaultdict(_vacio)
    tot = _vacio()
    por_mes = defaultdict(_vacio)
    for x in d["celdas"]:
        _acumular(por[x["canal"]], x)
        _acumular(tot, x)
        _acumular(por_mes[x["periodo"]], x)
    canales_out = sorted((_cerrar(c, g) for c, g in por.items()), key=lambda r: -r["plan_m"])
    total = _cerrar("Total", tot)
    mes_out = [{"periodo": p, **{k: v for k, v in _cerrar(p, por_mes[p]).items() if k in ("plan_q", "real_q", "cumpl_q", "plan_m", "real_m", "cumpl_m", "estado")}} for p in d["periodos"] if p in por_mes]
    return {"periodos": d["periodos"], "sin_forecast": d["sin_forecast"], "corte": d["corte"], "tolerancia": TOL, "umbral_mezcla": MEZCLA,
            "estados": ESTADOS, "total": total, "canales": canales_out, "meses": mes_out, "lecturas": _lecturas(total, canales_out, len(d["periodos"]))}


SIN_VENDEDOR = "Sin vendedor"
SIN_HISTORIAL = "Plan sin historial de vendedor"


async def por_dimension(db: AsyncSession, dim: str, fin: str = None, meses: int = 1, corte: str = "inicio", canales=None) -> dict:
    """Cumplimiento por categoria de producto o por vendedor.
    Categoria: se agrupa el plan de cada (mes, sku, canal) segun la categoria del producto.
    Vendedor: el plan se hace por sku y canal, no por vendedor, asi que a cada vendedor se le asigna la parte del plan de cada
    (sku, canal) que le corresponde por su participacion en las ventas de los 12 meses anteriores a ese mes. Es una referencia, no una meta firmada."""
    if dim not in ("categoria", "vendedor"):
        raise ValueError("dim")
    d = await celdas(db, fin, meses, corte, canales)
    por = defaultdict(_vacio)
    tot = _vacio()
    if dim == "categoria":
        from forecast.models import Producto
        cat = {s: (c or "Sin categoría") for s, c in (await db.execute(select(Producto.sku, Producto.categoria))).all()}
        for x in d["celdas"]:
            _acumular(por[cat.get(x["sku"], "Sin categoría")], x)
            _acumular(tot, x)
    else:
        per_ok = [p for p in d["periodos"] if p not in d["sin_forecast"]]
        if per_ok:
            ini = sumar_meses(min(per_ok), -12)
            q = select(Venta.periodo, Venta.sku, Venta.canal, Venta.vendedor, func.sum(Venta.cantidad), func.sum(Venta.monto)).where(
                and_(Venta.periodo >= ini, Venta.periodo <= max(per_ok))).group_by(Venta.periodo, Venta.sku, Venta.canal, Venta.vendedor)
            if canales is not None:
                q = q.where(Venta.canal.in_(list(canales)))
            ventas = defaultdict(list)       # (sku, canal) -> [(periodo, vendedor, cant, monto)]
            for per, sku, canal, v, cant, mo in (await db.execute(q)).all():
                ventas[(sku, canal)].append((per, (v or "").strip() or SIN_VENDEDOR, float(cant or 0), float(mo or 0)))
            for x in d["celdas"]:
                hist = ventas.get((x["sku"], x["canal"]), [])
                per = x["periodo"]
                ini_c = sumar_meses(per, -12)
                base = defaultdict(float)
                for p, v, cant, _mo in hist:
                    if ini_c <= p < per and cant > 0:
                        base[v] += cant
                total_b = sum(base.values())
                real = defaultdict(lambda: [0.0, 0.0])
                for p, v, cant, mo in hist:
                    if p == per:
                        real[v][0] += cant; real[v][1] += mo
                if total_b <= 0 and x["plan_q"] > 0:     # plan sin historial de nadie: queda aparte para no esconderlo
                    y = {"plan_q": x["plan_q"], "plan_m": x["plan_m"], "estadistico": x["estadistico"], "real_q": 0.0, "real_m": 0.0, "ajuste": None}
                    _acumular(por[SIN_HISTORIAL], y); _acumular(tot, y)
                for v in set(real) | set(base):
                    sh = base.get(v, 0.0) / total_b if total_b > 0 else 0.0
                    rq_, rm_ = real.get(v, (0.0, 0.0))
                    y = {"plan_q": x["plan_q"] * sh, "plan_m": x["plan_m"] * sh, "estadistico": x["estadistico"] * sh, "real_q": rq_, "real_m": rm_, "ajuste": None}
                    _acumular(por[v], y); _acumular(tot, y)
    filas = sorted((_cerrar(n, g) for n, g in por.items() if g["plan_q"] > 0 or g["real_q"] > 0), key=lambda r: -(r["plan_m"] + r["real_m"]))
    for f in filas:
        f["nombre"] = f.pop("canal")
    total = _cerrar("Total", tot)
    lect = []
    if filas:
        mejores = [f for f in filas if f["cumpl_m"] is not None and f["plan_m"] > 0]
        if len(mejores) > 1:
            lo = min(mejores, key=lambda f: f["cumpl_m"]); hi = max(mejores, key=lambda f: f["cumpl_m"])
            lect.append(f"Mayor cumplimiento en pesos: {hi['nombre']} ({hi['cumpl_m'] * 100:.0f} %). Menor: {lo['nombre']} ({lo['cumpl_m'] * 100:.0f} %).")
        fuera = [f for f in filas if f["fuera_plan_m"] > 0]
        if fuera:
            m = max(fuera, key=lambda f: f["fuera_plan_m"])
            lect.append(f"La mayor venta fuera de plan está en {m['nombre']}: ${m['fuera_plan_m'] / 1000:,.0f} mil.")
    if dim == "vendedor":
        lect.append("El plan se hace por producto y canal; aquí se reparte entre vendedores según lo que vendió cada uno en los 12 meses anteriores. Úsalo para ubicar con quién conversar, no como meta individual.")
    return {"dim": dim, "periodos": d["periodos"], "sin_forecast": d["sin_forecast"], "corte": d["corte"], "total": total, "filas": filas[:300], "lecturas": lect}


async def detalle(db: AsyncSession, canal: str, fin: str = None, meses: int = 1, corte: str = "inicio", limite: int = 300) -> dict:
    d = await celdas(db, fin, meses, corte, {canal})
    por = {}
    for x in d["celdas"]:
        g = por.setdefault(x["sku"], {"sku": x["sku"], "plan_q": 0.0, "estadistico": 0.0, "real_q": 0.0, "plan_m": 0.0, "real_m": 0.0, "ajuste": None})
        g["plan_q"] += x["plan_q"]; g["estadistico"] += x["estadistico"]; g["real_q"] += x["real_q"]; g["plan_m"] += x["plan_m"]; g["real_m"] += x["real_m"]
        if x["ajuste"] is not None:
            g["ajuste"] = x["ajuste"]
    filas = []
    for g in por.values():
        if g["plan_q"] <= 0 and g["real_q"] <= 0 and g["real_m"] <= 0:
            continue
        if g["plan_q"] <= 0:
            est = "no_planeado"
        elif g["real_q"] >= g["plan_q"] * (1 + TOL):
            est = "excedido"
        elif g["real_q"] >= g["plan_q"] * (1 - TOL):
            est = "cumplido"
        elif g["real_q"] <= 0:
            est = "sin_venta"
        else:
            est = "faltante"
        a = g["ajuste"]
        filas.append({"sku": g["sku"], "estado": est, "plan_q": round(g["plan_q"], 1), "estadistico": round(g["estadistico"], 1), "real_q": round(g["real_q"], 1),
                      "dif_q": round(g["real_q"] - g["plan_q"], 1), "plan_m": round(g["plan_m"], 2), "real_m": round(g["real_m"], 2), "dif_m": round(g["real_m"] - g["plan_m"], 2),
                      "ajustado": a is not None, "motivo": a.motivo if a else None, "categoria": a.categoria if a else None, "referencia": a.referencia if a else None, "ajusto": a.creado_por if a else None})
    filas.sort(key=lambda f: -abs(f["dif_m"]))
    from forecast.models import Producto
    desc = {p.sku: p.descripcion for p in (await db.execute(select(Producto.sku, Producto.descripcion).where(Producto.sku.in_([f["sku"] for f in filas[:limite]])))).all()} if filas else {}
    for f in filas:
        f["descripcion"] = desc.get(f["sku"], "")
    return {"canal": canal, "periodos": d["periodos"], "total": len(filas), "filas": filas[:limite],
            "no_planeado_m": round(sum(f["real_m"] for f in filas if f["estado"] == "no_planeado"), 2)}
