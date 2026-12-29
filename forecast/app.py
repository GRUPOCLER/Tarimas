"""CLER Forecast dentro de Tarimas. Se enciende con FORECAST_ACTIVO=1; apagado no monta rutas, no crea tablas ni arranca tareas.
Todas sus rutas viven bajo /api/fc/..."""
import asyncio
import os
from fastapi import APIRouter
from sqlalchemy import select
from forecast.db import Base, engine, AsyncSessionLocal
from forecast.models import Usuario, Canal
from forecast.auth import hashear
from forecast.services import cache
from forecast.routers import auth as r_auth, admin, cargas, forecast, ajustes, eventos, perdidas, tablero, ia, reportes

ACTIVO = os.getenv("FORECAST_ACTIVO", "0") == "1"
PREFIJO = "/api/fc"
CANALES_INICIALES = ["Mayoreo", "Telemarketing", "E-commerce", "EFCO", "Surtidora del Pastelero", "Energía y Potencia",
                     "Centroamérica", "Raiker tiendas", "Raiker e-commerce"]
# escrituras que no cambian datos de negocio: no hace falta tirar la cache ni recalcular el tablero
SIN_INVALIDAR = (PREFIJO + "/auth/", PREFIJO + "/ia/chat", PREFIJO + "/ia/sugerir-proyeccion", PREFIJO + "/ia/comentar", PREFIJO + "/cargas/actualizar")

router = APIRouter(prefix=PREFIJO)
for _r, _p, _t in ((r_auth, "/auth", "fc-auth"), (admin, "/admin", "fc-admin"), (cargas, "/cargas", "fc-cargas"), (forecast, "/forecast", "fc-forecast"),
                   (ajustes, "/ajustes", "fc-ajustes"), (eventos, "/eventos", "fc-eventos"), (perdidas, "/perdidas", "fc-perdidas"),
                   (tablero, "/tablero", "fc-tablero"), (ia, "/ia", "fc-ia"), (reportes, "/reportes", "fc-reportes")):
    router.include_router(_r.router, prefix=_p, tags=[_t])

_prog = None


async def _inicial():
    """Administradores desde FORECAST_ADMIN_USUARIOS (o ADMIN_USUARIOS) y catalogo de canales de la minuta si esta vacio."""
    lista = [x.strip().lower() for x in os.getenv("ADMIN_USUARIOS", "").split(",") if x.strip()]
    clave = os.getenv("ADMIN_PASSWORD_INICIAL", "")
    async with AsyncSessionLocal() as db:
        for nombre in lista:
            u = (await db.execute(select(Usuario).where(Usuario.usuario == nombre))).scalar_one_or_none()
            if u:
                u.rol, u.activo = "admin", True
            elif len(clave) >= 8:
                db.add(Usuario(usuario=nombre, nombre=nombre, rol="admin", password_hash=hashear(clave), activo=True))
        if not (await db.execute(select(Canal).limit(1))).scalar_one_or_none():
            for i, n in enumerate(CANALES_INICIALES):
                db.add(Canal(nombre=n, orden=i))
        await db.commit()


async def _calentar():
    from forecast.routers.tablero import _tablero
    from forecast.services import reportes, forecast as fsvc
    async with AsyncSessionLocal() as db:
        await cache.memo(("tablero", None), lambda: _tablero(db, None))
        await cache.memo(("forecast_general", None), lambda: fsvc.vista_general(db, None))
        await cache.memo(("resumen", None), lambda: reportes.resumen(db, None))


async def iniciar():
    """Crea sus tablas, aplica migraciones ligeras y arranca la actualizacion programada."""
    global _prog
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    from forecast.services import migraciones, actualizacion
    await migraciones.aplicar(engine)
    await _inicial()
    cache.precalentar(_calentar)
    actualizacion.configurar(_calentar)
    _prog = asyncio.create_task(actualizacion.programador())


async def detener():
    if _prog:
        _prog.cancel()


async def vaciar_cache(request, call_next):
    """Cualquier escritura exitosa de Forecast invalida sus calculos guardados (solo rutas /api/fc)."""
    r = await call_next(request)
    p = request.url.path
    if p.startswith(PREFIJO) and request.method not in ("GET", "HEAD", "OPTIONS") and r.status_code < 400 and not p.startswith(SIN_INVALIDAR):
        cache.limpiar()
        cache.precalentar(_calentar)
    return r
