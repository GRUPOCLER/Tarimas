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
    if not hasattr(u, "password_hash"):
        raise HTTPException(400, "Tu contraseña es la de Tarimas: cámbiala en Mi cuenta.")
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
    """Quienes entran a Forecast: los usuarios de Tarimas con acceso al modulo. Alta, baja y rol se manejan en Administracion de Tarimas; aqui solo los canales."""
    from models.models import Usuario as TUsuario, UsuarioModulo
    filas = (await db.execute(select(TUsuario, UsuarioModulo.rol).outerjoin(
        UsuarioModulo, (UsuarioModulo.usuario == TUsuario.usuario) & (UsuarioModulo.modulo == "forecast"))
        .where((TUsuario.rol == "admin") | (UsuarioModulo.rol.is_not(None))).order_by(TUsuario.usuario))).all()
    fichas = {f.usuario: f for f in (await db.execute(select(Usuario))).scalars()}
    out = []
    for tu, rol_m in filas:
        f = fichas.get(tu.usuario)
        out.append({"usuario": tu.usuario, "nombre": tu.nombre_display or tu.usuario, "email": tu.email or "",
                    "rol": "admin" if tu.rol == "admin" else ("consulta" if rol_m == "visualizador" else rol_m),
                    "canales": [c for c in ((f.canales if f else "") or "").split(",") if c], "activo": bool(tu.activo)})
    return {"roles": list(ROLES), "usuarios": out, "gestion": "tarimas"}


@router.post("/usuarios")
async def guardar_usuario(body: dict, db: AsyncSession = Depends(get_db), a: Usuario = Depends(solo_admin)):
    """Asigna los canales de un usuario de Tarimas que ya tiene acceso a Forecast."""
    from models.models import Usuario as TUsuario, UsuarioModulo
    nombre_u = str(body.get("usuario", "")).strip().lower()
    tu = (await db.execute(select(TUsuario).where(TUsuario.usuario == nombre_u))).scalar_one_or_none()
    if not tu:
        raise HTTPException(404, "Ese usuario no existe en Tarimas. Créalo en Administración y dale acceso al módulo Forecast.")
    rol_m = (await db.execute(select(UsuarioModulo.rol).where(UsuarioModulo.usuario == nombre_u, UsuarioModulo.modulo == "forecast"))).scalar_one_or_none()
    if tu.rol != "admin" and not rol_m:
        raise HTTPException(400, "Ese usuario no tiene acceso al módulo Forecast. Dáselo en Administración de Tarimas.")
    canales = ",".join(c.strip() for c in body.get("canales") or [] if c.strip())
    if rol_m == "gerente" and not canales:
        raise HTTPException(400, "Un gerente debe tener al menos un canal asignado (sin canales no vería ninguno).")
    f = (await db.execute(select(Usuario).where(Usuario.usuario == nombre_u))).scalar_one_or_none()
    if not f:
        f = Usuario(usuario=nombre_u, password_hash="!", rol=("admin" if tu.rol == "admin" else (rol_m or "consulta")), activo=True)
        db.add(f)
    f.nombre, f.email, f.canales = tu.nombre_display or nombre_u, tu.email or "", canales
    await db.commit()
    await bitacora(db, a.usuario, "usuario", f"{nombre_u} canales={canales}")
    return {"usuario": nombre_u, "canales": [c for c in canales.split(",") if c]}
