"""Utilidades compartidas por los routers. Lo que se repite en 2+ modulos vive aqui."""
from typing import Optional
from fastapi import Depends, HTTPException


def iso(dt) -> Optional[str]:
    """Fecha UTC naive de la BD -> ISO con Z (el frontend la convierte a hora de Mexico)."""
    return (dt.isoformat() + "Z") if dt else None


def exigir_roles(user: dict, *roles, msg: str = "Tu usuario no tiene permiso para esta acción."):
    if user.get("rol") not in roles:
        raise HTTPException(403, msg)


def require_roles(get_user, *roles, msg: str = "No tienes permisos para esta accion."):
    """Dependencia de FastAPI: require_roles(get_current_user, 'admin', 'gerente')."""
    async def dep(user: dict = Depends(get_user)):
        exigir_roles(user, *roles, msg=msg)
        return user
    return dep
