"""Reporteria: resumen ejecutivo, precision del forecast, salud del inventario, ventas perdidas y matriz ABC-XYZ.
Cada reporte trae 'lecturas': frases que interpretan los numeros (calculadas aqui, sin IA)."""
import os
from collections import defaultdict
from sqlalchemy import select, func, and_, case
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.models import Producto, ForecastCorrida, ForecastValor, Venta, VentaPerdida, Ajuste
from forecast.services import forecast
from forecast.services.util import ultimo_mes_cerrado, sumar_meses, rango_periodos

EXCESO_MESES = float(os.getenv("EXCESO_MESES", "12"))
TOP_CANALES = 6


MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def _mes(p):
    return f"{MESES[int(p[5:7]) - 1]} {p[:4]}"


def _n(n, sing, plur):
    return f"{n:,.0f} {sing if n == 1 else plur}"


def _fmt(n):
    return f"{n:,.0f}"


def _pesos(n):
    if abs(n) >= 1e6:
        return f"${n / 1e6:,.1f} M"
    if abs(n) >= 1e3:
        return f"${n / 1e3:,.0f} mil"
    return f"${n:,.0f}"


async def _precios(db) -> dict:
    return {p.sku: (p.precio or 0, p.costo or 0, p.descripcion or "") for p in (await db.execute(select(Producto))).scalars()}


def _agrupar_canales(totales: dict) -> list:
    """Los TOP_CANALES con mas volumen conservan su nombre; el resto va a 'Otros' (nunca mas de 7 colores)."""
    orden = [c for c, _ in sorted(totales.items(), key=lambda x: -x[1])]
    return orden[:TOP_CANALES] + (["Otros"] if len(orden) > TOP_CANALES else [])


