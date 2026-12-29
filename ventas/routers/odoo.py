from fastapi import APIRouter, Depends
from ventas.auth import solo_admin
from ventas.services import odoo

router = APIRouter()


@router.get("/estado")
async def estado(_=Depends(solo_admin)):
    """Revisa la conexion a Odoo (variables presentes, version, login). No devuelve valores ni datos."""
    return await odoo.estado()
