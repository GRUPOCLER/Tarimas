"""Forecast, plan de demanda, requerimiento de compra y deteccion de ventas atipicas (sobre la base de datos)."""
import json, math, os
from collections import defaultdict
from datetime import date, timedelta
from sqlalchemy import select, func, update, and_
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.models import (Venta, VentaPerdida, Atipica, ForecastCorrida, ForecastValor, Ajuste, StockFoto, StockSeguridad,
                    OcAbierta, Producto, Evento)
from forecast.services import motor
from forecast.services.util import ultimo_mes_cerrado, sumar_meses, rango_periodos, hoy

MESES_HISTORIA = int(os.getenv("MESES_HISTORIA", "48"))
HORIZONTE = int(os.getenv("HORIZONTE_MESES", "12"))
MESES_ACTIVO = int(os.getenv("FORECAST_MESES_ACTIVO", "12"))   # canal sin venta del SKU en estos meses: no se pronostica
COBERTURA_MESES = int(os.getenv("COBERTURA_MESES", "4"))       # cuantos meses de plan cubre una compra (cuatrimestre)
ATIPICA_K = float(os.getenv("ATIPICA_K", "3"))
CAIDA_PCT = float(os.getenv("CAIDA_PCT", "0.5"))              # caida = vende esta fraccion o menos de lo normal
CAIDA_MIN_PIEZAS = float(os.getenv("CAIDA_MIN_PIEZAS", "2"))  # no revisar productos de menos piezas al mes
CAIDA_MESES = int(os.getenv("CAIDA_MESES", "6"))              # meses cerrados que se revisan buscando caidas
ATIPICA_MONTO_MIN = float(os.getenv("ATIPICA_MONTO_MIN", "20000"))
CAIDA_MONTO_MIN = float(os.getenv("CAIDA_MONTO_MIN", str(ATIPICA_MONTO_MIN)))  # venta dejada de hacer minima para revisarla
# nivel de servicio objetivo por clase ABC: probabilidad de no quedarse sin stock durante el tiempo de entrega
NIVEL_SERVICIO = {"A": float(os.getenv("NIVEL_SERVICIO_A", "0.97")), "B": float(os.getenv("NIVEL_SERVICIO_B", "0.95")), "C": float(os.getenv("NIVEL_SERVICIO_C", "0.90"))}


async def historia(db: AsyncSession, hasta: str = None, meses: int = MESES_HISTORIA, sku: str = None, canal: str = None, con_perdidas: bool = True, con_topes: bool = True) -> tuple:
    """Demanda mensual por (sku, canal): ventas (con atipicas topadas) + ventas perdidas. Devuelve (periodos, {clave: [valores]}, montos12)."""
    hasta = hasta or ultimo_mes_cerrado()
    desde = sumar_meses(hasta, -(meses - 1))
    periodos = rango_periodos(desde, hasta)
    pos = {p: i for i, p in enumerate(periodos)}
    q = select(Venta.sku, Venta.canal, Venta.periodo, func.sum(Venta.cantidad), func.sum(Venta.monto)).where(
        and_(Venta.periodo >= desde, Venta.periodo <= hasta))
    if sku:
        q = q.where(Venta.sku == sku)
    if canal:
        q = q.where(Venta.canal == canal)
    series = defaultdict(lambda: [0.0] * len(periodos))
    montos = defaultdict(float)
    doce = sumar_meses(hasta, -11)
    for s, c, p, cant, monto in (await db.execute(q.group_by(Venta.sku, Venta.canal, Venta.periodo))).all():
        series[(s, c)][pos[p]] += float(cant or 0)
        if p >= doce:
            montos[s] += float(monto or 0)
    for y in series.values():   # un mes con mas devoluciones que ventas cuenta como cero, no como demanda negativa
        for i, v in enumerate(y):
            if v < 0:
                y[i] = 0.0
    qp = select(VentaPerdida.sku, VentaPerdida.canal, VentaPerdida.periodo, func.sum(VentaPerdida.cantidad)).where(
        and_(VentaPerdida.tipo == "perdida", VentaPerdida.periodo >= desde, VentaPerdida.periodo <= hasta))
    if sku:
        qp = qp.where(VentaPerdida.sku == sku)
    if canal:
        qp = qp.where(VentaPerdida.canal == canal)
    for s, c, p, cant in (await db.execute(qp.group_by(VentaPerdida.sku, VentaPerdida.canal, VentaPerdida.periodo))).all() if con_perdidas else []:
        series[(s, c)][pos[p]] += float(cant or 0)
    # atipicas revisadas con efecto "topar": el mes se reemplaza por lo esperado
    topes = (await db.execute(select(Atipica).where(and_(Atipica.efecto == "topar", Atipica.periodo >= desde, Atipica.periodo <= hasta)))).scalars() if con_topes else []
    for a in topes:
        if (a.sku, a.canal) in series and a.esperado is not None:
            series[(a.sku, a.canal)][pos[a.periodo]] = float(a.esperado)
    return periodos, dict(series), dict(montos)