async def resumen(db: AsyncSession, canales=None) -> dict:
    precio = await forecast.precios_reales(db)
    hasta = ultimo_mes_cerrado()
    # historia real (24 meses) por canal
    periodos_h, series, _ = await forecast.historia(db, hasta=hasta, meses=24)
    hist_canal = defaultdict(lambda: [0.0] * len(periodos_h))
    hist_monto = [0.0] * len(periodos_h)
    for (sku, canal), y in series.items():
        if canales is not None and canal not in canales:
            continue
        for i, v in enumerate(y):
            hist_canal[canal][i] += v
    # pesos reales: lo facturado (neto de notas de credito), no piezas x precio de lista
    pos_h = {x: i for i, x in enumerate(periodos_h)}
    hist_monto_canal = defaultdict(lambda: [0.0] * len(periodos_h))
    qm = select(Venta.canal, Venta.periodo, func.sum(Venta.monto)).where(and_(Venta.periodo >= periodos_h[0], Venta.periodo <= periodos_h[-1])).group_by(Venta.canal, Venta.periodo)
    for ca, pe, mo in (await db.execute(qm)).all():
        if (canales is None or ca in canales) and pe in pos_h:
            hist_monto_canal[ca][pos_h[pe]] += float(mo or 0)
            hist_monto[pos_h[pe]] += float(mo or 0)
    # plan (12 meses) por canal
    p = await forecast.plan(db, canales=canales, desde=sumar_meses(hasta, 1), hasta=sumar_meses(hasta, 12), limite=500000)
    periodos_p = [sumar_meses(hasta, k) for k in range(1, 13)]
    pos = {x: i for i, x in enumerate(periodos_p)}
    plan_canal = defaultdict(lambda: [0.0] * 12)
    plan_monto = [0.0] * 12
    plan_monto_canal = defaultdict(lambda: [0.0] * 12)
    forecast_total = [0.0] * 12
    for f in p["filas"]:
        i = pos.get(f["periodo"])
        if i is None:
            continue
        plan_canal[f["canal"]][i] += f["plan"] or 0
        forecast_total[i] += f["p50"] or 0
        mp = (f["plan"] or 0) * precio(f["sku"])
        plan_monto[i] += mp
        plan_monto_canal[f["canal"]][i] += mp
    tot_canal = {c: sum(v) for c, v in plan_canal.items()}
    grupos = _agrupar_canales(tot_canal)

    def apilar(datos, periodos):
        out = []
        for i, per in enumerate(periodos):
            fila = {"periodo": per}
            for c, v in datos.items():
                g = c if c in grupos else "Otros"
                fila[g] = fila.get(g, 0) + v[i]
            out.append(fila)
        return out

    plan12, real12 = sum(sum(v) for v in plan_canal.values()), sum(sum(v[-12:]) for v in hist_canal.values())
    monto_plan12, monto_real12 = sum(plan_monto), sum(hist_monto[-12:])
    real_prev12 = sum(sum(v[:12]) for v in hist_canal.values())
    lect = []
    if p["corrida"] is None:
        lect.append("Aún no hay forecast calculado: carga ventas y pulsa Calcular forecast.")
    else:
        if real12 > 0:
            var = plan12 / real12 - 1
            lect.append(f"El plan de los próximos 12 meses suma {_fmt(plan12)} piezas ({_pesos(monto_plan12)}), "
                        + ("prácticamente igual que los últimos 12 meses reales." if abs(var) < 0.01 else
                           f"{'por encima' if var >= 0 else 'por debajo'} de los últimos 12 meses reales en {abs(var) * 100:.0f} %."))
        if real_prev12 > 0 and real12 > 0:
            g = real12 / real_prev12 - 1
            lect.append("La demanda real de los últimos 12 meses se mantuvo prácticamente igual que en los 12 meses anteriores." if abs(g) < 0.01 else
                        f"La demanda real de los últimos 12 meses {'creció' if g >= 0 else 'cayó'} {abs(g) * 100:.0f} % contra los 12 meses anteriores.")
        if tot_canal and plan12 > 0:
            c1 = max(tot_canal, key=tot_canal.get)
            lect.append(f"{c1} concentra el {tot_canal[c1] / plan12 * 100:.0f} % del plan en piezas.")
        pico = max(range(12), key=lambda i: sum(v[i] for v in plan_canal.values()))
        lect.append(f"El mes con más demanda planeada es {_mes(periodos_p[pico])}.")
        ajust = sum(1 for f in p["filas"] if f["ajustado"])
        if ajust:
            dif = plan12 - sum(forecast_total)
            lect.append(f"Hay {_n(ajust, 'mes', 'meses')} con ajuste comercial aprobado; en total mueven el plan {'+' if dif >= 0 else ''}{_fmt(dif)} piezas contra el forecast estadístico.")
    return {"corrida": p["corrida"], "canales": grupos, "historia": apilar(hist_canal, periodos_h), "plan": apilar(plan_canal, periodos_p),
            "historia_pesos": apilar(hist_monto_canal, periodos_h), "plan_pesos": apilar(plan_monto_canal, periodos_p),
            "monto_historia": [{"periodo": a, "monto": round(b, 2)} for a, b in zip(periodos_h, hist_monto)],
            "monto_plan": [{"periodo": a, "monto": round(b, 2)} for a, b in zip(periodos_p, plan_monto)],
            "totales": {"plan_12m": round(plan12, 1), "real_12m": round(real12, 1), "monto_plan_12m": round(monto_plan12, 2), "monto_real_12m": round(monto_real12, 2),
                        "real_12m_anterior": round(real_prev12, 1)},
            "lecturas": lect}


