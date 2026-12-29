"""Cargas: sincronizacion con Odoo y archivos semanales de SAP y R1."""
import json, os
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Header
from fastapi.responses import Response
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db, AsyncSessionLocal
from forecast.models import Carga, Usuario
from forecast.auth import captura, planeacion, lectura, bitacora, requiere

solicita = requiere("planeacion", "compras", "director", "gerente")
from forecast.conectores import archivo as conector_archivo
from forecast.conectores.base import ERPS, ERPS_ARCHIVO
from forecast.services import sincronizar, forecast
from forecast.services.util import excel, fecha, hoy

router = APIRouter()
CARGA_DIAS_MAX = int(os.getenv("CARGA_DIAS_MAX", "8"))
TAREAS_TOKEN = os.getenv("TAREAS_TOKEN", "")


@router.get("/plantilla")
async def plantilla(u: Usuario = Depends(lectura)):
    return Response(excel(conector_archivo.ejemplo()), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="plantilla_carga_semanal.xlsx"'})


@router.post("/archivo")
async def subir(erp: str = Form(...), corte: str = Form(...), canal_defecto: str = Form(""), archivo: UploadFile = File(...),
                db: AsyncSession = Depends(get_db), u: Usuario = Depends(captura)):
    erp = erp.upper()
    if erp not in ERPS_ARCHIVO:
        raise HTTPException(400, "El origen debe ser SAP o R1.")
    fc = fecha(corte)
    if not fc or fc > hoy():
        raise HTTPException(400, "Fecha de corte inválida (no puede ser futura).")
    try:
        datos = conector_archivo.leer(erp, archivo.filename or "", await archivo.read(), canal_defecto.strip())
    except ValueError as e:
        raise HTTPException(400, str(e))
    if datos["errores"]:
        raise HTTPException(400, {"mensaje": "El archivo tiene errores. No se guardó nada.", "errores": datos["errores"]})
    hojas = set(datos.pop("hojas"))
    datos.pop("errores")
    datos = {k: v for k, v in datos.items() if k.upper() in hojas or (k == "seguridad" and "SEGURIDAD" in hojas)}
    try:
        r = await sincronizar.guardar(db, erp, datos, fc, u.usuario, archivo=archivo.filename or "")
    except sincronizar.ErrorCarga as e:
        await db.rollback()
        raise HTTPException(400, {"mensaje": str(e), "errores": e.errores})
    await bitacora(db, u.usuario, "carga_archivo", json.dumps(r, ensure_ascii=False)[:1500])
    return r


@router.post("/odoo")
async def sincronizar_odoo(meses: int = 48, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    try:
        r = await sincronizar.sincronizar_odoo(db, u.usuario, meses=max(1, min(60, meses)))
    except Exception as e:
        await db.rollback()
        raise HTTPException(502, f"No se pudo sincronizar con Odoo: {e}")
    r["atipicas"] = await forecast.detectar_atipicas(db)
    await bitacora(db, u.usuario, "sync_odoo", json.dumps(r, ensure_ascii=False)[:1500])
    return r


@router.post("/tarea-nocturna")
async def tarea_nocturna(x_tareas_token: str = Header("")):
    """Compatibilidad con un cron externo. Ya no es necesario: el servidor corre la actualizacion diaria solo.
    Requiere la cabecera X-Tareas-Token igual a la variable TAREAS_TOKEN."""
    if not TAREAS_TOKEN or x_tareas_token != TAREAS_TOKEN:
        raise HTTPException(403, "Token de tarea inválido.")
    from forecast.services import actualizacion
    return await actualizacion.ejecutar("cron", "tarea-nocturna")


@router.get("/actualizacion")
async def ver_actualizacion(u: Usuario = Depends(lectura)):
    """Estado de la actualizacion de datos: en curso, ultima, proxima automatica e historial."""
    from forecast.services import actualizacion
    return await actualizacion.estado()


@router.post("/actualizar")
async def solicitar_actualizacion(body: dict | None = None, u: Usuario = Depends(solicita)):
    """Boton 'Solicitar actualizacion'. Responde de inmediato; la actualizacion sigue en segundo plano."""
    from forecast.services import actualizacion
    con_forecast = bool((body or {}).get("forecast")) and u.rol in ("admin", "planeacion")
    r = await actualizacion.solicitar(u.usuario, con_forecast)
    async with AsyncSessionLocal() as db:
        await bitacora(db, u.usuario, "actualizacion", "solicitada" + (" con forecast" if con_forecast else "") + (" (ya habia una en curso)" if r["ya_en_curso"] else ""))
    return r


@router.get("/historial")
async def historial(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    return [{"id": c.id, "erp": c.erp_origen, "tipo": c.tipo, "archivo": c.archivo, "corte": c.corte.isoformat() if c.corte else None,
             "usuario": c.usuario, "fecha": c.fecha.isoformat() if c.fecha else None, "resumen": json.loads(c.resumen or "{}")}
            for c in (await db.execute(select(Carga).order_by(Carga.id.desc()).limit(60))).scalars()]


async def frescura(db) -> list:
    out = []
    for erp in ERPS:
        ult = (await db.execute(select(func.max(Carga.corte)).where(Carga.erp_origen == erp))).scalar()
        dias = (hoy() - ult).days if ult else None
        out.append({"erp": erp, "ultimo_corte": ult.isoformat() if ult else None, "dias": dias,
                    "vencida": dias is None or dias > (2 if erp == "ODOO" else CARGA_DIAS_MAX)})
    return out


@router.get("/frescura")
async def ver_frescura(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    return await frescura(db)