async def _calcular_precios(db) -> dict:
    hasta = ultimo_mes_cerrado()
    desde = sumar_meses(hasta, -11)
    q = select(Venta.sku, func.sum(Venta.monto), func.sum(Venta.cantidad)).where(and_(Venta.periodo >= desde, Venta.periodo <= hasta)).group_by(Venta.sku)
    real = {s_: float(m) / float(c) for s_, m, c in (await db.execute(q)).all() if c and c > 0 and m and m > 0}
    lista = {p.sku: float(p.precio or 0) for p in (await db.execute(select(Producto.sku, Producto.precio))).all()}
    return {"real": real, "lista": lista}


async def precios_reales(db):
    """Regla unica para pasar piezas a pesos: precio promedio real facturado de los ultimos 12 meses (monto / piezas, ya con descuentos y
    devoluciones); si el SKU no vendio en ese lapso, el precio de lista. Devuelve una funcion precio(sku)."""
    from forecast.services import cache
    d = await cache.memo("precios_reales", lambda: _calcular_precios(db))
    return lambda sku: d["real"].get(sku) or d["lista"].get(sku, 0.0)


async def monto_historia(db: AsyncSession, meses: int = 24, sku: str = None, canal: str = None, canales=None) -> dict:
    """Pesos realmente facturados por periodo (ya netos de notas de credito). Devuelve {periodo: monto}."""
    hasta = ultimo_mes_cerrado()
    desde = sumar_meses(hasta, -(meses - 1))
    q = select(Venta.periodo, func.sum(Venta.monto)).where(and_(Venta.periodo >= desde, Venta.periodo <= hasta))
    if sku:
        q = q.where(Venta.sku == sku)
    if canal:
        q = q.where(Venta.canal == canal)
    if canales is not None:
        q = q.where(Venta.canal.in_(list(canales)))
    return {p: float(m or 0) for p, m in (await db.execute(q.group_by(Venta.periodo))).all()}


async def correr(db: AsyncSession, usuario: str, h: int = HORIZONTE) -> dict:
    hasta = ultimo_mes_cerrado()
    periodos, series, montos = await historia(db, hasta)
    abc = motor.clasificar_abc(montos)
    mes0 = int(periodos[0][5:7]) - 1
    futuros = [sumar_meses(hasta, k) for k in range(1, h + 1)]
    corrida = ForecastCorrida(usuario=usuario, ultimo_mes_cerrado=hasta, horizonte=h, series=0, vigente=False)
    db.add(corrida)
    await db.flush()
    filas, metodos, n = [], defaultdict(int), 0
    omitidas = 0
    for (sku, canal), y in series.items():
        # canales que no venden el producto (o dejaron de venderlo): no se genera un estadistico en cero
        if sum(y[-MESES_ACTIVO:]) <= 0:
            omitidas += 1
            continue
        r = motor.pronosticar(y, mes0, h)
        if sum(r["p50"]) < 0.5:          # pronostico que redondea a cero en todo el anio
            omitidas += 1
            continue
        metodos[r["metodo"]] += 1
        tend = r.get("tendencia_prueba")     # la tendencia que se veia al momento de la prueba (sin mirar el futuro)
        n += 1
        for i, p in enumerate(futuros):
            filas.append({"corrida_id": corrida.id, "sku": sku, "canal": canal, "periodo": p, "p10": r["p10"][i], "p50": r["p50"][i],
                          "p90": r["p90"][i], "metodo": r["metodo"], "error_prueba": r["error_prueba"], "rmse": r.get("rmse"), "clase_abc": abc.get(sku, "C"),
                          "clase_xyz": r["xyz"], "sesgo_prueba": r.get("sesgo_prueba"), "tendencia": tend})
    from sqlalchemy import insert
    for i in range(0, len(filas), 5000):
        await db.execute(insert(ForecastValor), filas[i:i + 5000])
    await db.execute(update(ForecastCorrida).where(ForecastCorrida.id != corrida.id).values(vigente=False))
    corrida.vigente, corrida.series = True, n
    # la primera corrida con datos de un mes cerrado queda como forecast oficial del mes siguiente
    ya = (await db.execute(select(ForecastCorrida.id).where(and_(ForecastCorrida.ultimo_mes_cerrado == hasta, ForecastCorrida.oficial == True,  # noqa: E712
                                                                 ForecastCorrida.id != corrida.id)).limit(1))).scalar()
    corrida.oficial = ya is None
    corrida.resumen = json.dumps({"metodos": metodos, "desde": futuros[0], "hasta": futuros[-1], "horizonte_prueba": motor.HORIZONTE_PRUEBA,
                                  "omitidas_sin_venta": omitidas,
                                  "phi": motor.PHI}, ensure_ascii=False)
    await db.commit()
    await depurar(db)
    return {"corrida": corrida.id, "oficial": corrida.oficial, "series": n, "omitidas_sin_venta": omitidas, "ultimo_mes_cerrado": hasta, "metodos": dict(metodos), "periodos": [futuros[0], futuros[-1]]}


