import os
import re
from datetime import datetime
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from pydantic import BaseModel
from database import get_db
from services import auth as auth_svc
from models.models import Usuario, LogAcceso
from services.permisos import usuario_actual, catalogo

router = APIRouter()

class LoginRequest(BaseModel):
    usuario:  str
    password: str

@router.post("/login")
async def login(req: LoginRequest, db: AsyncSession = Depends(get_db)):
    try:
        resultado = await auth_svc.login(db, req.usuario, req.password)
    except auth_svc.Bloqueado as b:
        raise HTTPException(status_code=429, detail=f"Demasiados intentos fallidos. Espera {b.minutos} minutos o pide a un administrador que lo revise.")
    if not resultado:
        raise HTTPException(status_code=401, detail="Usuario o contrasena incorrectos")
    return resultado


# ── Segundo factor (app autenticadora: Microsoft Authenticator, Google Authenticator, etc.) ──
class MfaCodigo(BaseModel):
    reto: str
    codigo: str


class MfaActivar(BaseModel):
    codigo: str
    reto: str | None = None     # solo cuando el acceso lo exige y la persona aun no tiene sesion


async def _quien(authorization: str | None, reto: str | None, db: AsyncSession):
    """Quien enrola: la persona con sesion, o quien trae el pase de enrolamiento que dio el login cuando el segundo factor es obligatorio."""
    from services.permisos import cargar_usuario
    sub = None
    if authorization and authorization.startswith("Bearer "):
        p = auth_svc.verificar_token(authorization.split(" ", 1)[1])
        sub = p and p.get("sub")
        u = await cargar_usuario(db, sub) if sub else None
        if u and u.activo and auth_svc.sesion_vigente(p, u):
            return u, False
    if reto:
        sub = auth_svc.verificar_reto(reto, "mfa_enrolar")
        u = await cargar_usuario(db, sub) if sub else None
        if u and u.activo:
            return u, True
    raise HTTPException(status_code=401, detail="Sesion no valida")


@router.post("/login-mfa")
async def login_mfa(b: MfaCodigo, db: AsyncSession = Depends(get_db)):
    from services import mfa
    from services.permisos import cargar_usuario
    sub = auth_svc.verificar_reto(b.reto, "mfa")
    if not sub:
        raise HTTPException(status_code=401, detail="El paso de verificacion caduco: vuelve a iniciar sesion")
    try:
        await auth_svc._verificar_bloqueo(db, sub)
    except auth_svc.Bloqueado as e:
        raise HTTPException(status_code=429, detail=f"Demasiados intentos fallidos. Espera {e.minutos} minutos.")
    u, f = await cargar_usuario(db, sub), await mfa.fila_de(db, sub)
    if not u or not u.activo or not f or not f.activo:
        raise HTTPException(status_code=401, detail="Verificacion no valida")
    paso = mfa.verificar(mfa.secreto_de(f), b.codigo, f.ultimo_paso)
    if paso is not None:
        f.ultimo_paso = paso
        detalle = "Codigo de la app"
    elif mfa.usar_recuperacion(f, b.codigo):
        detalle = "Codigo de recuperacion"
    else:
        await auth_svc._fallo(db, sub, "MFA", "Codigo incorrecto")
        raise HTTPException(status_code=401, detail="El codigo no es correcto o ya se uso")
    await db.commit()
    await auth_svc._log(db, sub, "MFA", detalle, True)
    return await auth_svc.sesion_de(db, u, sub)


@router.get("/mfa")
async def mfa_estado(user: dict = Depends(usuario_actual), db: AsyncSession = Depends(get_db)):
    from services import mfa
    f = await mfa.fila_de(db, user["sub"])
    import json as _j
    return {"activo": bool(f and f.activo), "codigos_restantes": len(_j.loads(f.recuperacion or "[]")) if f and f.activo else 0,
            "obligatorio": (os.getenv("MFA_OBLIGATORIO", "").strip().lower() in ("todos",) or (os.getenv("MFA_OBLIGATORIO", "").strip().lower() == "admin" and user["rol"] == "admin"))}


class MfaIniciar(BaseModel):
    reto: str | None = None


@router.post("/mfa/iniciar")
async def mfa_iniciar(b: MfaIniciar, authorization: str = Header(None), db: AsyncSession = Depends(get_db)):
    """Genera la semilla y el enlace para el codigo QR. No activa nada hasta confirmar con un codigo de la app."""
    from services import mfa
    from services.secretos import cifrar
    from models.mfa import UsuarioMFA
    u, _ = await _quien(authorization, b.reto, db)
    f = await mfa.fila_de(db, u.usuario)
    if f and f.activo:
        raise HTTPException(status_code=409, detail="Ya tienes el segundo factor activo. Desactivalo primero si quieres cambiar de telefono.")
    sec = mfa.nuevo_secreto()
    if f:
        f.secreto_cifrado, f.ultimo_paso = cifrar(sec), 0
    else:
        db.add(UsuarioMFA(usuario=u.usuario, secreto_cifrado=cifrar(sec), activo=False))
    await db.commit()
    return {"secreto": sec, "uri": mfa.uri(u.usuario, sec)}


