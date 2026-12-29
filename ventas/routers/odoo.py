from fastapi import APIRouter
from ventas.services import odoo

router = APIRouter()


@router.get("/estado")
async def estado():
    """Revisa la conexion a Odoo (variables presentes, version, login). No devuelve valores ni datos."""
    return await odoo.estado()