CONSERVAR_TRABAJO = int(os.getenv("FORECAST_VERSIONES_TRABAJO", "3"))


async def depurar(db) -> int:
    """Cada corrida ocupa ~14 MB con 4,000 SKU. Se conservan: todas las oficiales (miden la precision), la primera
    de cada mes (respaldo si no hubo oficial), la vigente y las ultimas versiones de trabajo. De las demas se borran
    los valores (el registro de la corrida se queda para la bitacora)."""
    cs = (await db.execute(select(ForecastCorrida).order_by(ForecastCorrida.id))).scalars().all()
    primera = {}
    for c in cs:
        primera.setdefault(c.ultimo_mes_cerrado, c.id)
    trabajo = [c.id for c in cs if not c.oficial and not c.vigente and c.id not in primera.values()]
    borrar = trabajo[:-CONSERVAR_TRABAJO] if CONSERVAR_TRABAJO > 0 else trabajo
    if borrar:
        from sqlalchemy import delete
        await db.execute(delete(ForecastValor).where(ForecastValor.corrida_id.in_(borrar)))
        await db.execute(update(ForecastCorrida).where(ForecastCorrida.id.in_(borrar)).values(series=0))
        await db.commit()
    return len(borrar)


async def corrida_vigente(db):
    return (await db.execute(select(ForecastCorrida).where(ForecastCorrida.vigente == True).order_by(ForecastCorrida.id.desc()).limit(1))).scalar_one_or_none()  # noqa: E712


async def ajustes_vigentes(db: AsyncSession, periodo: str = None, skus=None, estados=("aprobado",), corte=None) -> dict:
    """UNICA regla del plan efectivo: para cada (sku, canal, periodo) manda el ajuste mas reciente (por id) en los estados pedidos.
    La usan el plan, el resumen/precision y el cumplimiento; asi nunca discrepan. corte = solo ajustes resueltos hasta esa fecha."""
    q = select(Ajuste).where(Ajuste.estado.in_(list(estados)))
    if periodo:
        q = q.where(Ajuste.periodo == periodo)
    if skus:
        q = q.where(Ajuste.sku.in_(list(skus)))
    if corte:
        q = q.where(Ajuste.resuelto_en <= corte)
    return {(a.sku, a.canal, a.periodo): a for a in (await db.execute(q.order_by(Ajuste.id))).scalars()}


async def plan(db: AsyncSession, sku: str = None, canal: str = None, canales: set = None, desde: str = None, hasta: str = None, texto: str = None, limite: int = 5000, skus: list = None) -> dict:
    """Plan de demanda = forecast p50, sustituido por el ultimo ajuste aprobado del mismo sku/canal/periodo."""
    c = await corrida_vigente(db)
    if not c:
        return {"corrida": None, "filas": []}
    FV = ForecastValor
    q = select(FV.sku, FV.canal, FV.periodo, FV.p10, FV.p50, FV.p90, FV.metodo, FV.error_prueba, FV.clase_abc, FV.clase_xyz).where(FV.corrida_id == c.id)
    if sku:
        q = q.where(ForecastValor.sku == sku)
    if skus:
        q = q.where(ForecastValor.sku.in_(list(skus)))
    if canal:
        q = q.where(ForecastValor.canal == canal)
    if canales is not None:
        q = q.where(ForecastValor.canal.in_(list(canales)))
    if desde:
        q = q.where(ForecastValor.periodo >= desde)
    if hasta:
        q = q.where(ForecastValor.periodo <= hasta)
    if texto:
        q = q.where(ForecastValor.sku.ilike(f"%{texto.strip()}%"))
    valores = (await db.execute(q.order_by(FV.sku, FV.canal, FV.periodo).limit(limite))).all()
    claves = {(v.sku, v.canal) for v in valores}
    ap_, bo_ = {}, {}
    if claves:
        skus_c = list({k[0] for k in claves}) if len({k[0] for k in claves}) <= 500 else None
        ap_ = await ajustes_vigentes(db, skus=skus_c)
        bo_ = await ajustes_vigentes(db, skus=skus_c, estados=("borrador",))
    filas = []
    for v in valores:
        ap = ap_.get((v.sku, v.canal, v.periodo))
        bo = bo_.get((v.sku, v.canal, v.periodo))
        filas.append({"sku": v.sku, "canal": v.canal, "periodo": v.periodo, "p10": v.p10, "p50": v.p50, "p90": v.p90,
                      "plan": ap.cantidad if ap else v.p50, "ajustado": bool(ap), "ajuste_pendiente": bo.cantidad if bo else None,
                      "metodo": v.metodo, "error_prueba": v.error_prueba, "abc": v.clase_abc, "xyz": v.clase_xyz})
    return {"corrida": {"id": c.id, "fecha": c.fecha.isoformat() if c.fecha else None, "ultimo_mes_cerrado": c.ultimo_mes_cerrado}, "filas": filas}


