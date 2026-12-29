"""Quien es la persona en Ventas. Altas, contrasenas y roles se manejan en Administracion de Tarimas; aqui solo se asigna el nombre de Odoo."""
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import Usuario
from ventas.auth import usuario_actual, solo_admin, bitacora, Perfil

router = APIRouter()


def _ser(p) -> dict:
    return {"usuario": p.usuario, "nombre": p.nombre or p.usuario, "email": p.email or "", "rol": p.rol,
            "vendedor_odoo": p.vendedor_odoo or "", "activo": bool(p.activo)}


@router.get("/yo")
async def yo(u: Perfil = Depends(usuario_actual)):
    return _ser(u)


@router.get("/usuarios")
async def usuarios(db: AsyncSession = Depends(get_db), a: Perfil = Depends(solo_admin)):
    """Personas de Tarimas con acceso al modulo Ventas (y administradores), con su nombre de Odoo."""
    from models.models import Usuario as TU, UsuarioModulo
    mods = {m.usuario: m.rol for m in (await db.execute(select(UsuarioModulo).where(UsuarioModulo.modulo == "ventas"))).scalars()}
    fichas = {f.usuario: f.vendedor_odoo for f in (await db.execute(select(Usuario))).scalars()}
    from ventas.auth import ROL_DE_MODULO
    out = []
    for t in (await db.execute(select(TU).where(TU.activo == True).order_by(TU.usuario))).scalars():  # noqa: E712
        rol = "admin" if t.rol == "admin" else ROL_DE_MODULO.get(mods.get(t.usuario, ""))
        if rol:
            out.append({"usuario": t.usuario, "nombre": t.nombre_display or t.usuario, "email": t.email or "", "rol": rol,
                        "vendedor_odoo": fichas.get(t.usuario) or "", "activo": True})
    return out


@router.post("/usuarios")
async def guardar_usuario(body: dict, db: AsyncSession = Depends(get_db), a: Perfil = Depends(solo_admin)):
    """Asigna el nombre con el que la persona aparece como vendedor en Odoo."""
    nombre_u = str(body.get("usuario", "")).strip().lower()
    if not nombre_u:
        raise HTTPException(400, "Falta el usuario.")
    lista = {x["usuario"]: x for x in await usuarios(db, a)}
    if nombre_u not in lista:
        raise HTTPException(404, "Esa persona no tiene el módulo Ventas. Dale acceso en Administración > Personas y accesos.")
    vend = (body.get("vendedor_odoo") or "").strip() or None
    if lista[nombre_u]["rol"] == "vendedor" and not vend:
        raise HTTPException(400, "Un vendedor necesita el nombre con el que aparece en Odoo.")
    f = (await db.execute(select(Usuario).where(Usuario.usuario == nombre_u))).scalar_one_or_none()
    if f:
        f.vendedor_odoo = vend
    else:
        db.add(Usuario(usuario=nombre_u, vendedor_odoo=vend))
    await db.commit()
    await bitacora(db, a.usuario, "VENDEDOR_ODOO", f"{nombre_u} -> {vend or '(vacio)'}")
    return {**lista[nombre_u], "vendedor_odoo": vend or ""}
