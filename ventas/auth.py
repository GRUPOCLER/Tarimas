"""Sesion unica: Ventas usa el token y los usuarios de Tarimas. Aqui solo se traduce el rol del modulo 'ventas' a los roles del reporte
(admin | jefe | vendedor) y se agrega la ficha con el nombre del vendedor en Odoo."""
from typing import Optional
from fastapi import Depends, HTTPException, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import Usuario, Bitacora

ROLES = ("admin", "jefe", "vendedor")
# rol del modulo "ventas" en Tarimas -> rol del reporte ('visualizador' lee como jefe; escribir lo bloquea el middleware de solo lectura)
ROL_DE_MODULO = {"jefe_ventas": "jefe", "vendedor_ventas": "vendedor", "visualizador": "jefe", "admin": "admin"}


async def bitacora(db: AsyncSession, usuario: str, accion: str, detalle: str = ""):
    db.add(Bitacora(usuario=usuario, accion=accion, detalle=detalle[:2000]))
    await db.commit()


class Perfil:
    def __init__(self, usuario, nombre, email, rol, vendedor_odoo, activo=True):
        self.usuario, self.nombre, self.email, self.rol, self.vendedor_odoo, self.activo = usuario, nombre, email, rol, vendedor_odoo or None, activo


async def usuario_actual(authorization: Optional[str] = Header(None), db: AsyncSession = Depends(get_db)) -> Perfil:
    from services.auth import verificar_token
    from services.permisos import cargar_usuario, modulos_de
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Falta iniciar sesión.")
    payload = verificar_token(authorization[7:])
    if not payload or not payload.get("sub"):
        raise HTTPException(401, "Sesión inválida o vencida.")
    tu = await cargar_usuario(db, payload["sub"])
    if not tu or not tu.activo:
        raise HTTPException(401, "Usuario inactivo.")
    from services.auth import sesion_vigente
    if not sesion_vigente(payload, tu):
        raise HTTPException(401, "Sesión cerrada: vuelve a iniciar sesión.")
    rol_mod = "admin" if tu.rol == "admin" else (await modulos_de(db, tu)).get("ventas")
    rol = ROL_DE_MODULO.get(rol_mod or "")
    if not rol:
        raise HTTPException(403, "No tienes acceso al módulo Ventas.")
    ficha = (await db.execute(select(Usuario).where(Usuario.usuario == tu.usuario))).scalar_one_or_none()
    return Perfil(tu.usuario, tu.nombre_display or tu.usuario, tu.email or "", rol, ficha.vendedor_odoo if ficha else None)


def requiere(*roles):
    async def dep(u: Perfil = Depends(usuario_actual)) -> Perfil:
        if u.rol not in roles:
            raise HTTPException(403, "No tienes permiso para esta acción.")
        return u
    return dep


solo_admin = requiere("admin")
jefe_o_admin = requiere("admin", "jefe")