async def _ultimo_stock(db) -> dict:
    """Stock mas reciente por (erp, sku): suma de almacenes de la ultima foto de cada ERP."""
    out, cortes = defaultdict(float), {}
    for erp, fecha in (await db.execute(select(StockFoto.erp_origen, func.max(StockFoto.fecha)).group_by(StockFoto.erp_origen))).all():
        cortes[erp] = fecha
        for sku, cant, res in (await db.execute(select(StockFoto.sku, func.sum(StockFoto.cantidad), func.sum(StockFoto.reservado)).where(
                and_(StockFoto.erp_origen == erp, StockFoto.fecha == fecha)).group_by(StockFoto.sku))).all():
            out[sku] += float(cant or 0) - float(res or 0)
    return dict(out), {k: v.isoformat() for k, v in cortes.items()}


def semaforo(disponible, ss, punto_reorden, en_camino=0.0):
    """Sin stock y stock de seguridad se miden con lo fisico; el reorden con la posicion de inventario
    (disponible + en camino), porque una OC ya colocada cubre el tiempo de entrega."""
    if disponible <= 0:
        return "sin_stock"
    if ss > 0 and disponible <= ss:
        return "en_seguridad"
    if disponible + en_camino <= punto_reorden:
        return "reordenar"
    return "ok"


async def requerimiento(db: AsyncSession, sku: str = None, factor: float = 1.0, canal_factor: str = None, solo_alertas: bool = False, texto: str = None, solo_estrellas: bool = False) -> dict:
    """Sin simulacion se calcula una sola vez para todos los SKU (cache) y se filtra en memoria."""
    if factor == 1.0 and not canal_factor:
        from forecast.services import cache
        base = await cache.memo("requerimiento", lambda: _requerimiento(db))
        filas = base["filas"]
        if sku:
            filas = [f for f in filas if f["sku"] == sku] or (await _requerimiento(db, sku=sku))["filas"]
        if texto:
            filas = [f for f in filas if texto.strip().upper() in f["sku"].upper()]
        if solo_alertas:
            filas = [f for f in filas if f["semaforo"] != "ok" or f["linea_urgente"] > 0 or f["politica"]["estado"] not in ("ok", "sin_dato")]
        if solo_estrellas:
            filas = [f for f in filas if f.get("cuadrante") == "estrella"]
        return {**base, "filas": filas}
    return await _requerimiento(db, sku, factor, canal_factor, solo_alertas, texto, solo_estrellas)