async def precision(db: AsyncSession, canales=None) -> dict:
    """Forecast a un mes contra lo real, para los meses ya cerrados que tuvieron una corrida el mes anterior.
    Ademas, el error de la prueba contra meses pasados de la corrida vigente (disponible desde el primer dia)."""
    corridas = {}
    for c in (await db.execute(select(ForecastCorrida).order_by(ForecastCorrida.id))).scalars():
        # gana la oficial; si no hubo, la primera del mes (nunca una recalculada despues)
        if c.ultimo_mes_cerrado not in corridas or (c.oficial and not corridas[c.ultimo_mes_cerrado].oficial):
            corridas[c.ultimo_mes_cerrado] = c
    hasta = ultimo_mes_cerrado()
    meses = []
    por_canal = defaultdict(lambda: {"real": 0.0, "error": 0.0, "sesgo": 0.0, "forecast": 0.0})
    for per in rango_periodos(sumar_meses(hasta, -11), hasta):
        c = corridas.get(sumar_meses(per, -1))
        if not c:
            continue
        fq = select(ForecastValor.sku, ForecastValor.canal, ForecastValor.p50, ForecastValor.p10, ForecastValor.p90).where(and_(ForecastValor.corrida_id == c.id, ForecastValor.periodo == per))
        fc, rangos = {}, {}
        for s, ca, v, lo, hi in (await db.execute(fq)).all():
            if canales is None or ca in canales:
                fc[(s, ca)] = float(v or 0)
                rangos[(s, ca)] = (float(lo or 0), float(hi or 0))
        rq = select(Venta.sku, Venta.canal, func.sum(Venta.cantidad)).where(Venta.periodo == per).group_by(Venta.sku, Venta.canal)
        real = {(s, ca): float(v or 0) for s, ca, v in (await db.execute(rq)).all() if canales is None or ca in canales}
        # el plan aprobado de ese mes (para medir si los ajustes ayudaron)
        from forecast.services.forecast import ajustes_vigentes
        aj = {(k[0], k[1]): a.cantidad for k, a in (await ajustes_vigentes(db, periodo=per)).items()}
        tot_r = tot_e = tot_s = tot_f = tot_ep = 0.0
        dentro = total_rangos = 0
        for k, (lo, hi) in rangos.items():
            total_rangos += 1
            dentro += lo <= real.get(k, 0.0) <= hi
        for k in set(fc) | set(real):
            r, f = real.get(k, 0.0), fc.get(k, 0.0)
            pl = aj.get(k, f)
            tot_r += r; tot_f += f; tot_e += abs(r - f); tot_s += f - r; tot_ep += abs(r - pl)
            pc = por_canal[k[1]]
            pc["real"] += r; pc["error"] += abs(r - f); pc["sesgo"] += f - r; pc["forecast"] += f
        if tot_r > 0:
            meses.append({"periodo": per, "real": round(tot_r, 1), "forecast": round(tot_f, 1), "wape": round(tot_e / tot_r, 4),
                          "sesgo": round(tot_s / tot_r, 4), "wape_plan": round(tot_ep / tot_r, 4), "con_ajustes": bool(aj),
                          "cobertura": round(dentro / total_rangos, 4) if total_rangos else None, "oficial": bool(c.oficial)})
    canal_out = [{"canal": c, "wape": round(v["error"] / v["real"], 4), "sesgo": round(v["sesgo"] / v["real"], 4), "real": round(v["real"], 1)}
                 for c, v in por_canal.items() if v["real"] > 0]
    # prueba contra meses pasados de la corrida vigente (ponderada por volumen)
    vig = await forecast.corrida_vigente(db)
    prueba = []
    if vig:
        q = select(ForecastValor.canal, ForecastValor.sku, ForecastValor.error_prueba, func.sum(ForecastValor.p50)).where(
            ForecastValor.corrida_id == vig.id).group_by(ForecastValor.canal, ForecastValor.sku, ForecastValor.error_prueba)
        acc = defaultdict(lambda: [0.0, 0.0])
        metodos = defaultdict(int)
        for ca, sku, e, vol in (await db.execute(q)).all():
            if (canales is not None and ca not in canales) or e is None:
                continue
            acc[ca][0] += float(e) * float(vol or 0)
            acc[ca][1] += float(vol or 0)
        for m, _s, _c in (await db.execute(select(ForecastValor.metodo, ForecastValor.sku, ForecastValor.canal).where(
                ForecastValor.corrida_id == vig.id).distinct())).all():
            metodos[m] += 1
        prueba = [{"canal": c, "wape": round(a / b, 4)} for c, (a, b) in acc.items() if b > 0]
        # sesgo de la prueba segun la tendencia del producto: si los que caen salen con sesgo positivo, se compra de mas
        tq = select(ForecastValor.canal, ForecastValor.sku, ForecastValor.tendencia, ForecastValor.sesgo_prueba, ForecastValor.error_prueba,
                    func.sum(ForecastValor.p50)).where(ForecastValor.corrida_id == vig.id).group_by(
            ForecastValor.canal, ForecastValor.sku, ForecastValor.tendencia, ForecastValor.sesgo_prueba, ForecastValor.error_prueba)
        gt = defaultdict(lambda: {"series": 0, "vol": 0.0, "sesgo": 0.0, "wape": 0.0})
        for ca, _sku, t, sg, e, vol in (await db.execute(tq)).all():
            if (canales is not None and ca not in canales) or t is None or sg is None:
                continue
            g = gt[t]
            v = float(vol or 0)
            g["series"] += 1; g["vol"] += v; g["sesgo"] += float(sg) * v; g["wape"] += float(e or 0) * v
        por_tendencia = [{"tendencia": t, "series": g["series"], "sesgo": round(g["sesgo"] / g["vol"], 4), "wape": round(g["wape"] / g["vol"], 4)}
                         for t, g in sorted(gt.items(), key=lambda x: ["baja", "estable", "alza"].index(x[0]) if x[0] in ("baja", "estable", "alza") else 9) if g["vol"] > 0]
    else:
        por_tendencia = []
    lect = []
    if meses:
        u = meses[-1]
        lect.append(f"En {_mes(u['periodo'])} el forecast tuvo un error de {u['wape'] * 100:.0f} % y un sesgo de {u['sesgo'] * 100:+.0f} % "
                    f"({'pronosticó de más' if u['sesgo'] > 0 else 'pronosticó de menos'}).")
        cob = [m["cobertura"] for m in meses if m["cobertura"] is not None]
        if cob:
            prom = sum(cob) / len(cob)
            lect.append(f"La demanda real cayó dentro del rango probable en {prom * 100:.0f} % de las series (lo esperado es cerca de 80 %). "
                        + ("El rango es confiable." if 0.7 <= prom <= 0.9 else "El rango es demasiado estrecho: hay más sorpresas de las que el forecast anticipa." if prom < 0.7
                           else "El rango es más ancho de lo necesario."))
        con = [m for m in meses if m["con_ajustes"]]
        if con:
            mejora = sum(m["wape"] - m["wape_plan"] for m in con) / len(con)
            lect.append(f"Los ajustes comerciales {'redujeron' if mejora > 0 else 'aumentaron'} el error en {abs(mejora) * 100:.1f} puntos en promedio "
                        f"({'aportan valor' if mejora > 0 else 'conviene revisar en qué se basan'}).")
        peor = max(canal_out, key=lambda x: x["wape"]) if canal_out else None
        if peor:
            lect.append(f"El canal con mayor error es {peor['canal']} ({peor['wape'] * 100:.0f} %).")
    else:
        lect.append("Todavía no hay meses cerrados con un forecast del mes anterior para comparar. Mientras tanto se muestra el error estimado en la prueba contra meses pasados.")
    if prueba:
        tot = sum(x["wape"] for x in prueba) / len(prueba)
        lect.append(f"En la prueba contra meses pasados, el error promedio por canal es de {tot * 100:.0f} %. Abajo de 30 % es bueno para refacciones; arriba de 50 % conviene apoyarse más en el criterio comercial.")
    nombres_t = {"baja": "a la baja", "estable": "estables", "alza": "al alza"}
    for g in por_tendencia:
        if abs(g["sesgo"]) >= 0.10:
            lect.append(f"En los productos {nombres_t.get(g['tendencia'], g['tendencia'])} el forecast sale {abs(g['sesgo']) * 100:.0f} % "
                        f"{'arriba' if g['sesgo'] > 0 else 'abajo'} de lo real en la prueba a 12 meses: "
                        + ("se estaría comprando de más." if g["sesgo"] > 0 else "podría faltar producto."))
    if por_tendencia and all(abs(g["sesgo"]) < 0.10 for g in por_tendencia):
        lect.append("El forecast no está cargado ni hacia arriba ni hacia abajo según la tendencia de los productos (sesgo menor a 10 % en los tres grupos).")
    return {"meses": meses, "por_canal": sorted(canal_out, key=lambda x: -x["real"]), "prueba": sorted(prueba, key=lambda x: x["wape"]),
            "por_tendencia": por_tendencia, "metodos": dict(metodos) if vig else {}, "lecturas": lect}


