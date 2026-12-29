from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import ForecastCorrida, ForecastValor, Producto, Usuario, Venta
from sqlalchemy import func
from forecast.auth import planeacion, lectura, bitacora, canales_de, puede_canal, datos_empresa
from forecast.services import forecast, proyeccion, cache
from forecast.services.util import sumar_meses, ultimo_mes_cerrado

router = APIRouter()


@router.post("/correr")
async def correr(db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    r = await forecast.correr(db, u.usuario)
    if not r["series"]:
        raise HTTPException(400, "No hay ventas cargadas para pronosticar. Sincroniza Odoo o sube los archivos primero.")
    await bitacora(db, u.usuario, "forecast", str(r))
    return r


@router.get("/corridas")
async def corridas(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    return [{"id": c.id, "fecha": c.fecha.isoformat() if c.fecha else None, "usuario": c.usuario, "ultimo_mes_cerrado": c.ultimo_mes_cerrado,
             "series": c.series, "vigente": c.vigente, "oficial": bool(c.oficial)} for c in (await db.execute(select(ForecastCorrida).order_by(ForecastCorrida.id.desc()).limit(24))).scalars()]


@router.post("/corridas/{cid}/oficial")
async def marcar_oficial(cid: int, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    """Solo puede haber un forecast oficial por mes: el que se usa para medir la precision."""
    from sqlalchemy import update
    c = (await db.execute(select(ForecastCorrida).where(ForecastCorrida.id == cid))).scalar_one_or_none()
    if not c:
        raise HTTPException(404, "Corrida no encontrada.")
    await db.execute(update(ForecastCorrida).where(ForecastCorrida.ultimo_mes_cerrado == c.ultimo_mes_cerrado).values(oficial=False))
    c.oficial = True
    await db.commit()
    await bitacora(db, u.usuario, "forecast_oficial", f"corrida {cid} (historia hasta {c.ultimo_mes_cerrado})")
    return {"ok": True}


@router.get("/plan")
async def plan(sku: str = "", canal: str = "", texto: str = "", desde: str = "", hasta: str = "", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    if canal and not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    desde = desde or sumar_meses(ultimo_mes_cerrado(), 1)
    hasta = hasta or sumar_meses(desde, 11)
    return await forecast.plan(db, sku=sku or None, canal=canal or None, canales=canales_de(u), desde=desde, hasta=hasta, texto=texto or None)


@router.get("/serie")
async def serie(sku: str, canal: str = "", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Historia mensual (24 meses) + plan para un SKU, de un canal o de todos los permitidos."""
    if canal and not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    periodos, series, _ = await forecast.historia(db, meses=forecast.MESES_HISTORIA, sku=sku, canal=canal or None)
    permitidos = canales_de(u)
    hist = [0.0] * len(periodos)
    for (s, c), y in series.items():
        if permitidos is None or c in permitidos:
            hist = [a + b for a, b in zip(hist, y)]
    p = await forecast.plan(db, sku=sku, canal=canal or None, canales=permitidos, desde=sumar_meses(ultimo_mes_cerrado(), 1))
    fut = {}
    for f in p["filas"]:
        x = fut.setdefault(f["periodo"], {"periodo": f["periodo"], "p10": 0, "p50": 0, "p90": 0, "plan": 0})
        for k in ("p10", "p50", "p90", "plan"):
            x[k] += f[k] or 0
    explicacion = forecast.explicar(hist, int(periodos[0][5:7]) - 1, periodos) if periodos else None
    precio = (await forecast.precios_reales(db))(sku)
    pesos_h = await forecast.monto_historia(db, meses=forecast.MESES_HISTORIA, sku=sku, canal=canal or None, canales=permitidos)
    plan_s = sorted(fut.values(), key=lambda x: x["periodo"])
    for x in plan_s:     # pesos del plan = piezas x precio real de venta del SKU
        x["monto"] = round(x["plan"] * precio, 2)
        x["monto_p10"], x["monto_p90"] = round(x["p10"] * precio, 2), round(x["p90"] * precio, 2)
    return {"sku": sku, "canal": canal or None, "precio": round(precio, 2),
            "historia": [{"periodo": a, "demanda": b, "monto": round(pesos_h.get(a, 0.0), 2)} for a, b in list(zip(periodos, hist))[-24:]],
            "plan": plan_s, "metodo": p["filas"][0]["metodo"] if p["filas"] else None,
            "explicacion": explicacion}


ORDEN_POL = ["quiebre", "urge_anticipar", "critico", "ordenar", "ok", "sobreinventario", "sin_dato"]


@router.get("/compras")
async def compras(sku: str = "", texto: str = "", solo_alertas: bool = False, solo_estrellas: bool = False, factor: float = 1.0, canal_factor: str = "",
                  vista: str = "", estado: str = "", limite: int = 300, db: AsyncSession = Depends(get_db), u: Usuario = Depends(datos_empresa)):
    """Requerimiento de compra. vista=politica|odoo ordena y resume en el servidor y devuelve solo 'limite' filas
    (0 = todas, para el CSV); asi el navegador no recibe miles de filas que no va a mostrar."""
    if not 0 <= factor <= 5:
        raise HTTPException(400, "El factor de simulación debe estar entre 0 y 5.")
    r = await forecast.requerimiento(db, sku=sku or None, factor=factor, canal_factor=canal_factor or None, solo_alertas=solo_alertas and vista != "politica",
                                     texto=texto or None, solo_estrellas=solo_estrellas)
    if vista not in ("politica", "odoo"):
        return r
    filas = r["filas"]
    if vista == "politica":
        conteo = {}
        for f in filas:
            k = f["politica"]["estado"]
            c = conteo.setdefault(k, {"n": 0, "monto": 0.0})
            c["n"] += 1
            c["monto"] += f["politica"]["valor_exceso"] if k == "sobreinventario" else f["politica"]["valor_compra"]
        if solo_alertas:
            filas = [f for f in filas if f["politica"]["estado"] not in ("ok", "sin_dato")]
        if estado:
            filas = [f for f in filas if f["politica"]["estado"] == estado]
        filas = sorted(filas, key=lambda f: (ORDEN_POL.index(f["politica"]["estado"]) if f["politica"]["estado"] in ORDEN_POL else 9,
                                             f.get("cuadrante") != "estrella", -f["politica"]["valor_compra"]))
        extra = {"conteo": {k: {"n": v["n"], "monto": round(v["monto"], 2)} for k, v in conteo.items()}}
    else:
        extra = {"resumen": {"con_compra": sum(1 for f in filas if f["total"] > 0), "urgentes": round(sum(f["linea_urgente"] for f in filas), 1),
                             "monto": round(sum(f["monto_estimado"] for f in filas), 2), "filas": len(filas)}}
    total = len(filas)
    return {**{k: v for k, v in r.items() if k != "filas"}, **extra, "total_filas": total, "filas": filas[:limite] if limite > 0 else filas}


@router.get("/general")
async def general(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Vista general: sumatoria del plan por mes, total y por canal, contra los ultimos 12 meses."""
    from forecast.services import cache
    c = canales_de(u)
    return await cache.memo(("forecast_general", tuple(sorted(c)) if c else None), lambda: forecast.vista_general(db, c))


@router.get("/series")
async def series(texto: str = "", canal: str = "", abc: str = "", pagina: int = 1, por_pagina: int = 50, orden: str = "sku", vista: str = "canal",
                 db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Plan paginado con los 12 meses en columnas. vista=canal: una fila por SKU x canal; vista=sku: una fila por SKU
    con la suma de sus canales. Busca por SKU o descripcion. Las series que suman cero en el anio no se muestran."""
    if canal and not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    c = await forecast.corrida_vigente(db)
    if not c:
        return {"corrida": None, "periodos": [], "total": 0, "series": []}
    por_sku = vista == "sku"
    FV = ForecastValor
    cols = (FV.sku,) if por_sku else (FV.sku, FV.canal)
    q = select(*cols, func.sum(FV.p50).label("tot")).where(FV.corrida_id == c.id)
    if orden == "monto":      # pesos = piezas x precio real de 12 meses (o lista); se resuelve en SQL para ordenar y paginar
        ult = ultimo_mes_cerrado()
        real = (select(Venta.sku.label("sku"), (func.sum(Venta.monto) / func.nullif(func.sum(Venta.cantidad), 0)).label("pr"))
                .where(Venta.periodo >= sumar_meses(ult, -11), Venta.periodo <= ult).group_by(Venta.sku).subquery())
        q = (select(*cols, func.sum(FV.p50).label("tot"), func.sum(FV.p50 * func.coalesce(real.c.pr, Producto.precio, 0)).label("tot_monto"))
             .select_from(FV).outerjoin(real, real.c.sku == FV.sku).outerjoin(Producto, Producto.sku == FV.sku).where(FV.corrida_id == c.id))
    permitidos = canales_de(u)
    if permitidos is not None:
        q = q.where(FV.canal.in_(list(permitidos)))
    if canal:
        q = q.where(FV.canal == canal)
    if abc in ("A", "B", "C"):
        q = q.where(FV.clase_abc == abc)
    if texto.strip():
        t = f"%{texto.strip()}%"
        q = q.where(FV.sku.ilike(t) | FV.sku.in_(select(Producto.sku).where(Producto.descripcion.ilike(t))))
    q = q.group_by(*cols).having(func.sum(FV.p50) >= 0.5)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar()
    if orden == "monto":
        q = q.order_by(func.sum(FV.p50 * func.coalesce(real.c.pr, Producto.precio, 0)).desc(), *cols)
    else:
        q = q.order_by(func.sum(FV.p50).desc(), FV.sku) if orden == "volumen" else q.order_by(*cols)
    por_pagina = max(10, min(200, por_pagina))
    claves = [tuple(r[:len(cols)]) for r in (await db.execute(q.offset((max(1, pagina) - 1) * por_pagina).limit(por_pagina))).all()]
    desde = sumar_meses(c.ultimo_mes_cerrado, 1)
    hasta = sumar_meses(desde, 11)
    skus = list({k[0] for k in claves})
    set_claves = set(claves)
    filtro = {canal} if canal else permitidos
    filas = (await forecast.plan(db, canales=filtro, desde=desde, hasta=hasta, skus=skus, limite=100000))["filas"] if skus else []
    desc = {p.sku: p.descripcion for p in (await db.execute(select(Producto).where(Producto.sku.in_(skus)))).scalars()} if skus else {}
    precio = await forecast.precios_reales(db)
    por = {}
    for f in filas:
        k = (f["sku"],) if por_sku else (f["sku"], f["canal"])
        if k not in set_claves:
            continue
        x = por.setdefault(k, {"sku": f["sku"], "canal": None if por_sku else f["canal"], "canales": set(), "descripcion": desc.get(f["sku"], ""),
                               "metodo": f["metodo"], "error_prueba": f["error_prueba"], "abc": f["abc"], "xyz": f["xyz"], "meses": {}, "total": 0.0, "pendientes": 0})
        x["canales"].add(f["canal"])
        m = x["meses"].setdefault(f["periodo"], {"plan": 0.0, "p10": 0.0, "p50": 0.0, "p90": 0.0, "ajustado": False, "pendiente": None})
        for campo in ("plan", "p10", "p50", "p90"):
            m[campo] += float(f[campo] or 0)
        m["monto"] = m.get("monto", 0.0) + float(f["plan"] or 0) * precio(f["sku"])
        m["ajustado"] = m["ajustado"] or f["ajustado"]
        if f["ajuste_pendiente"] is not None:
            m["pendiente"] = (m["pendiente"] or 0) + f["ajuste_pendiente"]
            x["pendientes"] += 1
        x["total"] += f["plan"] or 0
        x["monto_total"] = x.get("monto_total", 0.0) + float(f["plan"] or 0) * precio(f["sku"])
        x["precio"] = round(precio(f["sku"]), 2)
    salida = []
    for k in claves:
        if k in por:
            x = por[k]
            x["canales"] = sorted(x["canales"])
            x["monto_total"] = round(x.get("monto_total", 0.0), 2)
            for m in x["meses"].values():
                m["monto"] = round(m.get("monto", 0.0), 2)
            if por_sku and len(x["canales"]) > 1:
                x["metodo"] = None          # cada canal puede usar un metodo distinto
            salida.append(x)
    return {"corrida": {"id": c.id, "fecha": c.fecha.isoformat() if c.fecha else None, "ultimo_mes_cerrado": c.ultimo_mes_cerrado},
            "periodos": [sumar_meses(desde, k) for k in range(12)], "total": total, "pagina": pagina, "por_pagina": por_pagina, "vista": "sku" if por_sku else "canal",
            "series": salida}



@router.get("/proyeccion")
async def proyeccion_sku(sku: str, factor: float = 1.0, canal_factor: str = "", meses: int = 12, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Stock proyectado mes a mes de un SKU: existencia + OC en camino - ventas pronosticadas (bajo/esperado/alto), con fecha de reabasto."""
    if not 0 <= factor <= 5 or not 3 <= meses <= 24:
        raise HTTPException(400, "Factor entre 0 y 5 y de 3 a 24 meses.")
    if canal_factor and not puede_canal(u, canal_factor):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    return await proyeccion.detalle(db, sku, canales=canales_de(u), factor=factor, canal_factor=canal_factor or None, horizonte=meses)


@router.get("/proyeccion/resumen")
async def proyeccion_resumen(factor: float = 1.0, canal_factor: str = "", texto: str = "", estado: str = "", limite: int = 300,
                             db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Calendario de reabasto: por SKU, cuando toca ordenar (agota / ordenar ya / ordenar pronto / ok) en cada escenario."""
    if not 0 <= factor <= 5:
        raise HTTPException(400, "El factor debe estar entre 0 y 5.")
    if canal_factor and not puede_canal(u, canal_factor):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    canales = canales_de(u)
    clave = f"proyeccion|{factor}|{canal_factor}|{texto}|{sorted(canales) if canales is not None else None}"
    r = await cache.memo(clave, lambda: proyeccion.resumen(db, canales=canales, factor=factor, canal_factor=canal_factor or None, texto=texto or None))
    filas = [f for f in r["filas"] if not estado or f["estado"] == estado]
    return {**{k: v for k, v in r.items() if k != "filas"}, "total_filas": len(filas), "filas": filas[:limite] if limite > 0 else filas}