async def _requerimiento(db: AsyncSession, sku: str = None, factor: float = 1.0, canal_factor: str = None, solo_alertas: bool = False, texto: str = None, solo_estrellas: bool = False) -> dict:
    """Requerimiento de compra por SKU.
    linea_demanda = max(0, demanda_cobertura - excedente)   donde excedente = max(0, disponible + en_camino - ss)
    linea_urgente = max(0, ss - (disponible + en_camino))   reposicion del stock de seguridad
    total = max(0, demanda_cobertura + ss - disponible - en_camino)
    factor / canal_factor: simulacion (multiplica la demanda del plan, de un canal o de todos)."""
    prox = sumar_meses(ultimo_mes_cerrado(), 1)
    datos = await plan(db, sku=sku, desde=prox, texto=texto, limite=200000)
    demanda = defaultdict(lambda: defaultdict(float))
    for f in datos["filas"]:
        mult = factor if (canal_factor in (None, "", f["canal"])) else 1.0
        demanda[f["sku"]][f["periodo"]] += float(f["plan"] or 0) * mult
    stock, cortes = await _ultimo_stock(db)
    ss = defaultdict(float)
    reglas_auto = defaultdict(int)
    for r in (await db.execute(select(StockSeguridad))).scalars():
        ss[r.sku] += float(r.minimo or 0)
        if r.disparador == "auto":
            reglas_auto[r.sku] += 1
    camino, camino_pronto = defaultdict(float), defaultdict(float)
    primera_llegada = {}
    limite_pronto = hoy() + timedelta(days=45)
    from forecast.services import politica
    par_oc = await politica.leer(db)
    camino_cot = defaultdict(float)
    for o in (await db.execute(select(OcAbierta))).scalars():
        pend = politica.cantidad_en_camino(o, par_oc, hoy())
        camino[o.sku] += pend
        if o.tipo == "cotizacion":
            camino_cot[o.sku] += pend
        if o.fecha_esperada and o.fecha_esperada <= limite_pronto:
            camino_pronto[o.sku] += pend
        if pend > 0:
            f = o.fecha_esperada or hoy()
            primera_llegada[o.sku] = min(primera_llegada.get(o.sku, f), f)
    skus = set(demanda) | set(ss) | ({sku} if sku else set())
    if sku:
        skus = {sku}
    if texto:
        skus = {s for s in skus if texto.strip().upper() in s.upper()}
    prods = {p.sku: p for p in (await db.execute(select(Producto).where(Producto.sku.in_(list(skus))))).scalars()} if skus else {}
    periodos = sorted({p for d in demanda.values() for p in d})
    # variabilidad mensual de la demanda (ultimos 12 meses, todos los canales) y clase ABC: base del stock de seguridad sugerido
    import statistics
    _, hist12, _ = await historia(db, meses=12, sku=sku)
    por_sku = defaultdict(lambda: [0.0] * 12)
    for (s_, _c), y in hist12.items():
        for i, v in enumerate(y[-12:]):
            por_sku[s_][i] += v
    abc = {}
    err_var = defaultdict(float)     # suma de varianzas del error por canal (los canales se suponen independientes)
    vig = await corrida_vigente(db)
    if vig:
        FV = ForecastValor
        for s_, a, rmse, wape, prom in (await db.execute(select(FV.sku, FV.clase_abc, FV.rmse, FV.error_prueba, func.avg(FV.p50)).where(
                FV.corrida_id == vig.id).group_by(FV.sku, FV.canal, FV.clase_abc, FV.rmse, FV.error_prueba))).all():
            abc[s_] = a or "C"
            if rmse is not None:
                err_var[s_] += float(rmse) ** 2
            elif wape is not None and prom:
                err_var[s_] += (1.25 * float(wape) * float(prom)) ** 2     # error absoluto medio x 1.25 ~ desviacion
    from forecast.services import margen, politica
    from forecast.services import cache
    mg = (await cache.memo("margen", lambda: margen.calcular(db)))["skus"]
    cuad = {k: v["cuadrante"] for k, v in mg.items()}
    params = await politica.leer(db)
    if solo_estrellas:
        skus = {s for s in skus if cuad.get(s) == "estrella"}
    filas = []
    for s in skus:
        pr_ = prods.get(s)
        lt = (pr_.lead_time_meses if pr_ and pr_.lead_time_meses else pr_.lead_time_odoo if pr_ and pr_.lead_time_odoo else params["lead_time_defecto"])
        meses_plan = [demanda[s].get(p, 0.0) for p in periodos]
        prom = (sum(meses_plan[:12]) / max(1, len(meses_plan[:12]))) if meses_plan else 0.0
        dem_lt = prom * lt
        dem_cob = sum(meses_plan[:COBERTURA_MESES])
        disp, ssv, cam = stock.get(s, 0.0), ss.get(s, 0.0), camino.get(s, 0.0)
        excedente = max(0.0, disp + cam - ssv)
        urgente = max(0.0, ssv - (disp + cam))
        lin_dem = max(0.0, dem_cob - excedente)
        pr = ssv + dem_lt
        sem = semaforo(disp, ssv, pr, cam)
        y12 = por_sku.get(s)
        sigma = statistics.pstdev(y12) if y12 and sum(y12) > 0 else 0.0
        clase = abc.get(s, "C")
        if s in err_var and err_var[s] > 0:
            sig_d, fuente = math.sqrt(err_var[s]), "error_forecast"
        else:
            sig_d, fuente = sigma, "variacion_venta"
        m_ = mg.get(s)
        costo_u = float(pr_.costo or 0) if pr_ else 0.0
        if m_ and m_.get("piezas"):
            cu = m_["utilidad"] / m_["piezas"]
        elif pr_ and pr_.precio and costo_u:
            cu = float(pr_.precio) - costo_u
        else:
            cu = None
        llegada = primera_llegada.get(s)
        pol = politica.calcular(d=prom, sigma_d=sig_d, fuente_sigma=fuente, lt=lt, costo=costo_u, cu=cu,
                                criticidad=pr_.criticidad if pr_ else None, moq=(pr_.moq or pr_.moq_odoo) if pr_ else None,
                                multiplo=pr_.multiplo if pr_ else None, disponible=disp, en_camino=cam,
                                meses_llegada=max(0.0, (llegada - hoy()).days / 30.44) if llegada else None,
                                p=params, ns_respaldo=NIVEL_SERVICIO[clase])
        ss_sug = pol["stock_seguridad"]
        if ss_sug <= 0:
            ss_eval = "sin_dato"
        elif ssv < ss_sug * 0.7:
            ss_eval = "bajo"
        elif ssv > ss_sug * 1.5:
            ss_eval = "alto"
        else:
            ss_eval = "adecuado"
        if solo_alertas and sem == "ok" and urgente == 0 and pol["estado"] in ("ok", "sin_dato"):
            continue
        sugerencia = ""
        if urgente > 0:
            sugerencia = ("Hay OC en camino: revisar si se puede adelantar o hacer traspaso entre almacenes antes de comprar."
                          if camino_pronto.get(s) else "Revisar traspaso entre almacenes; si no hay, compra urgente.")
        p = prods.get(s)
        filas.append({"sku": s, "descripcion": p.descripcion if p else "", "disponible": round(disp, 2), "stock_seguridad": round(ssv, 2),
                      "en_camino": round(cam, 2), "en_camino_cotizado": round(camino_cot.get(s, 0.0), 2), "en_camino_45_dias": round(camino_pronto.get(s, 0.0), 2),
                      "demanda_mensual": round(prom, 2), "demanda_cobertura": round(dem_cob, 2), "punto_reorden": round(pr, 2),
                      "linea_demanda": round(lin_dem, 2), "linea_urgente": round(urgente, 2), "total": round(lin_dem + urgente, 2),
                      "monto_estimado": round((lin_dem + urgente) * (p.costo if p and p.costo else 0), 2),
                      "semaforo": sem, "cuadrante": cuad.get(s), "clase_abc": clase, "ss_sugerido": ss_sug, "ss_evaluacion": ss_eval,
                      "nivel_servicio": pol["nivel_servicio"], "desviacion_mensual": round(sigma, 2), "politica": pol, "lead_time_meses": lt, "reglas_odoo_automaticas": reglas_auto.get(s, 0), "sugerencia": sugerencia})
    orden = {"sin_stock": 0, "en_seguridad": 1, "reordenar": 2, "ok": 3}
    # dentro del mismo semaforo, las estrellas (mucha venta y mucho margen) van primero
    filas.sort(key=lambda f: (orden[f["semaforo"]], f["cuadrante"] != "estrella", -f["total"]))
    return {"cortes_stock": cortes, "cobertura_meses": COBERTURA_MESES, "factor": factor, "canal_factor": canal_factor or None, "filas": filas}