async def ajustes_motivos(db: AsyncSession, meses: int = 6, canales=None) -> dict:
    """Valor agregado de los ajustes por tipo de motivo, en meses ya cerrados: error del plan sin ajuste (cantidad_base) contra el ajustado,
    ambos frente a la venta real. mejora > 0 = el ajuste acerco el plan a lo real."""
    from forecast.routers.ajustes import NOMBRE_CATEGORIA
    ult = ultimo_mes_cerrado()
    desde = sumar_meses(ult, -(meses - 1))
    vig = await forecast.ajustes_vigentes(db)
    vig = {k: a for k, a in vig.items() if desde <= k[2] <= ult and (canales is None or k[1] in canales)}
    if not vig:
        return {"desde": desde, "hasta": ult, "categorias": [], "total": {"ajustes": 0}, "lecturas": ["Todavía no hay ajustes aprobados en meses cerrados para medir."]}
    skus = list({k[0] for k in vig})
    real = defaultdict(float)
    for sku, canal, per, cant in (await db.execute(select(Venta.sku, Venta.canal, Venta.periodo, func.sum(Venta.cantidad)).where(
            and_(Venta.periodo >= desde, Venta.periodo <= ult, Venta.sku.in_(skus))).group_by(Venta.sku, Venta.canal, Venta.periodo))).all():
        real[(sku, canal, per)] = float(cant or 0)
    g = defaultdict(lambda: {"n": 0, "real": 0.0, "err_base": 0.0, "err_ajuste": 0.0, "sesgo": 0.0, "mejoran": 0})
    for k, a in vig.items():
        base = a.cantidad_base if a.cantidad_base is not None else a.cantidad
        r = real.get(k, 0.0)
        x = g[a.categoria or "sin_clasificar"]
        x["n"] += 1; x["real"] += r
        x["err_base"] += abs(r - base); x["err_ajuste"] += abs(r - a.cantidad); x["sesgo"] += a.cantidad - r
        x["mejoran"] += 1 if abs(r - a.cantidad) < abs(r - base) else 0
    cats = []
    for c, x in g.items():
        base_den = x["real"] or 1.0
        cats.append({"categoria": c, "nombre": NOMBRE_CATEGORIA.get(c, "Sin clasificar"), "ajustes": x["n"], "pct_mejoran": round(x["mejoran"] / x["n"], 3),
                     "error_sin_ajuste": round(x["err_base"] / base_den, 4), "error_con_ajuste": round(x["err_ajuste"] / base_den, 4),
                     "mejora_pts": round((x["err_base"] - x["err_ajuste"]) / base_den * 100, 1), "sesgo_ajuste": round(x["sesgo"] / base_den, 4), "real": round(x["real"], 1)})
    cats.sort(key=lambda x: -x["ajustes"])
    tn = sum(x["n"] for x in g.values()); tr = sum(x["real"] for x in g.values()) or 1.0
    teb = sum(x["err_base"] for x in g.values()); tea = sum(x["err_ajuste"] for x in g.values())
    lect = [f"De {tn} ajustes aprobados en meses cerrados, {sum(x['mejoran'] for x in g.values())} acercaron el plan a lo real."
            f" En conjunto el error {'bajó' if tea < teb else 'subió'} {abs(teb - tea) / tr * 100:.1f} puntos."]
    suf = [c for c in cats if c["ajustes"] >= 5]
    if suf:
        mejor = max(suf, key=lambda c: c["mejora_pts"]); peor = min(suf, key=lambda c: c["mejora_pts"])
        if mejor["mejora_pts"] > 0:
            lect.append(f"Los ajustes por «{mejor['nombre']}» son los que más ayudan ({mejor['mejora_pts']:+.1f} puntos).")
        if peor["mejora_pts"] < 0:
            lect.append(f"Los ajustes por «{peor['nombre']}» empeoran el plan ({peor['mejora_pts']:+.1f} puntos): conviene pedir más evidencia en la reunión.")
    if any(c["categoria"] == "sin_clasificar" for c in cats):
        lect.append("Los ajustes anteriores al catálogo de motivos aparecen como «Sin clasificar».")
    if not suf:
        lect.append("Con menos de 5 ajustes por tipo todavía no se puede concluir qué motivo ayuda más.")
    return {"desde": desde, "hasta": ult, "categorias": cats, "total": {"ajustes": tn, "error_sin_ajuste": round(teb / tr, 4), "error_con_ajuste": round(tea / tr, 4)}, "lecturas": lect}


