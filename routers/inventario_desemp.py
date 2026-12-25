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
    ls = await lineas_de(db, id_)
    d = D.calcular_desempeno(await ubs_de(db, id_), ls, await rondas_de(db, id_), ps)
    d["por_division"] = await _por_division(db, ls)
    return d


async def _por_division(db, ls):
    """Donde se concentran las diferencias: renglones contados y con diferencia por division del producto."""
    from routers.inventario_fin import clasif_de
    from services.inv_core import EPS, num, r1
    ls = [l for l in ls if not l.inesperado and l.contado is not None]
    cl = await clasif_de(db, {l.producto for l in ls})
    g = {}
    for l in ls:
        n = (cl.get(l.producto) or ("", ""))[0] or "Sin clasificar"
        a = g.setdefault(n, {"nombre": n, "lineas": 0, "con_diferencia": 0})
        a["lineas"] += 1
        if abs(num(l.contado) - num(l.esperado)) > EPS: a["con_diferencia"] += 1
    out = [{**a, "pct": r1(100 * a["con_diferencia"] / a["lineas"])} for a in g.values()]
    return sorted(out, key=lambda a: (a["nombre"] == "Sin clasificar", -a["pct"]))


@router.get("/conteos/{id_}/desempeno")
async def api_desempeno(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); await conteo_o_404(db, id_)
    return await desempeno_de(db, id_)
