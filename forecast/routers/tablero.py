from datetime import timedelta
from fastapi import APIRouter, Depends
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import Atipica, Ajuste, Evento, CierreSemana, Usuario
from forecast.auth import lectura, canales_de, ve_empresa
from forecast.routers.cargas import frescura
from forecast.services import forecast, cache, inicio
from forecast.services.util import semana_iso, hoy

router = APIRouter()


@router.get("")
async def tablero(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    permitidos = canales_de(u)
    empresa = ve_empresa(u)
    return await cache.memo(("tablero", tuple(sorted(permitidos)) if permitidos else None, empresa), lambda: _tablero(db, permitidos, empresa))


@router.get("/mi-resumen")
async def mi_resumen(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Resumen de inicio segun el perfil del usuario (compras, canal, direccion, planeacion)."""
    c = canales_de(u)
    return await cache.memo(("mi_resumen", u.usuario, u.rol, tuple(sorted(c)) if c else None), lambda: inicio.mi_resumen(db, u))


async def _tablero(db, permitidos, empresa=True):

    async def contar(modelo, *cond):
        q = select(func.count()).select_from(modelo).where(*cond)
        if permitidos is not None:
            q = q.where(modelo.canal.in_(list(permitidos)))
        return (await db.execute(q)).scalar()

    # semaforos, estrellas y urgentes son de toda la empresa (stock y demanda total por SKU): quien no ve la empresa no los recibe
    req = await forecast.requerimiento(db, solo_alertas=True) if empresa else {"filas": []}
    sem = {"sin_stock": 0, "en_seguridad": 0, "reordenar": 0}
    for f in req["filas"]:
        if f["semaforo"] in sem:
            sem[f["semaforo"]] += 1
    semana_pasada = semana_iso(hoy() - timedelta(weeks=1))
    cerrada = bool((await db.execute(select(CierreSemana).where(CierreSemana.semana == semana_pasada))).scalar_one_or_none())
    c = await forecast.corrida_vigente(db)
    estrellas = [f for f in req["filas"] if f.get("cuadrante") == "estrella" and f["semaforo"] in ("sin_stock", "en_seguridad", "reordenar")]
    return {
        "semaforo": sem,
        "estrellas_en_riesgo_total": len(estrellas),
        "estrellas_en_riesgo": [{"sku": f["sku"], "descripcion": f["descripcion"], "semaforo": f["semaforo"], "disponible": f["disponible"], "total": f["total"]} for f in estrellas[:10]],
        "urgentes": [f for f in req["filas"] if f["linea_urgente"] > 0][:10],
        "atipicas_pendientes": await contar(Atipica, Atipica.estado == "pendiente"),
        "atipicas_no_notificadas": await contar(Atipica, Atipica.estado == "pendiente", Atipica.notificada == False),  # noqa: E712
        "ajustes_pendientes": await contar(Ajuste, Ajuste.estado == "borrador"),
        "eventos_abiertos": await contar(Evento, Evento.estado == "abierto"),
        "cargas": await frescura(db),
        "ventas_perdidas_semana": {"semana": semana_pasada, "cerrada": cerrada},
        "restringido": not empresa,
        "forecast": {"id": c.id, "fecha": c.fecha.isoformat() if c.fecha else None, "ultimo_mes_cerrado": c.ultimo_mes_cerrado} if c else None,
    }
