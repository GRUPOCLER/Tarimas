"""CLER Ventas dentro de Tarimas (reporte de ventas por vendedor desde Odoo, metas, cumplimiento, clientes, monitoreo, YTD y ventas de otro ERP).
Rutas bajo /api/vt. Se apaga con VENTAS_ACTIVO=0."""
import os
from fastapi import APIRouter
from ventas.db import Base, engine
from ventas import models  # noqa: F401  (registra las tablas vt_)
from ventas.services import ventas as _ventas
from ventas.routers import analitica, reporte, odoo, auth as r_auth, catalogo, metas, reglas, reportes, importar

ACTIVO = os.getenv("VENTAS_ACTIVO", "1") != "0"
PREFIJO = "/api/vt"

router = APIRouter(prefix=PREFIJO)
for _r, _p, _t in ((importar, "/importar", "vt-importar"), (odoo, "/odoo", "vt-odoo"), (r_auth, "/auth", "vt-auth"), (catalogo, "/catalogo", "vt-catalogo"),
                   (metas, "/metas", "vt-metas"), (reglas, "/reglas", "vt-reglas"), (reportes, "/reportes", "vt-reportes"),
                   (analitica, "/analitica", "vt-analitica"), (reporte, "/analitica", "vt-reporte")):
    router.include_router(_r.router, prefix=_p, tags=[_t])


async def iniciar():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)


async def interco(request, call_next):
    """?interco=1 hace que los reportes cuenten tambien las ventas intercompania importadas."""
    if not request.url.path.startswith(PREFIJO):
        return await call_next(request)
    tok = _ventas.INTERCO.set(request.query_params.get("interco", "").lower() in ("1", "true", "si"))
    try:
        return await call_next(request)
    finally:
        _ventas.INTERCO.reset(tok)
