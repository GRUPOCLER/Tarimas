import os, hashlib, hmac, base64, secrets
from datetime import datetime, timedelta
import bcrypt
from jose import JWTError, jwt
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from models.models import Usuario, LogAcceso

# Sin JWT_SECRET no hay una llave conocida de respaldo: se genera una al azar en cada arranque (las sesiones se cierran al reiniciar)
# y se avisa en el log. Asi nadie puede fabricar sesiones con una llave publicada en el codigo.
SECRET_KEY    = os.getenv("JWT_SECRET") or secrets.token_urlsafe(48)
if not os.getenv("JWT_SECRET"):
    print("[seguridad] JWT_SECRET no esta definida: se uso una llave temporal. Defínela en las variables de Railway para que las sesiones sobrevivan a un reinicio.")
ALGORITHM     = "HS256"
TOKEN_HORAS   = int(os.getenv("TOKEN_HORAS", "8"))

def sha256(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()

def _pre(password: str) -> bytes:
    # bcrypt solo lee 72 bytes: se condensa primero para que ninguna contrasena larga se recorte en silencio
    return base64.b64encode(hashlib.sha256(password.encode()).digest())

def es_hash_antiguo(hashed: str) -> bool:
    """SHA-256 sin sal (heredado de Apps Script): se acepta solo para entrar y se cambia a bcrypt en ese momento."""
    return len(hashed) == 64 and not hashed.startswith("$")

def verificar_password(plain: str, hashed: str) -> bool:
    if not hashed:
        return False
    if es_hash_antiguo(hashed):
        return hmac.compare_digest(sha256(plain), hashed)
    try:
        return bcrypt.checkpw(_pre(plain), hashed.encode())
    except ValueError:
        return False

def hashear_password(password: str) -> str:
    return bcrypt.hashpw(_pre(password), bcrypt.gensalt(rounds=int(os.getenv("BCRYPT_RONDAS", "12")))).decode()

def huella_password(hashed: str) -> str:
    """Marca corta del hash vigente: va dentro del token; si la contrasena cambia, las sesiones anteriores dejan de valer."""
    return hashlib.sha256((hashed or "").encode()).hexdigest()[:12]

def crear_token(data: dict) -> str:
    payload = data.copy()
    payload["exp"] = datetime.utcnow() + timedelta(hours=TOKEN_HORAS)
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)

def verificar_token(token: str) -> dict | None:
    """Sesion normal. Los retos del segundo factor (claim 'uso') no sirven como sesion."""
    try:
        p = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
    return None if p.get("uso") else p


def crear_reto(usuario: str, uso: str, minutos: int = 5) -> str:
    """Pase corto que solo vale para completar el segundo factor (uso = mfa | mfa_enrolar)."""
    return jwt.encode({"sub": usuario, "uso": uso, "exp": datetime.utcnow() + timedelta(minutes=minutos)}, SECRET_KEY, algorithm=ALGORITHM)


