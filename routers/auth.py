import re
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel
from database import get_db
from services import auth as auth_svc
from models.models import Usuario
from services.permisos import usuario_actual, catalogo

router = APIRouter()

class LoginRequest(BaseModel):
    usuario:  str
    password: str

@router.post("/login")
async def login(req: LoginRequest, db: AsyncSession = Depends(get_db)):
    resultado = await auth_svc.login(db, req.usuario, req.password)
    if not resultado:
        raise HTTPException(status_code=401, detail="Usuario o contrasena incorrectos")
    return resultado

@router.get("/verificar")
async def verificar(user: dict = Depends(usuario_actual)):
    return {"ok": True, "usuario": user["sub"], "es_admin": user["rol"] == "admin"}

@router.get("/yo")
async def yo(user: dict = Depends(usuario_actual)):
    """Datos frescos del usuario: a que modulos entra y con que rol."""
    return {"usuario": user["sub"], "nombre": user.get("nombre"),
            "es_admin": user["rol"] == "admin", "modulos": user["modulos"], "solo_lectura": user.get("solo_lectura", [])}

@router.get("/modulos")
async def modulos(user: dict = Depends(usuario_actual)):
    return catalogo()


# ── Mi cuenta: cada persona ve y cambia sus propios datos de acceso ──
class CuentaIn(BaseModel):
    nombre: str = ""
    email:  str = ""

class PasswordIn(BaseModel):
    actual: str
    nueva:  str

PASSWORD_MIN = 8


async def _mi_usuario(db: AsyncSession, user: dict) -> Usuario:
    u = (await db.execute(select(Usuario).where(Usuario.usuario == user["sub"]))).scalar_one_or_none()
    if not u:
        raise HTTPException(404, "Tu usuario ya no existe")
    return u


@router.get("/cuenta")
async def cuenta(db: AsyncSession = Depends(get_db), user: dict = Depends(usuario_actual)):
    u = await _mi_usuario(db, user)
    return {"usuario": u.usuario, "nombre": u.nombre_display or "", "email": u.email or "", "es_admin": user["rol"] == "admin",
            "modulos": user["modulos"], "solo_lectura": user.get("solo_lectura", []),
            "ultimo_acceso": u.ultimo_acceso.isoformat() if u.ultimo_acceso else None,
            "creado_en": u.creado_en.isoformat() if u.creado_en else None, "password_min": PASSWORD_MIN}


@router.put("/cuenta")
async def cuenta_guardar(body: CuentaIn, db: AsyncSession = Depends(get_db), user: dict = Depends(usuario_actual)):
    """Nombre para mostrar y correo. El usuario (login) y los roles solo los cambia la administracion."""
    nombre, email = body.nombre.strip(), body.email.strip().lower()
    if not nombre:
        raise HTTPException(422, "Escribe tu nombre")
    if len(nombre) > 100 or len(email) > 120:
        raise HTTPException(422, "El nombre o el correo son demasiado largos")
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(422, "El correo no parece válido")
    u = await _mi_usuario(db, user)
    u.nombre_display, u.email = nombre, (email or None)
    await db.commit()
    return {"ok": True, "nombre": u.nombre_display, "email": u.email or ""}


@router.post("/cambiar-password")
async def cambiar_password(body: PasswordIn, db: AsyncSession = Depends(get_db), user: dict = Depends(usuario_actual)):
    u = await _mi_usuario(db, user)
    if not auth_svc.verificar_password(body.actual.strip(), u.password_hash):
        raise HTTPException(403, "La contraseña actual no es correcta")
    nueva = body.nueva.strip()
    if len(nueva) < PASSWORD_MIN:
        raise HTTPException(422, f"La contraseña nueva debe tener al menos {PASSWORD_MIN} caracteres")
    if not (re.search(r"[A-Za-z]", nueva) and re.search(r"\d", nueva)):
        raise HTTPException(422, "Usa letras y al menos un número")
    if nueva == body.actual.strip():
        raise HTTPException(422, "La contraseña nueva debe ser distinta de la actual")
    u.password_hash = auth_svc.hashear_password(nueva)
    await db.commit()
    return {"ok": True}