async def detectar_atipicas(db: AsyncSession, periodo: str = None) -> dict:
    """Ventas muy altas: mes en curso y ultimo cerrado. Caidas (posible falta de existencias): ultimos CAIDA_MESES meses cerrados.
    Con periodo, solo ese mes. Una sola lectura de historia para todos los meses."""
    cerrado = ultimo_mes_cerrado()
    altas = [periodo] if periodo else [cerrado, sumar_meses(cerrado, 1)]
    bajas = ([periodo] if periodo and periodo <= cerrado else []) if periodo else [sumar_meses(cerrado, -i) for i in range(CAIDA_MESES)]
    objetivos = sorted(set(altas) | set(bajas))
    hasta = objetivos[-1]
    meses = 25 + len(rango_periodos(objetivos[0], hasta)) - 1
    periodos, series, _ = await historia(db, hasta=hasta, meses=meses, con_perdidas=False)
    _, con_perd, _ = await historia(db, hasta=hasta, meses=meses)   # las caidas ya cubiertas con venta perdida no se vuelven a marcar
    pos = {p: i for i, p in enumerate(periodos)}
    montos = {(s, c, p): float(m or 0) for s, c, p, m in (await db.execute(select(Venta.sku, Venta.canal, Venta.periodo, func.sum(Venta.monto)).where(
        Venta.periodo.in_(objetivos)).group_by(Venta.sku, Venta.canal, Venta.periodo))).all()}
    existentes = {(a.sku, a.canal, a.periodo) for a in (await db.execute(select(Atipica).where(Atipica.periodo.in_(objetivos)))).scalars()}
    eventos = {(e.sku, e.canal) for e in (await db.execute(select(Evento))).scalars()}
    doce = sumar_meses(cerrado, -11)
    precio = {s: float(m or 0) / float(q) for s, m, q in (await db.execute(select(Venta.sku, func.sum(Venta.monto), func.sum(Venta.cantidad)).where(
        and_(Venta.periodo >= doce, Venta.periodo <= cerrado)).group_by(Venta.sku))).all() if q and q > 0}
    nuevas = {"altas": 0, "caidas": 0}
    for (sku, canal), y in series.items():
        for obj in objetivos:
            i = pos[obj]
            if (sku, canal, obj) in existentes:
                continue
            hist = y[max(0, i - 24):i]
            hist = hist[next((k for k, v in enumerate(hist) if v > 0), len(hist)):]
            monto = montos.get((sku, canal, obj), 0.0)
            if obj in altas:
                alto, _, esperado, umbral = motor.atipico(hist, y[i], ATIPICA_K)
                if alto and monto >= ATIPICA_MONTO_MIN:
                    db.add(Atipica(sku=sku, canal=canal, periodo=obj, cantidad=y[i], esperado=esperado, umbral=umbral, monto=monto,
                                   direccion="alta", notificada=(sku, canal) in eventos))
                    nuevas["altas"] += 1
                    continue
            if obj in bajas:
                hp = con_perd.get((sku, canal), y)
                cae, esperado = motor.caida(hp[max(0, i - 24):i], hp[i], CAIDA_PCT, CAIDA_MIN_PIEZAS)
                impacto = (esperado - hp[i]) * precio.get(sku, 0.0) if cae else 0.0
                if cae and impacto >= CAIDA_MONTO_MIN:
                    db.add(Atipica(sku=sku, canal=canal, periodo=obj, cantidad=y[i], esperado=esperado, impacto=round(impacto, 2),
                                   umbral=round(esperado * (1 - CAIDA_PCT), 2), monto=monto, direccion="baja", notificada=False))
                    nuevas["caidas"] += 1
    await db.commit()
    return {"nuevas": nuevas["altas"] + nuevas["caidas"], **nuevas, "periodos": objetivos}