async def inventario(db: AsyncSession) -> dict:
    req = await forecast.requerimiento(db)
    precios = await _precios(db)
    cubetas = [("sin_stock", "Sin stock"), ("menos_1", "Menos de 1 mes"), ("1_3", "1 a 3 meses"), ("3_6", "3 a 6 meses"),
               ("6_12", "6 a 12 meses"), ("mas_12", "Más de 12 meses"), ("sin_demanda", "Stock sin demanda en el plan")]
    agg = {k: {"cubeta": k, "nombre": n, "skus": 0, "valor": 0.0} for k, n in cubetas}
    detalle = []
    for f in req["filas"]:
        costo = precios.get(f["sku"], (0, 0, ""))[1]
        valor = max(0.0, f["disponible"]) * costo
        dm = f["demanda_mensual"]
        if f["disponible"] <= 0:
            k, cob = "sin_stock", 0.0
        elif dm <= 0:
            k, cob = "sin_demanda", None
        else:
            cob = f["disponible"] / dm
            k = "menos_1" if cob < 1 else "1_3" if cob < 3 else "3_6" if cob < 6 else "6_12" if cob < 12 else "mas_12"
        agg[k]["skus"] += 1
        agg[k]["valor"] += valor
        detalle.append({"sku": f["sku"], "descripcion": f["descripcion"], "disponible": f["disponible"], "demanda_mensual": dm,
                        "cobertura_meses": round(cob, 1) if cob is not None else None, "valor": round(valor, 2), "cubeta": k, "semaforo": f["semaforo"]})
    total = sum(a["valor"] for a in agg.values())
    # stock de seguridad de Odoo contra el sugerido por variabilidad
    ss_eval = {"bajo": 0, "adecuado": 0, "alto": 0, "sin_dato": 0}
    ss_bajo = []
    for f in req["filas"]:
        ss_eval[f.get("ss_evaluacion", "sin_dato")] += 1
        if f.get("ss_evaluacion") == "bajo":
            ss_bajo.append({"sku": f["sku"], "descripcion": f["descripcion"], "clase": f.get("clase_abc"), "cuadrante": f.get("cuadrante"),
                            "ss_actual": f["stock_seguridad"], "ss_sugerido": f["ss_sugerido"], "semaforo": f["semaforo"]})
    orden_c = {"A": 0, "B": 1, "C": 2}
    ss_bajo.sort(key=lambda x: (x["cuadrante"] != "estrella", orden_c.get(x["clase"], 3), -(x["ss_sugerido"] - x["ss_actual"])))
    exceso = [d for d in detalle if d["cubeta"] in ("mas_12", "sin_demanda")]
    valor_exceso = sum(d["valor"] for d in exceso)
    lect = []
    if total > 0:
        lect.append(f"El inventario valorizado a costo suma {_pesos(total)}.")
        if valor_exceso > 0:
            lect.append(f"{_pesos(valor_exceso)} ({valor_exceso / total * 100:.0f} %) está en SKU con más de {EXCESO_MESES:.0f} meses de cobertura o sin demanda en el plan: candidatos a promoción, traspaso o no recompra.")
    riesgo = agg["sin_stock"]["skus"] + agg["menos_1"]["skus"]
    if riesgo:
        lect.append(f"{_n(riesgo, 'SKU con demanda tiene', 'SKU con demanda tienen')} menos de un mes de cobertura o ya están en cero.")
    if ss_eval["bajo"]:
        a_bajo = sum(1 for x in ss_bajo if x["clase"] == "A")
        lect.append(f"{ss_eval['bajo']:,} SKU tienen en Odoo un stock de seguridad menor al que sugiere su variabilidad ({a_bajo} de clase A): son los más expuestos a quedarse sin stock.")
    if not detalle:
        lect.append("Sin datos de stock todavía: sincroniza Odoo o sube los archivos semanales.")
    return {"cubetas": [{**a, "valor": round(a["valor"], 2)} for a in agg.values()], "valor_total": round(total, 2),
            "exceso": sorted(exceso, key=lambda d: -d["valor"])[:25],
            "riesgo": sorted([d for d in detalle if d["cubeta"] in ("sin_stock", "menos_1")], key=lambda d: -d["demanda_mensual"])[:25],
            "ss_evaluacion": ss_eval, "ss_bajo": ss_bajo[:50], "lecturas": lect, "exceso_meses": EXCESO_MESES}