@router.post("/mfa/activar")
async def mfa_activar(b: MfaActivar, authorization: str = Header(None), db: AsyncSession = Depends(get_db)):
    from services import mfa
    u, por_reto = await _quien(authorization, b.reto, db)
    f = await mfa.fila_de(db, u.usuario)
    if not f or f.activo:
        raise HTTPException(status_code=409, detail="Primero genera el codigo QR")
    try:
        await auth_svc._verificar_bloqueo(db, u.usuario)
    except auth_svc.Bloqueado as e:
        raise HTTPException(status_code=429, detail=f"Demasiados intentos fallidos. Espera {e.minutos} minutos.")
    paso = mfa.verificar(mfa.secreto_de(f), b.codigo, 0)
    if paso is None:
        await auth_svc._fallo(db, u.usuario, "MFA", "Codigo incorrecto al activar")
        raise HTTPException(status_code=422, detail="El codigo no coincide. Revisa que la hora del telefono sea automatica e intenta con el codigo nuevo.")
    cods, huellas = mfa.codigos_recuperacion()
    f.activo, f.ultimo_paso, f.recuperacion, f.activado = True, paso, huellas, datetime.utcnow()
    db.add(LogAcceso(usuario=u.usuario, accion="MFA_ACTIVAR", detalle="Segundo factor activado", exito=True))
    await db.commit()
    out = {"ok": True, "codigos_recuperacion": cods}
    if por_reto:
        out["sesion"] = await auth_svc.sesion_de(db, u, u.usuario)
    return out


class MfaDesactivar(BaseModel):
    password: str
    codigo: str


@router.post("/mfa/desactivar")
async def mfa_desactivar(b: MfaDesactivar, user: dict = Depends(usuario_actual), db: AsyncSession = Depends(get_db)):
    from services import mfa
    u = await _mi_usuario(db, user)
    f = await mfa.fila_de(db, u.usuario)
    if not f or not f.activo:
        raise HTTPException(status_code=409, detail="No tienes el segundo factor activo")
    if os.getenv("MFA_OBLIGATORIO", "").strip().lower() == "todos" or (os.getenv("MFA_OBLIGATORIO", "").strip().lower() == "admin" and u.rol == "admin"):
        raise HTTPException(status_code=403, detail="El segundo factor es obligatorio para tu perfil; no se puede desactivar")
    if not auth_svc.verificar_password(b.password.strip(), u.password_hash):
        raise HTTPException(status_code=403, detail="La contrasena no es correcta")
    if mfa.verificar(mfa.secreto_de(f), b.codigo, f.ultimo_paso) is None and not mfa.usar_recuperacion(f, b.codigo):
        raise HTTPException(status_code=403, detail="El codigo no es correcto")
    await db.delete(f)
    db.add(LogAcceso(usuario=u.usuario, accion="MFA_DESACTIVAR", detalle="Segundo factor desactivado por la propia persona", exito=True))
    await db.commit()
    return {"ok": True}


@router.delete("/mfa/{usuario}")
async def mfa_reiniciar(usuario: str, user: dict = Depends(usuario_actual), db: AsyncSession = Depends(get_db)):
    """El administrador quita el segundo factor de quien perdio el telefono; esa persona lo vuelve a configurar al entrar."""
    from services import mfa
    if user["rol"] != "admin":
        raise HTTPException(status_code=403, detail="Solo el administrador")
    f = await mfa.fila_de(db, usuario.lower().strip())
    if not f:
        raise HTTPException(status_code=404, detail="Esa persona no tiene segundo factor")
    await db.delete(f)
    db.add(LogAcceso(usuario=user["sub"], accion="MFA_REINICIAR", detalle=f"Quito el segundo factor de {usuario}", exito=True))
    await db.commit()
    return {"ok": True}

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
    # las demas sesiones de esta persona se cierran; se entrega una nueva para que esta no se interrumpa
    return {"ok": True, "token": auth_svc.crear_token({"sub": u.usuario, "nombre": u.nombre_display, "pv": auth_svc.huella_password(u.password_hash)})}


@router.get("/mfa-usuarios")
async def mfa_usuarios(user: dict = Depends(usuario_actual), db: AsyncSession = Depends(get_db)):
    """Quienes tienen el segundo factor activo (solo administrador): para ver la cobertura y poder reiniciarlo."""
    from models.mfa import UsuarioMFA
    if user["rol"] != "admin":
        raise HTTPException(status_code=403, detail="Solo el administrador")
    return [r for r in (await db.execute(select(UsuarioMFA.usuario).where(UsuarioMFA.activo.is_(True)))).scalars()]