async def existencia_en_mes(db: AsyncSession, pares: list) -> dict:
    """Evidencia de falta de existencias: por (sku, periodo), dias con foto de inventario y dias con disponible en cero.
    Las fotos se guardan una por dia desde que corre la actualizacion diaria; meses anteriores quedan sin dato."""
    if not pares:
        return {}
    skus = sorted({s for s, _ in pares})
    pers = sorted({p for _, p in pares})
    desde, hasta = date.fromisoformat(pers[0] + "-01"), date.fromisoformat(sumar_meses(pers[-1], 1) + "-01")
    dias = defaultdict(lambda: [0, 0, None])
    q = select(StockFoto.sku, StockFoto.fecha, func.sum(StockFoto.cantidad - StockFoto.reservado)).where(
        and_(StockFoto.sku.in_(skus), StockFoto.fecha >= desde, StockFoto.fecha < hasta)).group_by(StockFoto.sku, StockFoto.fecha)
    for sku, f, disp in (await db.execute(q)).all():
        d = dias[(sku, f.isoformat()[:7])]
        disp = float(disp or 0)
        d[0] += 1
        d[1] += disp <= 0
        d[2] = disp if d[2] is None else min(d[2], disp)
    return {k: {"dias_foto": v[0], "dias_sin_existencia": v[1], "minimo": v[2]} for k, v in dias.items()}


MESES_NOMBRE = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]


def explicar(hist: list, mes0: int, periodos: list | None = None) -> dict | None:
    """Tendencia x temporada en palabras sencillas para el detalle del SKU y para el asistente."""
    d = motor.descomponer(hist, mes0)
    if not d:
        return None
    lect = []
    if d["picos"] and periodos:
        nombres = [f"{MESES_NOMBRE[int(periodos[i][5:7]) - 1]} {periodos[i][:4]}" for i in d["picos"] if i < len(periodos)]
        d["picos_periodos"] = [periodos[i] for i in d["picos"] if i < len(periodos)]
        lect.append(f"Ojo: {', '.join(nombres)} se sale{'n' if len(nombres) > 1 else ''} mucho de lo normal. Para leer la temporada se tomó como un mes alto pero normal; "
                    "si fue un pedido único, márcalo en Seguimiento > Ventas atípicas para que el pronóstico tampoco lo cuente.")
    c = d["cambio_mensual_pct"]
    if abs(c) < 0.005:
        lect.append("La tendencia está estable: sin contar la temporada, vende más o menos lo mismo cada mes.")
    else:
        lect.append(f"La tendencia va {'al alza' if c > 0 else 'a la baja'}: sin contar la temporada, cambia cerca de {abs(c) * 100:.1f} % al mes (se modera hacia el futuro).")
    if d["con_temporada"]:
        f = d["factores"]
        alto = sorted(range(12), key=lambda m: -f[m])[:3]
        bajo = sorted(range(12), key=lambda m: f[m])[:2]
        if max(f) - min(f) < 0.25:
            lect.append("La temporada es suave: ningún mes se separa mucho del promedio.")
        else:
            lect.append("Meses fuertes: " + ", ".join(f"{MESES_NOMBRE[m]} ({f[m]:.2f}×)" for m in alto) + ". Meses flojos: "
                        + ", ".join(f"{MESES_NOMBRE[m]} ({f[m]:.2f}×)" for m in bajo) + ".")
        lect.append("Un factor de 1.30× significa que ese mes suele vender 30 % arriba de la tendencia; 0.70× significa 30 % abajo.")
    else:
        lect.append("Todavía no hay dos años de ventas regulares, así que no se calcula temporada: el pronóstico solo sigue la tendencia.")
    d["lecturas"] = lect
    return d



