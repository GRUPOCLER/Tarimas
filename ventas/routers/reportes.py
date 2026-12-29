import re
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import CatProducto, Meta, ReglaExclusion, Usuario
from ventas.auth import usuario_actual
from ventas.services import ventas, odoo
from ventas.services import contexto as cx

router = APIRouter()


async def _contexto(db, periodo, vendedor, u, notas, equipo=None):
    cx.validar_periodo(periodo)
    vendedor = cx.vendedor_efectivo(u, vendedor)
    cat, reglas = await cx.catalogo_y_reglas(db)
    lineas = (await cx.cargar_meses([periodo], vendedor, notas, cx.alcance_equipo(u, equipo)))[periodo]
    return vendedor, cat, reglas, lineas


@router.get("/cumplimiento")
async def cumplimiento(periodo: str, vendedor: str = None, equipo: str = None, notas_credito: bool = True,
                       db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    vendedor, cat, reglas, lineas = await _contexto(db, periodo, vendedor, u, notas_credito, equipo)
    res = ventas.calcular(lineas, cat, reglas)
    metas = {m.vendedor: float(m.monto) for m in (await db.execute(select(Meta).where(Meta.periodo == periodo))).scalars()}
    filas = []
    for nombre in sorted(set(res["vendedores"]) | ({vendedor} if vendedor else set(metas) if (u.rol != "vendedor" and not equipo) else set())):
        v = res["vendedores"].get(nombre, {"monto": 0.0, "piezas": 0.0, "monto_marcado": 0.0})
        meta = metas.get(nombre)
        filas.append({"vendedor": nombre, "meta": meta, "venta": round(v["monto"], 2), "piezas": round(v["piezas"], 2),
                      "cumplimiento": round(v["monto"] / meta, 4) if meta else None,
                      "monto_marcado": round(v["monto_marcado"], 2),
                      "cumplimiento_sin_marcado": round((v["monto"] - v["monto_marcado"]) / meta, 4) if meta else None,
                      "faltante": round(max(meta - v["monto"], 0), 2) if meta else None})
    # Agrupado por equipo de ventas: la meta del equipo es la suma de las metas de sus vendedores (equipo principal = donde mas vende).
    principal = {}
    for nombre_e, e in res["equipos"].items():
        for nombre_v, d in e["vendedores"].items():
            if nombre_v not in principal or d["monto"] > principal[nombre_v][1]:
                principal[nombre_v] = (nombre_e, d["monto"])
    por_equipo = {}
    for f in filas:
        eq = principal.get(f["vendedor"], (ventas.SIN_EQUIPO, 0))[0]
        por_equipo.setdefault(eq, []).append(f)
    equipos = []
    for nombre_e in sorted(set(res["equipos"]) | set(por_equipo)):
        e = res["equipos"].get(nombre_e, {"monto": 0.0, "piezas": 0.0, "monto_marcado": 0.0})
        mi = por_equipo.get(nombre_e, [])
        meta = sum(f["meta"] or 0 for f in mi) or None
        equipos.append({"equipo": nombre_e, "meta": meta, "venta": round(e["monto"], 2), "piezas": round(e["piezas"], 2),
                        "cumplimiento": round(e["monto"] / meta, 4) if meta else None, "monto_marcado": round(e["monto_marcado"], 2),
                        "cumplimiento_sin_marcado": round((e["monto"] - e["monto_marcado"]) / meta, 4) if meta else None,
                        "faltante": round(max(meta - e["monto"], 0), 2) if meta else None, "vendedores": mi})
    equipos.sort(key=lambda x: -x["venta"])
    return {"periodo": periodo, "equipos": equipos, "criterio": "fecha de factura, subtotal sin IVA, facturas publicadas (sin borrador ni canceladas), sin producto anticipo" + (", con notas de crédito" if notas_credito else ", sin notas de crédito"),
            "filas": filas, "excluido": res["excluido"], "codigos_sin_categoria": res["codigos_sin_categoria"]}


@router.get("/ytd")
async def ytd(corte: str = None, vendedor: str = None, equipo: str = None, notas_credito: bool = True,
              db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    """Acumulado del anio a la fecha de corte (1-ene a `corte`, inclusive; por defecto hoy) contra el mismo tramo del anio anterior.
    Meta YTD = metas de los meses completos + la del mes del corte prorrateada por dias naturales."""
    import calendar
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    hoy = datetime.now(ZoneInfo("America/Mexico_City")).date()
    try:
        c = date.fromisoformat(corte) if corte else hoy
    except ValueError:
        raise HTTPException(400, "El corte debe ser AAAA-MM-DD.")
    if c > hoy:
        raise HTTPException(400, "El corte no puede ser una fecha futura.")
    ca = ventas.corte_anterior(c)
    vendedor, equipo = cx.vendedor_efectivo(u, vendedor), cx.alcance_equipo(u, equipo)
    cat, reglas = await cx.catalogo_y_reglas(db)
    # (anio, mes) que hay que leer: el anio actual hasta el mes del corte y todo el anio anterior (para la grafica y la proyeccion)
    pedidos = [(c.year, m) for m in range(1, c.month + 1)] + [(c.year - 1, m) for m in range(1, 13)]
    por_mes = await cx.cargar_meses([f"{a:04d}-{m:02d}" for a, m in pedidos], vendedor, notas_credito)
    leidas = {(a, m): por_mes[f"{a:04d}-{m:02d}"] for a, m in pedidos}
    nuevo_v = lambda: {"act": [0.0] * 13, "ant": [0.0] * 13, "ytd": 0.0, "ytd_ant": 0.0, "pzs": 0.0, "pzs_ant": 0.0, "eq": {}}
    V = {}
    EQ = {"act": {}, "ant": {}}
    excl = {}

    def sumar(res, anio_act, m, parte):
        """parte: 'mes' (mes completo, grafica) y/o 'ytd' (tramo hasta el corte)."""
        for nom, d in res["vendedores"].items():
            v = V.setdefault(nom, nuevo_v())
            if "mes" in parte:
                v["act" if anio_act else "ant"][m] += d["monto"]
            if "ytd" in parte:
                v["ytd" if anio_act else "ytd_ant"] += d["monto"]
                v["pzs" if anio_act else "pzs_ant"] += d["piezas"]
        if "ytd" in parte:
            for en, e in res["equipos"].items():
                EQ["act" if anio_act else "ant"][en] = EQ["act" if anio_act else "ant"].get(en, 0.0) + e["monto"]
                if anio_act:
                    for nom, d in e["vendedores"].items():
                        V.setdefault(nom, nuevo_v())["eq"][en] = V[nom]["eq"].get(en, 0.0) + d["monto"]
        if anio_act and "ytd" in parte:
            for k, x in res["excluido"].items():
                y = excl.setdefault(k, {"lineas": 0, "monto": 0.0}); y["lineas"] += x["lineas"]; y["monto"] += x["monto"]

    for (a, m), lin in leidas.items():
        actual = a == c.year
        corte_mes = (c if actual else ca)
        if m < corte_mes.month:
            sumar(ventas.calcular(ventas.filtrar_equipo(lin, equipo), cat, reglas), actual, m, ("mes", "ytd"))
        elif m == corte_mes.month:
            lin = ventas.filtrar_equipo(lin, equipo)
            cut = ventas.calcular(ventas.hasta_corte(lin, corte_mes.isoformat()), cat, reglas)
            sumar(cut, actual, m, ("mes", "ytd") if actual else ("ytd",))
            if not actual:
                sumar(ventas.calcular(lin, cat, reglas), False, m, ("mes",))
        else:   # meses posteriores al corte: solo anio anterior, para grafica y proyeccion
            sumar(ventas.calcular(ventas.filtrar_equipo(lin, equipo), cat, reglas), actual, m, ("mes",))
    metas = {}
    for mt in (await db.execute(select(Meta).where(Meta.periodo.like(f"{c.year}-%")))).scalars():
        metas.setdefault(mt.vendedor, {})[int(mt.periodo[5:7])] = float(mt.monto)
    dias_mes = calendar.monthrange(c.year, c.month)[1]
    dias_anio = 366 if calendar.isleap(c.year) else 365
    dia_anio = c.timetuple().tm_yday
    todos = set(V) | (set(metas) if (u.rol != "vendedor" and not equipo) else set()) | ({vendedor} if vendedor else set())
    filas = []
    for nom in sorted(todos):
        v = V.get(nom) or nuevo_v()
        mm = metas.get(nom)
        meta_ytd = (sum(x for k, x in mm.items() if k < c.month) + mm.get(c.month, 0.0) * c.day / dias_mes) if mm else None
        meta_anual = sum(mm.values()) if mm else None
        ant_total = sum(v["ant"][1:])
        if v["ytd_ant"] > 0:
            proy, metodo = v["ytd"] + max(ant_total - v["ytd_ant"], 0) * v["ytd"] / v["ytd_ant"], "estacional"
        else:
            proy, metodo = (v["ytd"] / dia_anio * dias_anio if v["ytd"] else 0.0), "ritmo"
        eq_p = max(v["eq"], key=v["eq"].get) if v["eq"] else ventas.SIN_EQUIPO
        filas.append({"vendedor": nom, "equipo": eq_p, "venta_ytd": round(v["ytd"], 2), "venta_ytd_anterior": round(v["ytd_ant"], 2),
                      "dif": round(v["ytd"] - v["ytd_ant"], 2), "var": round(v["ytd"] / v["ytd_ant"] - 1, 4) if v["ytd_ant"] > 0 else None,
                      "piezas_ytd": round(v["pzs"], 2), "piezas_ytd_anterior": round(v["pzs_ant"], 2),
                      "meta_ytd": round(meta_ytd, 2) if meta_ytd is not None else None, "meta_anual": round(meta_anual, 2) if meta_anual is not None else None,
                      "cumplimiento": round(v["ytd"] / meta_ytd, 4) if meta_ytd else None,
                      "proyeccion": round(proy, 2), "metodo_proyeccion": metodo,
                      "cumplimiento_proyectado": round(proy / meta_anual, 4) if meta_anual else None,
                      "mensual": [{"mes": m, "actual": round(v["act"][m], 2) if m <= c.month else None, "anterior": round(v["ant"][m], 2)} for m in range(1, 13)]})
    filas.sort(key=lambda f: -f["venta_ytd"])
    equipos = []
    for en in sorted(set(EQ["act"]) | set(EQ["ant"]) | {f["equipo"] for f in filas}):
        mi = [f for f in filas if f["equipo"] == en]
        a_, b_ = EQ["act"].get(en, 0.0), EQ["ant"].get(en, 0.0)
        meta = sum(f["meta_ytd"] or 0 for f in mi) or None
        equipos.append({"equipo": en, "venta_ytd": round(a_, 2), "venta_ytd_anterior": round(b_, 2), "dif": round(a_ - b_, 2),
                        "var": round(a_ / b_ - 1, 4) if b_ > 0 else None, "meta_ytd": round(meta, 2) if meta else None,
                        "cumplimiento": round(a_ / meta, 4) if meta else None, "vendedores": mi})
    equipos.sort(key=lambda e: -e["venta_ytd"])
    tot_a, tot_b = sum(f["venta_ytd"] for f in filas), sum(f["venta_ytd_anterior"] for f in filas)
    tot_meta = sum(f["meta_ytd"] or 0 for f in filas) or None
    return {"corte": c.isoformat(), "corte_anterior": ca.isoformat(), "dias_transcurridos": dia_anio,
            "total": {"venta_ytd": round(tot_a, 2), "venta_ytd_anterior": round(tot_b, 2), "dif": round(tot_a - tot_b, 2),
                      "var": round(tot_a / tot_b - 1, 4) if tot_b > 0 else None, "meta_ytd": round(tot_meta, 2) if tot_meta else None,
                      "cumplimiento": round(tot_a / tot_meta, 4) if tot_meta else None,
                      "proyeccion": round(sum(f["proyeccion"] for f in filas), 2)},
            "equipos": equipos, "filas": filas, "excluido": excl,
            "criterio": f"1-ene al {c.isoformat()} contra 1-ene al {ca.isoformat()}; fecha de factura, subtotal sin IVA, facturas publicadas, sin anticipos"
                        + (", con notas de crédito" if notas_credito else ", sin notas de crédito")
                        + ". Meta del mes del corte prorrateada por días naturales."}


@router.get("/ytd-detalle")
async def ytd_detalle(agrupar: str = "marca", corte: str = None, vendedor: str = None, equipo: str = None, notas_credito: bool = True,
                      db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    """YTD por mes, codigo, cliente, tipo, marca, division o grupo: unidades y venta de los dos anios completos anteriores, del mismo tramo
    del anio anterior y del tramo de este anio, con pareto e incrementos. Todas las vistas salen de las mismas lineas, asi que suman igual."""
    from datetime import date, datetime
    from zoneinfo import ZoneInfo
    if agrupar not in ventas.DIMENSIONES:
        raise HTTPException(400, "Agrupar por: " + ", ".join(ventas.DIMENSIONES) + ".")
    hoy = datetime.now(ZoneInfo("America/Mexico_City")).date()
    try:
        c = date.fromisoformat(corte) if corte else hoy
    except ValueError:
        raise HTTPException(400, "El corte debe ser AAAA-MM-DD.")
    if c > hoy:
        raise HTTPException(400, "El corte no puede ser una fecha futura.")
    ca = ventas.corte_anterior(c)
    vendedor, equipo = cx.vendedor_efectivo(u, vendedor), cx.alcance_equipo(u, equipo)
    cat, reglas = await cx.catalogo_y_reglas(db)
    pedidos = [(c.year - 2, m) for m in range(1, 13)] + [(c.year - 1, m) for m in range(1, 13)] + [(c.year, m) for m in range(1, c.month + 1)]
    por_mes = await cx.cargar_meses([f"{a:04d}-{m:02d}" for a, m in pedidos], vendedor, notas_credito, equipo)
    acum = {}
    # cubetas: 0 = anio -2 completo, 1 = anio -1 completo, 2 = anio -1 hasta el corte, 3 = este anio hasta el corte
    for a, m in pedidos:
        lin = por_mes[f"{a:04d}-{m:02d}"]
        if a == c.year - 2:
            ventas.acumular_por(acum, lin, cat, reglas, agrupar, m, (0,))
        elif a == c.year - 1:
            ventas.acumular_por(acum, lin, cat, reglas, agrupar, m, (1,))
            if m < ca.month:
                ventas.acumular_por(acum, lin, cat, reglas, agrupar, m, (2,))
            elif m == ca.month:
                ventas.acumular_por(acum, ventas.hasta_corte(lin, ca.isoformat()), cat, reglas, agrupar, m, (2,))
        else:
            ventas.acumular_por(acum, lin if m < c.month else ventas.hasta_corte(lin, c.isoformat()), cat, reglas, agrupar, m, (3,))
    inc = lambda a, b: round(a / b - 1, 4) if b else None
    filas = []
    for k, a in acum.items():
        v, un = a["v"], a["u"]
        filas.append({"clave": k, "u": [round(x, 2) for x in un], "v": [round(x, 2) for x in v], "total_u": round(un[0] + un[1] + un[3], 2),
                      "total_v": round(v[0] + v[1] + v[3], 2), "inc_completo": inc(v[1], v[0]), "inc_ytd": inc(v[3], v[2])})
    filas.sort(key=lambda f: (f["clave"] if agrupar == "mes" else -f["total_v"], f["clave"]))
    tv = sum(f["total_v"] for f in filas)
    acu = 0.0
    for f in filas:
        f["pct"] = round(f["total_v"] / tv, 4) if tv else None
        acu += f["total_v"]; f["pct_acum"] = round(acu / tv, 4) if tv else None
    tot_v = [round(sum(f["v"][i] for f in filas), 2) for i in range(4)]
    tot_u = [round(sum(f["u"][i] for f in filas), 2) for i in range(4)]
    return {"corte": c.isoformat(), "corte_anterior": ca.isoformat(), "agrupar": agrupar, "anios": [c.year - 2, c.year - 1, c.year],
            "total": {"u": tot_u, "v": tot_v, "total_v": round(tv, 2), "total_u": round(tot_u[0] + tot_u[1] + tot_u[3], 2),
                      "inc_completo": inc(tot_v[1], tot_v[0]), "inc_ytd": inc(tot_v[3], tot_v[2])},
            "filas": filas,
            "criterio": f"Unidades y venta sin IVA por fecha de factura; facturas publicadas, sin anticipos, {'con' if notas_credito else 'sin'} notas de crédito. "
                        f"YTD = 1-ene al {c.isoformat()} (año anterior: al {ca.isoformat()}). Total = {c.year - 2} + {c.year - 1} + YTD {c.year}."}


@router.get("/clientes-zona")
async def clientes_zona(periodo_a: str, periodo_b: str, vendedor: str = None, equipo: str = None, notas_credito: bool = True,
                        db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    out, cat_res = {}, {}
    for clave, per in (("a", periodo_a), ("b", periodo_b)):
        vendedor_f, cat, reglas, lineas = await _contexto(db, per, vendedor, u, notas_credito, equipo)
        cat_res[clave] = ventas.calcular(lineas, cat, reglas)
    filas = {}
    for clave in ("a", "b"):
        for v in cat_res[clave]["vendedores"].values():
            for cid, c in v["clientes"].items():
                f = filas.setdefault(cid, {"cliente": c["cliente"], "zona": ventas.zona_de(c["etiquetas"]),
                                           "piezas_a": 0.0, "piezas_b": 0.0, "monto_a": 0.0, "monto_b": 0.0})
                f["piezas_" + clave] += c["piezas"]; f["monto_" + clave] += c["monto"]
    lista = []
    for f in filas.values():
        f["estado"] = "Nuevo" if f["monto_a"] == 0 and f["monto_b"] > 0 else "Sin compra" if f["monto_b"] == 0 and f["monto_a"] > 0 else "Compra en ambos"
        f["dif_monto"] = round(f["monto_b"] - f["monto_a"], 2)
        f["var_monto"] = round(f["monto_b"] / f["monto_a"] - 1, 4) if f["monto_a"] else None
        for k in ("piezas_a", "piezas_b", "monto_a", "monto_b"):
            f[k] = round(f[k], 2)
        lista.append(f)
    lista.sort(key=lambda f: (f["zona"], -f["monto_b"]))
    resumen = {"clientes_a": sum(1 for f in lista if f["monto_a"] > 0), "clientes_b": sum(1 for f in lista if f["monto_b"] > 0),
               "nuevos": sum(1 for f in lista if f["estado"] == "Nuevo"), "sin_compra": sum(1 for f in lista if f["estado"] == "Sin compra")}
    return {"periodo_a": periodo_a, "periodo_b": periodo_b, "resumen": resumen, "filas": lista,
            "excluido_b": cat_res["b"]["excluido"]}


def _estado(a, b):
    return "Nuevo" if a == 0 and b > 0 else "Sin compra" if b == 0 and a > 0 else "Compra en ambos" if a and b else "Sin movimiento"


@router.get("/categorias")
async def categorias(periodo_a: str, periodo_b: str, vendedor: str = None, equipo: str = None, notas_credito: bool = True,
                     db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    """Ventas por division, grupo y marca en dos periodos. El flete (efecto 'piezas') suma monto pero no piezas."""
    acum = {"divisiones": {}, "grupos": {}, "marcas": {}}
    excl = {}
    for clave, per in (("a", periodo_a), ("b", periodo_b)):
        _, cat, reglas, lineas = await _contexto(db, per, vendedor, u, notas_credito, equipo)
        res = ventas.calcular(lineas, cat, reglas)
        if clave == "b":
            excl = res["excluido"]
        for v in res["vendedores"].values():
            for tipo in acum:
                for k, d in v[tipo].items():
                    f = acum[tipo].setdefault(k, {"piezas_a": 0.0, "piezas_b": 0.0, "monto_a": 0.0, "monto_b": 0.0})
                    f["piezas_" + clave] += d["piezas"]; f["monto_" + clave] += d["monto"]
    total_b = sum(f["monto_b"] for f in acum["divisiones"].values())

    def fila(k, f):
        a, b = f["monto_a"], f["monto_b"]
        return {"nombre": k if isinstance(k, str) else k[1], "division": k[0] if not isinstance(k, str) else None,
                "piezas_a": round(f["piezas_a"], 2), "piezas_b": round(f["piezas_b"], 2),
                "monto_a": round(a, 2), "monto_b": round(b, 2), "dif_monto": round(b - a, 2),
                "var_monto": round(b / a - 1, 4) if a else None, "estado": _estado(a, b),
                "pct_b": round(b / total_b, 4) if total_b else None}
    out = {t: sorted((fila(k, f) for k, f in acum[t].items()), key=lambda r: (-r["monto_b"], -r["monto_a"])) for t in acum}
    tot = {"piezas_a": round(sum(f["piezas_a"] for f in acum["divisiones"].values()), 2), "piezas_b": round(sum(f["piezas_b"] for f in acum["divisiones"].values()), 2),
           "monto_a": round(sum(f["monto_a"] for f in acum["divisiones"].values()), 2), "monto_b": round(total_b, 2)}
    return {"periodo_a": periodo_a, "periodo_b": periodo_b, "vendedor": vendedor, "total": tot, **out, "excluido_b": excl}


@router.get("/ya-no-asignados")
async def ya_no_asignados(periodo_a: str, periodo_b: str, vendedor: str = None, notas_credito: bool = True,
                          db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    """Clientes a los que el vendedor les ha vendido alguna vez y que hoy tienen otro vendedor (o ninguno) en Odoo,
    con su desempeno en los dos periodos sumando TODOS los vendedores."""
    if u.rol == "vendedor":
        vendedor = u.vendedor_odoo
    if not vendedor:
        raise HTTPException(400, "Indica el vendedor.")
    try:
        hist = await ventas.clientes_historicos(vendedor)
    except PermissionError as e:
        raise HTTPException(500, str(e))
    except Exception as e:
        raise HTTPException(502, f"No se pudo leer Odoo: {e}")
    acum = {}
    for clave, per in (("a", periodo_a), ("b", periodo_b)):
        _, cat, reglas, lineas = await _contexto(db, per, None, u if u.rol != "vendedor" else _como_jefe(u), notas_credito)
        res = ventas.calcular(lineas, cat, reglas)
        for nombre_v, v in res["vendedores"].items():
            for cid, c in v["clientes"].items():
                f = acum.setdefault(cid, {"piezas_a": 0.0, "piezas_b": 0.0, "monto_a": 0.0, "monto_b": 0.0, "vendio_a": set(), "vendio_b": set()})
                f["piezas_" + clave] += c["piezas"]; f["monto_" + clave] += c["monto"]
                if c["monto"]:
                    f["vendio_" + clave].add(nombre_v)
    reglas_cli = [r for r in [{"vendedor": r.vendedor, "valor": r.valor} for r in (await db.execute(select(ReglaExclusion).where(
        ReglaExclusion.activa.is_(True), ReglaExclusion.tipo == "cliente", ReglaExclusion.efecto == "todo"))).scalars()] if r["vendedor"] in ("*", vendedor)]
    filas = []
    for cid, h in hist.items():
        if h["actual"] == vendedor or any(_nn(r["valor"]) in _nn(h["cliente"]) for r in reglas_cli):
            continue
        f = acum.get(cid, {"piezas_a": 0.0, "piezas_b": 0.0, "monto_a": 0.0, "monto_b": 0.0, "vendio_a": set(), "vendio_b": set()})
        a, b = f["monto_a"], f["monto_b"]
        filas.append({"cliente": h["cliente"], "zona": ventas.zona_de(h["etiquetas"]), "vendedor_actual": h["actual"],
                      "piezas_a": round(f["piezas_a"], 2), "piezas_b": round(f["piezas_b"], 2), "monto_a": round(a, 2), "monto_b": round(b, 2),
                      "dif_monto": round(b - a, 2), "var_monto": round(b / a - 1, 4) if a else None, "estado": _estado(a, b),
                      "vendio_a": ", ".join(sorted(f["vendio_a"])), "vendio_b": ", ".join(sorted(f["vendio_b"]))})
    filas.sort(key=lambda r: (r["zona"], -r["monto_a"], -r["monto_b"]))
    zonas = {}
    for r in filas:
        z = zonas.setdefault(r["zona"], {"zona": r["zona"], "clientes": 0, "activos_a": 0, "activos_b": 0, "piezas_a": 0.0, "piezas_b": 0.0, "monto_a": 0.0, "monto_b": 0.0})
        z["clientes"] += 1; z["activos_a"] += r["monto_a"] > 0; z["activos_b"] += r["monto_b"] > 0
        for k in ("piezas_a", "piezas_b", "monto_a", "monto_b"):
            z[k] = round(z[k] + r[k], 2)
    return {"periodo_a": periodo_a, "periodo_b": periodo_b, "vendedor": vendedor, "zonas": list(zonas.values()), "filas": filas}


_nn = ventas._n


def _como_jefe(u):
    """El vendedor consulta a todos los vendedores solo para sus propios clientes ya no asignados: se usa un usuario neutro para _contexto."""
    class _J:
        rol = "jefe"; vendedor_odoo = None
    return _J()


_FILTROS: dict = {}


@router.get("/filtros")
async def filtros(db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    """Listas para los filtros: vendedores (con su equipo principal) y equipos de ventas. Sale de las facturas de los ultimos 3 meses,
    de las metas y de los usuarios, para no depender de otro modelo de Odoo."""
    import time
    from datetime import datetime
    from zoneinfo import ZoneInfo
    if u.rol == "vendedor":
        return {"vendedores": [{"nombre": u.vendedor_odoo or "", "equipo": ""}], "equipos": []}
    hit = _FILTROS.get("v")
    if hit and time.time() - hit[0] < 3600:
        return hit[1]
    hoy = datetime.now(ZoneInfo("America/Mexico_City"))
    pers = [f"{(hoy.year * 12 + hoy.month - 1 - k) // 12:04d}-{(hoy.year * 12 + hoy.month - 1 - k) % 12 + 1:02d}" for k in range(3)]
    monto = {}
    try:
        for per in pers:
            for l in await ventas.lineas_facturas(per, None, True):
                d = monto.setdefault(l["vendedor"], {})
                d[l["equipo"]] = d.get(l["equipo"], 0.0) + l["subtotal"]
    except PermissionError as e:
        raise HTTPException(500, str(e))
    except Exception as e:
        raise HTTPException(502, f"No se pudo leer Odoo: {e}")
    extra = {m for (m,) in (await db.execute(select(Meta.vendedor).distinct())).all()} | {v for (v,) in (await db.execute(
        select(Usuario.vendedor_odoo).where(Usuario.vendedor_odoo.is_not(None)))).all() if v}
    nombres = sorted((set(monto) | extra) - {"SIN VENDEDOR"}, key=str.lower)
    vend = [{"nombre": n, "equipo": max(monto[n], key=monto[n].get) if n in monto else ""} for n in nombres]
    equipos = sorted({v["equipo"] for v in vend if v["equipo"]})
    out = {"vendedores": vend, "equipos": equipos, "periodos": pers}
    _FILTROS["v"] = (time.time(), out)
    return out