async def perdidas(db: AsyncSession, meses: int = 6, canales=None) -> dict:
    precios = await _precios(db)
    hasta = sumar_meses(ultimo_mes_cerrado(), 1)
    desde = sumar_meses(hasta, -(meses - 1))
    q = select(VentaPerdida).where(and_(VentaPerdida.periodo >= desde, VentaPerdida.periodo <= hasta))
    if canales is not None:
        q = q.where(VentaPerdida.canal.in_(list(canales)))
    por_mes = {p: {"periodo": p, "perdida": 0.0, "backorder": 0.0, "monto": 0.0} for p in rango_periodos(desde, hasta)}
    motivo, canal, sku = defaultdict(float), defaultdict(float), defaultdict(lambda: [0.0, 0.0])
    regs = list((await db.execute(q)).scalars())
    for v in regs:
        m = v.cantidad * precios.get(v.sku, (0, 0, ""))[0]
        por_mes[v.periodo][v.tipo] += v.cantidad
        if v.tipo == "perdida":
            por_mes[v.periodo]["monto"] += m
            motivo[v.motivo] += m
            canal[v.canal] += m
            sku[v.sku][0] += v.cantidad
            sku[v.sku][1] += m
    total = sum(x["monto"] for x in por_mes.values())
    top = sorted(sku.items(), key=lambda x: -x[1][1])[:10]
    nombres = {"sin_stock": "Sin stock", "apartado_otro_canal": "Apartado para otro canal", "llegada_lejana": "Llegada muy lejana", "otro": "Otro"}
    lect = []
    if regs:
        lect.append(f"En los últimos {meses} meses se dejaron de vender {_pesos(total)} (a precio de lista) por falta de stock.")
        if motivo:
            m1 = max(motivo, key=motivo.get)
            lect.append(f"El motivo principal es «{nombres.get(m1, m1)}» ({motivo[m1] / total * 100:.0f} % del monto)." if total else "")
        if top:
            lect.append(f"{top[0][0]} es el SKU con más venta perdida: revisa su stock de seguridad.")
    else:
        lect.append("No hay ventas perdidas registradas en el periodo. Si el responsable no ha capturado, el forecast subestima la demanda de lo que se agotó.")
    return {"por_mes": list(por_mes.values()), "por_motivo": [{"motivo": k, "nombre": nombres.get(k, k), "monto": round(v, 2)} for k, v in sorted(motivo.items(), key=lambda x: -x[1])],
            "por_canal": [{"canal": k, "monto": round(v, 2)} for k, v in sorted(canal.items(), key=lambda x: -x[1])],
            "top_skus": [{"sku": k, "descripcion": precios.get(k, (0, 0, ""))[2], "cantidad": v[0], "monto": round(v[1], 2)} for k, v in top],
            "total": round(total, 2), "lecturas": [x for x in lect if x]}