async def vista_general(db, canales: set | None = None) -> dict:
    """Sumatoria del forecast (plan con ajustes aprobados) por mes: total y por canal, en piezas y en pesos, contra
    lo vendido los ultimos 12 meses. Pesos = piezas x precio real de venta (venta/piezas de 12 meses; si no hay, lista)."""
    c = await corrida_vigente(db)
    if not c:
        return {"corrida": None, "periodos": [], "canales": [], "lecturas": ["Aún no hay forecast calculado."]}
    desde = sumar_meses(c.ultimo_mes_cerrado, 1)
    periodos = [sumar_meses(desde, k) for k in range(12)]
    filas = (await plan(db, canales=canales, desde=periodos[0], hasta=periodos[-1], limite=500000))["filas"]
    precio = await precios_reales(db)
    por = defaultdict(lambda: {"meses": defaultdict(float), "monto_meses": defaultdict(float), "p10": defaultdict(float), "p90": defaultdict(float), "skus": set()})
    for f in filas:
        v = float(f["plan"] or 0)
        x = por[f["canal"]]
        x["meses"][f["periodo"]] += v
        x["monto_meses"][f["periodo"]] += v * precio(f["sku"])
        x["p10"][f["periodo"]] += float(f["p10"] or 0)
        x["p90"][f["periodo"]] += float(f["p90"] or 0)
        x["skus"].add(f["sku"])
    # lo vendido en los 12 meses cerrados, mismos canales
    ini = sumar_meses(c.ultimo_mes_cerrado, -11)
    q = select(Venta.canal, Venta.periodo, func.sum(Venta.cantidad), func.sum(Venta.monto)).where(
        and_(Venta.periodo >= ini, Venta.periodo <= c.ultimo_mes_cerrado)).group_by(Venta.canal, Venta.periodo)
    real = defaultdict(lambda: {"piezas": 0.0, "monto": 0.0, "meses": defaultdict(float)})
    for ca, per, q_, m_ in (await db.execute(q)).all():
        if canales is not None and ca not in canales:
            continue
        real[ca]["piezas"] += float(q_ or 0)
        real[ca]["monto"] += float(m_ or 0)
        real[ca]["meses"][per] += float(q_ or 0)
    out = []
    for ca, x in por.items():
        tot = sum(x["meses"].values())
        r = real.get(ca, {"piezas": 0.0, "monto": 0.0})
        out.append({"canal": ca, "skus": len(x["skus"]), "meses": {p: round(x["meses"].get(p, 0.0), 1) for p in periodos},
                    "monto_meses": {p: round(x["monto_meses"].get(p, 0.0), 2) for p in periodos},
                    "total": round(tot, 1), "monto": round(sum(x["monto_meses"].values()), 2),
                    "real_12m": round(r["piezas"], 1), "monto_real_12m": round(r["monto"], 2),
                    "variacion": round(tot / r["piezas"] - 1, 4) if r["piezas"] > 0 else None})
    out.sort(key=lambda z: -z["monto"])
    total = {"meses": {p: round(sum(z["meses"][p] for z in out), 1) for p in periodos},
             "monto_meses": {p: round(sum(z["monto_meses"][p] for z in out), 2) for p in periodos},
             "p10": {p: round(sum(x["p10"].get(p, 0.0) for x in por.values()), 1) for p in periodos},
             "p90": {p: round(sum(x["p90"].get(p, 0.0) for x in por.values()), 1) for p in periodos}}
    total["total"] = round(sum(total["meses"].values()), 1)
    total["monto"] = round(sum(total["monto_meses"].values()), 2)
    total["real_12m"] = round(sum(z["real_12m"] for z in out), 1)
    total["monto_real_12m"] = round(sum(z["monto_real_12m"] for z in out), 2)
    total["variacion"] = round(total["total"] / total["real_12m"] - 1, 4) if total["real_12m"] else None
    total["skus"] = len({s_ for x in por.values() for s_ in x["skus"]})
    historia = {ca: {p: round(v, 1) for p, v in real[ca]["meses"].items()} for ca in real}
    lect = []
    if total["variacion"] is not None:
        v = total["variacion"]
        lect.append(f"Para los próximos 12 meses se esperan {total['total']:,.0f} piezas (${total['monto']:,.0f}), "
                    + ("prácticamente lo mismo que" if abs(v) < 0.01 else f"{abs(v) * 100:.0f} % {'más' if v > 0 else 'menos'} que")
                    + " lo vendido en los últimos 12 meses.")
    sube = [z for z in out if z["variacion"] is not None and z["variacion"] >= 0.10 and z["canal"] != "SIN CANAL"]
    baja = [z for z in out if z["variacion"] is not None and z["variacion"] <= -0.10 and z["canal"] != "SIN CANAL"]
    sc = next((z for z in out if z["canal"] == "SIN CANAL"), None)
    if sc and total["total"]:
        lect.append(f"{sc['total'] / total['total'] * 100:.0f} % del plan ({sc['total']:,.0f} piezas) está en SIN CANAL: asigna sus vendedores o equipos en Administración para repartirlo.")
    if sube:
        lect.append("Crecen más de 10 %: " + ", ".join(f"{z['canal']} ({z['variacion'] * 100:+.0f} %)" for z in sube[:4]) + ".")
    if baja:
        lect.append("Bajan más de 10 %: " + ", ".join(f"{z['canal']} ({z['variacion'] * 100:+.0f} %)" for z in baja[:4]) + ". Conviene confirmarlo con el gerente del canal.")
    if out:
        pico = max(periodos, key=lambda p: total["meses"][p])
        valle = min(periodos, key=lambda p: total["meses"][p])
        lect.append(f"El mes más fuerte del plan es {MESES_NOMBRE[int(pico[5:7]) - 1]} y el más flojo {MESES_NOMBRE[int(valle[5:7]) - 1]}.")
    resumen = json.loads(c.resumen or "{}")
    if resumen.get("omitidas_sin_venta"):
        lect.append(f"Se omitieron {resumen['omitidas_sin_venta']:,} combinaciones de producto y canal que no vendieron en {MESES_ACTIVO} meses: no se pronostican en cero.")
    return {"corrida": {"id": c.id, "ultimo_mes_cerrado": c.ultimo_mes_cerrado, "oficial": bool(c.oficial)}, "periodos": periodos,
            "total": total, "canales": out, "historia": historia, "lecturas": lect}
