from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import UsoIA, Usuario
from forecast.auth import lectura, solo_admin
from forecast.services import ia, proyeccion, cache
from forecast.auth import canales_de, puede_canal, ve_empresa
from forecast.services.util import periodo, hoy

router = APIRouter()


@router.get("/estado")
async def estado(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    return await ia.estado(db)


@router.post("/chat")
async def chat(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    historial = body.get("mensajes") or []
    if not isinstance(historial, list):
        raise HTTPException(400, "Formato inválido.")
    try:
        r = await ia.conversar(db, u, historial, body.get("contexto"))
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    if any(a["herramienta"] == "proponer_ajuste" and a["ok"] for a in r.get("acciones", [])):
        from forecast.services import cache
        cache.limpiar()          # el chat no invalida la cache salvo que haya dejado un ajuste en borrador
    return r


@router.get("/uso")
async def uso(db: AsyncSession = Depends(get_db), u: Usuario = Depends(solo_admin)):
    filas = (await db.execute(select(UsoIA.usuario, func.count(), func.sum(UsoIA.costo_usd)).where(UsoIA.periodo == periodo(hoy()))
                              .group_by(UsoIA.usuario))).all()
    return [{"usuario": a, "consultas": n, "costo_mxn": round(float(c or 0) * ia.TIPO_CAMBIO, 2)} for a, n, c in filas]


@router.post("/sugerir-proyeccion")
async def sugerir_proyeccion(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """CLERbot sugiere sobre la proyeccion de stock de un SKU. El calculo lo hace el sistema; la IA solo lo interpreta.
    Se guarda unos 15 minutos por SKU y escenario para no gastar el presupuesto repitiendo lo mismo."""
    sku = str(body.get("sku") or "").strip()
    if not sku:
        raise HTTPException(400, "Falta el SKU.")
    try:
        factor = float(body.get("factor") or 1.0)
        meses = int(body.get("meses") or 12)
    except (TypeError, ValueError):
        raise HTTPException(400, "Factor o meses inválidos.")
    canal = str(body.get("canal_factor") or "")
    if not 0 <= factor <= 5 or not 3 <= meses <= 24:
        raise HTTPException(400, "Factor entre 0 y 5 y de 3 a 24 meses.")
    if canal and not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    x = await proyeccion.detalle(db, sku, canales=canales_de(u), factor=factor, canal_factor=canal or None, horizonte=meses)
    if x.get("sin_datos") or x.get("sin_pronostico"):
        return {"texto": "Este SKU no tiene existencia o pronóstico para proyectar.", "costo_mxn": 0}
    clave = f"ia_sug|{sku}|{factor}|{canal}|{meses}|{x['stock_hoy']}|{hoy().isoformat()}|{sorted(canales_de(u)) if canales_de(u) is not None else None}"
    try:
        return await cache.memo(clave, lambda: ia.sugerir_proyeccion(db, u, x))
    except RuntimeError as e:
        raise HTTPException(502, str(e))


@router.post("/comentar")
async def comentar(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """CLERbot comenta dentro de la pantalla (Stock proyectado, Compras). El sistema arma el resumen; la IA solo lo interpreta.
    Se guarda en cache (y no se vacia con cada escritura) para que abrir la pantalla muchas veces no gaste el presupuesto."""
    pantalla = str(body.get("pantalla") or "")
    if pantalla not in ("proyeccion", "compras"):
        raise HTTPException(400, "Pantalla no soportada.")
    try:
        factor = float(body.get("factor") or 1.0)
    except (TypeError, ValueError):
        raise HTTPException(400, "Factor inválido.")
    canal = str(body.get("canal_factor") or "")
    if not 0 <= factor <= 5:
        raise HTTPException(400, "El factor debe estar entre 0 y 5.")
    if canal and not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    canales = canales_de(u)

    async def armar():
        if pantalla == "proyeccion":
            r = await proyeccion.resumen(db, canales=canales, factor=factor, canal_factor=canal or None)
            datos = {"hoy": r["hoy"], "conteo": r["conteo"], "factor": factor, "canal_simulado": canal or None,
                     "mas_urgentes": [{"sku": f["sku"], "descripcion": f["descripcion"][:60], "estado": f["estado"], "stock_hoy": f["stock_hoy"], "en_camino": f["en_camino"],
                                       "venta_mensual": f["demanda_mensual"], "ordenar_esperado": f["esperado"]["ordenar"], "cero_esperado": f["esperado"]["cero"],
                                       "ordenar_si_sube": f["alto"]["ordenar"], "grupo": f.get("cuadrante")} for f in r["filas"][:12]]}
        else:
            if not ve_empresa(u):
                raise HTTPException(403, "Las compras son de toda la empresa: solo Planeación, Compras y Dirección sin límite de canal.")
            from forecast.services import forecast
            r = await forecast.requerimiento(db, factor=factor, canal_factor=canal or None)
            filas = [f for f in r["filas"] if f["politica"]["estado"] in ("quiebre", "urge_anticipar", "critico", "ordenar")]
            filas.sort(key=lambda f: (f.get("cuadrante") != "estrella", -f["politica"]["valor_compra"]))
            conteo = {}
            for f in r["filas"]:
                conteo[f["politica"]["estado"]] = conteo.get(f["politica"]["estado"], 0) + 1
            datos = {"conteo_por_estado": conteo, "factor": factor, "canal_simulado": canal or None,
                     "prioridad": [{"sku": f["sku"], "descripcion": f["descripcion"][:60], "estado": f["politica"]["estado"], "grupo": f.get("cuadrante"),
                                    "disponible": f["disponible"], "en_camino": f["en_camino"], "compra_sugerida": f["politica"]["compra_sugerida"],
                                    "valor_compra": f["politica"]["valor_compra"]} for f in filas[:12]]}
        return await ia.comentar_pantalla(db, u, pantalla, datos)
    clave = f"ia_com|{pantalla}|{factor}|{canal}|{hoy().isoformat()}|{sorted(canales) if canales is not None else None}"
    try:
        return await cache.memo(clave, armar)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