POLITICAS = {
    "AX": "Alto valor y demanda estable: forecast confiable, stock de seguridad bajo, revisión frecuente.",
    "AY": "Alto valor con variación: revisar cada mes con el canal; stock de seguridad medio.",
    "AZ": "Alto valor y errático: no confiar solo en la estadística; pedir confirmación comercial y usar eventos.",
    "BX": "Valor medio estable: reposición automática con parámetros estándar.",
    "BY": "Valor medio con variación: stock de seguridad medio y revisión trimestral.",
    "BZ": "Valor medio errático: comprar contra pedido cuando el tiempo de entrega lo permita.",
    "CX": "Bajo valor estable: lotes grandes y pocas compras.",
    "CY": "Bajo valor con variación: mínimos y máximos simples.",
    "CZ": "Bajo valor y errático: candidatos a bajo pedido o a salir del catálogo.",
}


async def _clases_abc_xyz(db, vig) -> dict:
    """sku -> (clase ABC, clase XYZ). Un SKU puede tener XYZ distinto por canal: se toma el mas erratico."""
    clases = {}
    for sku, a, x in (await db.execute(select(ForecastValor.sku, ForecastValor.clase_abc, ForecastValor.clase_xyz).where(ForecastValor.corrida_id == vig.id).distinct())).all():
        prev = clases.get(sku)
        clases[sku] = (a or "C", max(x or "Z", prev[1]) if prev else (x or "Z"))
    return clases


