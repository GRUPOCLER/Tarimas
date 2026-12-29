import os, hashlib, hmac, secrets
from datetime import datetime, timedelta
from typing import Optional
from fastapi import Depends, HTTPException, Header
from jose import JWTError, jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import Usuario, Bitacora

# Los tokens propios de Forecast (acceso heredado) se firman con una clave derivada: Tarimas nunca los acepta como suyos.
SECRET_KEY = (os.getenv("JWT_SECRET", "") + "|forecast") if os.getenv("JWT_SECRET", "") else ""
ALGORITHM = "HS256"
TOKEN_HORAS = int(os.getenv("TOKEN_HORAS", "8"))

# admin: todo | planeacion: dueno del proceso | director / gerente: ajustan su canal | compras: consulta y confirma
# captura: carga archivos SAP/R1 y ventas perdidas | consulta: solo lectura
ROLES = ("admin", "planeacion", "director", "gerente", "compras", "captura", "consulta")


def hashear(password: str) -> str:
    sal = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), sal.encode(), 200_000).hex()
    return f"pbkdf2${sal}${h}"


def verificar(password: str, guardado: str) -> bool:
    try:
        _, sal, h = guardado.split("$")
    except ValueError:
        return False
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", password.encode(), sal.encode(), 200_000).hex(), h)


def crear_token(usuario: str) -> str:
    if not SECRET_KEY:
        raise HTTPException(503, "JWT_SECRET no está configurado en el servidor.")
    return jwt.encode({"sub": usuario, "exp": datetime.utcnow() + timedelta(hours=TOKEN_HORAS)}, SECRET_KEY, algorithm=ALGORITHM)


async def bitacora(db: AsyncSession, usuario: str, accion: str, detalle: str = ""):
    db.add(Bitacora(usuario=usuario, accion=accion, detalle=detalle[:2000]))
    await db.commit()


class Perfil:
    """Usuario de Forecast ya resuelto: quien es en Tarimas, su rol en el modulo Forecast y sus canales."""
    def __init__(self, usuario, nombre, email, rol, canales, activo=True):
        self.usuario, self.nombre, self.email, self.rol, self.canales, self.activo = usuario, nombre, email, rol, canales or "", activo


# Rol de Tarimas en el modulo "forecast" -> rol de Forecast ('visualizador' lee todo: aqui es 'consulta'; escribir lo bloquea el middleware de solo lectura)
def rol_forecast(rol_modulo: str) -> str:
    return "consulta" if rol_modulo == "visualizador" else rol_modulo


async def perfil_de_tarimas(db: AsyncSession, token: str) -> Optional[Perfil]:
    """Sesion unica: el token de Tarimas. Devuelve None si el token no es de Tarimas."""
    from services.auth import verificar_token
    from services.permisos import cargar_usuario, modulos_de
    payload = verificar_token(token)
    if not payload or not payload.get("sub"):
        return None
    tu = await cargar_usuario(db, payload["sub"])
    if not tu or not tu.activo:
        raise HTTPException(401, "Usuario inactivo.")
    from services.auth import sesion_vigente
    if not sesion_vigente(payload, tu):
        raise HTTPException(401, "Sesión cerrada: vuelve a iniciar sesión.")
    mods = await modulos_de(db, tu)
    rol = "admin" if tu.rol == "admin" else mods.get("forecast")
    if not rol:
        raise HTTPException(403, "No tienes acceso al módulo Forecast.")
    rol = "admin" if rol == "admin" and tu.rol == "admin" else rol_forecast(rol)
    ficha = (await db.execute(select(Usuario).where(Usuario.usuario == tu.usuario))).scalar_one_or_none()
    return Perfil(tu.usuario, tu.nombre_display or tu.usuario, tu.email or "", rol, ficha.canales if ficha else "")


async def usuario_actual(authorization: Optional[str] = Header(None), db: AsyncSession = Depends(get_db)):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "Falta iniciar sesión.")
    token = authorization[7:]
    p = await perfil_de_tarimas(db, token)
    if p:
        return p
    try:
        sub = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM]).get("sub")
    except JWTError:
        raise HTTPException(401, "Sesión inválida o vencida.")
    u = (await db.execute(select(Usuario).where(Usuario.usuario == sub))).scalar_one_or_none()
    if not u or not u.activo:
        raise HTTPException(401, "Usuario inactivo.")
    return u


def requiere(*roles):
    async def dep(u: Usuario = Depends(usuario_actual)) -> Usuario:
        if u.rol != "admin" and u.rol not in roles:
            raise HTTPException(403, "No tienes permiso para esta acción.")
        return u
    return dep


SIN_CANAL = "__sin_canal__"   # canal que no existe: un gerente sin canales asignados no ve nada (antes veia todos)


def canales_de(u: Usuario) -> Optional[set]:
    """None = todos los canales. Gerentes y directores pueden quedar limitados a sus canales; un gerente sin canales no ve ninguno."""
    if u.rol == "admin":
        return None
    lista = {c.strip() for c in (u.canales or "").split(",") if c.strip()}
    if lista:
        return lista
    return {SIN_CANAL} if u.rol == "gerente" else None


# Datos de toda la empresa por SKU (compras, inventario, margen, ABC-XYZ): solo los roles que compran o planean y sin limite de canal.
ROLES_EMPRESA = ("planeacion", "director", "compras")


def ve_empresa(u: Usuario) -> bool:
    return (u.rol == "admin" or u.rol in ROLES_EMPRESA) and canales_de(u) is None


def puede_costo(u: Usuario) -> bool:
    """El costo y el margen los ven Planeacion, Compras, Direccion y el administrador."""
    return u.rol == "admin" or u.rol in ROLES_EMPRESA


def puede_canal(u: Usuario, canal: str) -> bool:
    permitidos = canales_de(u)
    return permitidos is None or canal in permitidos


solo_admin = requiere("admin")
planeacion = requiere("planeacion")
aprueba = requiere("planeacion", "director")
propone = requiere("planeacion", "director", "gerente")
captura = requiere("planeacion", "captura")
lectura = requiere(*ROLES)


async def datos_empresa(u: Usuario = Depends(usuario_actual)) -> Usuario:
    if not ve_empresa(u):
        raise HTTPException(403, "Esta información es de toda la empresa (compras, inventario y margen): solo Planeación, Compras y Dirección sin límite de canal.")
    return u
