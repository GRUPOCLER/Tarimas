from datetime import datetime
import time
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import Usuario
from forecast.auth import hashear, verificar, crear_token, usuario_actual, solo_admin, bitacora, ROLES

router = APIRouter()
_FALLOS: dict = {}
MAX_FALLOS, VENTANA_S = 8, 600


def ser(u: Usuario) -> dict:
    return {"usuario": u.usuario, "nombre": u.nombre or u.usuario, "email": u.email or "", "rol": u.rol,
            "canales": [c for c in (u.canales or "").split(",") if c], "activo": bool(u.activo)}


def _bloqueado(ent: str) -> bool:
    t = [x for x in _FALLOS.get(ent, []) if time.time() - x < VENTANA_S]
    _FALLOS[ent] = t
    return len(t) >= MAX_FALLOS


@router.post("/login")
async def login(body: dict, db: AsyncSession = Depends(get_db)):
    ent = str(body.get("usuario", "")).strip().lower()
    if _bloqueado(ent):
        raise HTTPException(429, "Demasiados intentos. Espera 10 minutos e inténtalo de nuevo.")
    u = (await db.execute(select(Usuario).where((Usuario.usuario == ent) | (func.lower(Usuario.email) == ent)))).scalar_one_or_none()
    if not u or not u.activo or not verificar(str(body.get("password", "")), u.password_hash):
        _FALLOS.setdefault(ent, []).append(time.time())
        raise HTTPException(401, "Usuario o contraseña incorrectos.")
    _FALLOS.pop(ent, None)
    u.ultimo_acceso = datetime.utcnow()
    await db.commit()
    return {"token": crear_token(u.usuario), **ser(u)}


@router.get("/yo")
async def yo(u: Usuario = Depends(usuario_actual)):
    return ser(u)


@router.post("/clave")
async def cambiar_clave(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    if not verificar(str(body.get("actual", "")), u.password_hash):
        raise HTTPException(400, "La contraseña actual no coincide.")
    nueva = str(body.get("nueva", ""))
    if len(nueva) < 8:
        raise HTTPException(400, "La contraseña nueva debe tener al menos 8 caracteres.")
    u.password_hash = hashear(nueva)
    await db.commit()
    return {"ok": True}


@router.get("/usuarios")
async def usuarios(db: AsyncSession = Depends(get_db), a: Usuario = Depends(solo_admin)):
    return {"roles": list(ROLES), "usuarios": [ser(u) for u in (await db.execute(select(Usuario).order_by(Usuario.usuario))).scalars()]}


@router.post("/usuarios")
async def guardar_usuario(body: dict, db: AsyncSession = Depends(get_db), a: Usuario = Depends(solo_admin)):
    nombre_u = str(body.get("usuario", "")).strip().lower()
    rol = body.get("rol", "consulta")
    if not nombre_u or rol not in ROLES:
        raise HTTPException(400, "Usuario y rol válido son obligatorios.")
    canales = ",".join(c.strip() for c in body.get("canales") or [] if c.strip())
    if rol == "gerente" and not canales:
        raise HTTPException(400, "Un gerente debe tener al menos un canal asignado (sin canales no vería ninguno).")
    u = (await db.execute(select(Usuario).where(Usuario.usuario == nombre_u))).scalar_one_or_none()
    clave = str(body.get("password") or "")
    if not u:
        if len(clave) < 8:
            raise HTTPException(400, "Para un usuario nuevo la contraseña debe tener al menos 8 caracteres.")
        u = Usuario(usuario=nombre_u, password_hash=hashear(clave))
        db.add(u)
    elif clave:
        if len(clave) < 8:
            raise HTTPException(400, "La contraseña debe tener al menos 8 caracteres.")
        u.password_hash = hashear(clave)
    u.nombre, u.email, u.rol, u.canales = body.get("nombre") or nombre_u, body.get("email") or "", rol, canales
    u.activo = bool(body.get("activo", True))
    await db.commit()
    await bitacora(db, a.usuario, "usuario", f"{nombre_u} rol={rol} canales={canales} activo={u.activo}")
    return ser(u)