async def abc_xyz_productos(db: AsyncSession, celda: str) -> dict:
    """Los productos de una celda de la matriz, con lo que hace falta para decidir: ultima venta, demanda de 12 meses,
    que tan regular es, forecast, existencia, cobertura, ultima compra y que sugiere la politica de inventario."""
    celda = (celda or "").upper()
    if len(celda) != 2 or celda[0] not in "ABC" or celda[1] not in "XYZ":
        raise ValueError("Celda inválida (por ejemplo AX o CZ).")
    vig = await forecast.corrida_vigente(db)
    if not vig:
        return {"celda": celda, "productos": []}
    skus = [k for k, v in (await _clases_abc_xyz(db, vig)).items() if f"{v[0]}{v[1]}" == celda]
    if not skus:
        return {"celda": celda, "politica": POLITICAS[celda], "productos": []}
    periodos, series, montos = await forecast.historia(db, meses=12)
    dem = defaultdict(lambda: [0.0] * len(periodos))
    for (s_, _c), y in series.items():
        if s_ in skus:
            dem[s_] = [a + b for a, b in zip(dem[s_], y)]
    ult_venta = dict((await db.execute(select(Venta.sku, func.max(Venta.fecha)).where(Venta.sku.in_(skus)).group_by(Venta.sku))).all())
    prox = sumar_meses(vig.ultimo_mes_cerrado, 1)
    p3 = sumar_meses(prox, 2)
    fc = {s_: (float(t12 or 0), float(t3 or 0)) for s_, t12, t3 in (await db.execute(
        select(ForecastValor.sku, func.sum(ForecastValor.p50), func.sum(case((ForecastValor.periodo <= p3, ForecastValor.p50), else_=0.0)))
        .where(and_(ForecastValor.corrida_id == vig.id, ForecastValor.sku.in_(skus))).group_by(ForecastValor.sku))).all()}
    from forecast.services import cache
    req = {f["sku"]: f for f in (await cache.memo("requerimiento", lambda: forecast._requerimiento(db)))["filas"]}
    prods = {p.sku: p for p in (await db.execute(select(Producto).where(Producto.sku.in_(skus)))).scalars()}
    import statistics as st
    filas = []
    for s_ in skus:
        y = dem.get(s_, [0.0] * len(periodos))
        tot = sum(y)
        prom = tot / 12
        r = req.get(s_, {})
        pr = prods.get(s_)
        disp = float(r.get("disponible", 0.0))
        t12, t3 = fc.get(s_, (0.0, 0.0))
        filas.append({"sku": s_, "descripcion": pr.descripcion if pr else "", "categoria": pr.categoria if pr else "",
                      "ultima_venta": ult_venta[s_].isoformat() if ult_venta.get(s_) else None,
                      "demanda_12m": round(tot, 1), "promedio_mes": round(prom, 1), "meses_con_venta": sum(1 for v in y if v > 0),
                      "variacion": round(st.pstdev(y) / prom, 2) if prom > 0 else None, "venta_12m": round(montos.get(s_, 0.0), 2),
                      "forecast_3m": round(t3, 1), "forecast_12m": round(t12, 1),
                      "disponible": round(disp, 1), "en_camino": round(float(r.get("en_camino", 0.0)), 1),
                      "cobertura_meses": round(disp / (t12 / 12), 1) if t12 > 0 else None,
                      "ultima_compra": pr.ultima_compra.isoformat() if pr and pr.ultima_compra else None,
                      "ultima_compra_cant": pr.ultima_compra_cant if pr else None, "proveedor": pr.ultima_compra_proveedor if pr else None,
                      "estado": (r.get("politica") or {}).get("estado"), "compra_sugerida": (r.get("politica") or {}).get("compra_sugerida"),
                      "cuadrante": r.get("cuadrante")})
    filas.sort(key=lambda f: -f["venta_12m"])
    return {"celda": celda, "politica": POLITICAS[celda], "productos": filas}


async def abc_xyz(db: AsyncSession) -> dict:
    vig = await forecast.corrida_vigente(db)
    if not vig:
        return {"celdas": [], "lecturas": ["Aún no hay forecast calculado."], "politicas": POLITICAS}
    _, series, montos = await forecast.historia(db, meses=12)
    clases = await _clases_abc_xyz(db, vig)
    celdas = {f"{a}{x}": {"celda": f"{a}{x}", "skus": 0, "monto": 0.0, "ejemplos": []} for a in "ABC" for x in "XYZ"}
    for sku, (a, x) in clases.items():
        c = celdas[f"{a or 'C'}{x}"]
        c["skus"] += 1
        c["monto"] += montos.get(sku, 0.0)
        if len(c["ejemplos"]) < 5:
            c["ejemplos"].append(sku)
    total = sum(c["monto"] for c in celdas.values()) or 1.0
    n = sum(c["skus"] for c in celdas.values()) or 1
    a_skus = sum(celdas[f"A{x}"]["skus"] for x in "XYZ")
    lect = [f"{_n(a_skus, 'SKU', 'SKU')} de clase A ({a_skus / n * 100:.0f} % del catálogo con venta) {'genera' if a_skus == 1 else 'generan'} el 80 % del monto de los últimos 12 meses."]
    az = celdas["AZ"]
    if az["skus"]:
        lect.append(f"{_n(az['skus'], 'SKU es', 'SKU son')} de alto valor y demanda errática (AZ, {az['monto'] / total * 100:.0f} % del monto): ahí el criterio comercial pesa más que la estadística.")
    cz = celdas["CZ"]
    if cz["skus"]:
        lect.append(f"{_n(cz['skus'], 'SKU es', 'SKU son')} de bajo valor y venta errática (CZ): revisar si conviene manejarlos bajo pedido.")
    return {"celdas": [{**c, "monto": round(c["monto"], 2), "politica": POLITICAS[c["celda"]]} for c in celdas.values()], "lecturas": lect, "politicas": POLITICAS}
