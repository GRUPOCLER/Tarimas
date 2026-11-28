"""Agregador de los routers de entregas. La logica vive en entregas_crud / entregas_tarimas / entregas_impresion;
los helpers y esquemas compartidos en services/entregas_comun.py. El orden de include importa (rutas fijas antes que /{id_entrega})."""
from fastapi import APIRouter

from services.entregas_comun import get_current_user  # noqa: F401  (otros routers lo importan desde aqui)
from routers import entregas_crud, entregas_tarimas, entregas_impresion

router = APIRouter()
router.include_router(entregas_crud.router)
router.include_router(entregas_tarimas.router)
router.include_router(entregas_impresion.router)