def verificar_reto(token: str, uso: str) -> str | None:
    try:
        p = jwt.decode(token or "", SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return None
    return p.get("sub") if p.get("uso") == uso else None


def sesion_vigente(payload: dict, usuario) -> bool:
    """El token debe traer la huella de la contrasena actual: al cambiarla (o restablecerla) las sesiones anteriores se cierran."""
    return bool(payload.get("pv")) and hmac.compare_digest(payload["pv"], huella_password(usuario.password_hash))

PASSWORD_MIN = 8

def validar_password(p: str) -> str | None:
    """Texto del problema, o None si la contrasena cumple la politica (8 o mas caracteres, con letras y al menos un numero)."""
    import re
    if len(p) < PASSWORD_MIN:
        return f"La contrasena debe tener al menos {PASSWORD_MIN} caracteres"
    if len(p) > 128:
        return "La contrasena es demasiado larga (maximo 128 caracteres)"
    if not (re.search(r"[A-Za-z]", p) and re.search(r"\d", p)):
        return "Usa letras y al menos un numero"
    return None


class Bloqueado(Exception):
    def __init__(self, minutos: int):
        self.minutos = minutos


INTENTOS_MAX = int(os.getenv("LOGIN_INTENTOS_MAX", "5"))
BLOQUEO_MIN = int(os.getenv("LOGIN_BLOQUEO_MIN", "15"))
_FALSO = bcrypt.hashpw(b"x", bcrypt.gensalt(rounds=int(os.getenv("BCRYPT_RONDAS", "12")))) # para gastar el mismo tiempo cuando el usuario no existe


async def _verificar_bloqueo(db: AsyncSession, clave: str):
    """Tras INTENTOS_MAX fallas seguidas (contrasena o codigo) la cuenta espera BLOQUEO_MIN minutos. Se cuenta desde el ultimo acierto."""
    from sqlalchemy import text as _t
    filas = (await db.execute(
        select(LogAcceso.exito, LogAcceso.fecha).where(LogAcceso.usuario == clave, LogAcceso.accion.in_(("LOGIN", "MFA")),
                                                       LogAcceso.fecha > func.now() - _t(f"interval '{BLOQUEO_MIN} minutes'"))
        .order_by(LogAcceso.id.desc()).limit(INTENTOS_MAX))).all()
    seguidas = 0
    for exito, _ in filas:
        if exito:
            break
        seguidas += 1
    if seguidas >= INTENTOS_MAX:
        raise Bloqueado(BLOQUEO_MIN)


async def _fallo(db: AsyncSession, clave: str, accion: str, detalle: str):
    await _log(db, clave, accion, detalle, False)


async def login(db: AsyncSession, usuario: str, password: str):
    """Devuelve la sesion, {'mfa_requerido', 'reto'} / {'mfa_enrolar', 'reto'} cuando falta el segundo factor, o None si los datos no son correctos.
    Lanza Bloqueado tras demasiados intentos fallidos."""
    entrada = usuario.lower().strip()[:120]
    await _verificar_bloqueo(db, entrada)
    result = await db.execute(
        select(Usuario).where(
            (Usuario.usuario == entrada) | (func.lower(Usuario.email) == entrada)
        )
    )
    usu = result.scalar_one_or_none()
    if not usu or not usu.activo:
        bcrypt.checkpw(b"x", _FALSO)            # mismo tiempo de respuesta exista o no el usuario
        await _fallo(db, entrada, "LOGIN", "Usuario no encontrado o inactivo")
        return None
    if not verificar_password(password.strip(), usu.password_hash):
        await _fallo(db, entrada, "LOGIN", "Password incorrecto")
        return None
    if es_hash_antiguo(usu.password_hash):
        usu.password_hash = hashear_password(password.strip())   # cambio transparente a bcrypt
    usu.ultimo_acceso = datetime.utcnow()
    await db.commit()
    from services import mfa
    if await mfa.tiene_activo(db, usu.usuario):
        return {"mfa_requerido": True, "reto": crear_reto(usu.usuario, "mfa")}
    pol = os.getenv("MFA_OBLIGATORIO", "").strip().lower()     # "admin" = administradores; "todos" = todas las personas
    if pol == "todos" or (pol == "admin" and usu.rol == "admin"):
        return {"mfa_enrolar": True, "reto": crear_reto(usu.usuario, "mfa_enrolar", 15)}
    return await _sesion(db, usu, entrada)


async def sesion_de(db: AsyncSession, usu, usuario_tecleado: str):
    return await _sesion(db, usu, usuario_tecleado)


async def _sesion(db: AsyncSession, usu, usuario_tecleado: str):
    await _log(db, usuario_tecleado, "LOGIN", "Sesion iniciada", True)
    from services.permisos import modulos_de
    token = crear_token({"sub": usu.usuario, "nombre": usu.nombre_display, "pv": huella_password(usu.password_hash)})
    return {"token": token, "usuario": usu.usuario, "nombre": usu.nombre_display,
            "es_admin": usu.rol == "admin", "modulos": await modulos_de(db, usu),
            "expira_horas": TOKEN_HORAS}

async def _log(db: AsyncSession, usuario: str, accion: str, detalle: str, exito: bool):
    db.add(LogAcceso(usuario=usuario, accion=accion, detalle=detalle, exito=exito))
    await db.commit()
