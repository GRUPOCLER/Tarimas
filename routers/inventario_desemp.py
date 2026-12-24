"""Inventario: desempeno del equipo que cuenta (por persona y del area). Solo lectura."""
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import InvConteoPausa
from routers.inventario import inv_user, exige_gestor, conteo_o_404, ubs_de, lineas_de
from routers.inventario_rec import rondas_de
from services import inv_desempeno as D
from services.inv_core import ahora

router = APIRouter()


async def desempeno_de(db, id_):
    ps = [(x.inicio, x.fin or ahora()) for x in (await db.execute(select(InvConteoPausa).where(InvConteoPausa.id_conteo == id_))).scalars() if x.inicio]
    return D.calcular_desempeno(await ubs_de(db, id_), await lineas_de(db, id_), await rondas_de(db, id_), ps)


@router.get("/conteos/{id_}/desempeno")
async def api_desempeno(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); await conteo_o_404(db, id_)
    return await desempeno_de(db, id_)
