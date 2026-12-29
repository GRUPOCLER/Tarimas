"""Correo de avisos (/api/correo): solo el administrador captura la configuracion, prueba el envio y revisa la bitacora."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from services.permisos import usuario_actual
from services import correo as svc
from models.correo import CorreoConfig, CorreoEnvio

router = APIRouter()


async def _admin(u: dict = Depends(usuario_actual)):
    if u.get("rol") != "admin":
        raise HTTPException(403, "Solo el administrador configura el correo de avisos")
    return u


class Datos(BaseModel):
    activo: bool = False
    servidor: str = ""
    puerto: int = 587
    seguridad: str = "starttls"
    usuario: str = ""
    clave: str | None = None            # vacio o ausente = conservar la actual
    remitente_correo: str = ""
    remitente_nombre: str = "Plataforma Grupo CLER"
    responder_a: str = ""


class Prueba(BaseModel):
    destino: str


def _ver(c: CorreoConfig | None) -> dict:
    if not c:
        return {"activo": False, "servidor": "", "puerto": 587, "seguridad": "starttls", "usuario": "", "tiene_clave": False,
                "remitente_correo": "", "remitente_nombre": "Plataforma Grupo CLER", "responder_a": "", "actualizado_por": None, "actualizado": None}
    return {"activo": bool(c.activo), "servidor": c.servidor or "", "puerto": c.puerto or 587, "seguridad": c.seguridad or "starttls", "usuario": c.usuario or "",
            "tiene_clave": bool(c.clave_cifrada), "remitente_correo": c.remitente_correo or "", "remitente_nombre": c.remitente_nombre or "",
            "responder_a": c.responder_a or "", "actualizado_por": c.actualizado_por, "actualizado": c.actualizado.isoformat() if c.actualizado else None}


@router.get("/config")
async def ver(db: AsyncSession = Depends(get_db), u: dict = Depends(_admin)):
    return _ver((await db.execute(select(CorreoConfig).where(CorreoConfig.id == 1))).scalar_one_or_none())


@router.put("/config")
async def guardar(d: Datos, db: AsyncSession = Depends(get_db), u: dict = Depends(_admin)):
    srv = d.servidor.strip().lower()
    if d.activo and not srv:
        raise HTTPException(400, "Falta el servidor de correo (por ejemplo smtp.office365.com).")
    if srv and not all(ch.isalnum() or ch in ".-" for ch in srv):
        raise HTTPException(400, "El servidor solo puede llevar letras, numeros, puntos y guiones (sin http:// ni diagonales).")
    if d.seguridad not in ("starttls", "ssl", "ninguna"):
        raise HTTPException(400, "Seguridad no valida.")
    if not 1 <= d.puerto <= 65535:
        raise HTTPException(400, "Puerto no valido.")
    if d.activo and not svc.correo_valido(d.remitente_correo):
        raise HTTPException(400, "El correo remitente no es valido.")
    if d.responder_a and not svc.correo_valido(d.responder_a):
        raise HTTPException(400, "El correo para respuestas no es valido.")
    if d.seguridad == "ninguna" and d.usuario:
        raise HTTPException(400, "No se envia usuario y contrasena sin cifrado. Elige STARTTLS o SSL.")
    c = (await db.execute(select(CorreoConfig).where(CorreoConfig.id == 1))).scalar_one_or_none()
    if not c:
        c = CorreoConfig(id=1); db.add(c)
    c.activo, c.servidor, c.puerto, c.seguridad, c.usuario = d.activo, srv, d.puerto, d.seguridad, d.usuario.strip()
    c.remitente_correo, c.remitente_nombre, c.responder_a = d.remitente_correo.strip(), d.remitente_nombre.strip()[:100], d.responder_a.strip()
    if d.clave:
        c.clave_cifrada = svc.cifrar(d.clave)
    c.actualizado_por = u["sub"]; c.actualizado = func.now()
    await db.commit()
    await db.refresh(c)
    return _ver(c)


@router.post("/prueba")
async def probar(p: Prueba, u: dict = Depends(_admin)):
    if not svc.correo_valido(p.destino):
        raise HTTPException(400, "El correo de destino no es valido.")
    r = await svc.enviar(p.destino, "Prueba del correo de avisos - Grupo CLER",
                         "Este es un correo de prueba de la plataforma de Grupo CLER.\nSi lo recibes, el correo de avisos quedo bien configurado.", motivo="prueba")
    return r


@router.get("/envios")
async def envios(db: AsyncSession = Depends(get_db), u: dict = Depends(_admin)):
    f = (await db.execute(select(CorreoEnvio).order_by(CorreoEnvio.id.desc()).limit(30))).scalars().all()
    return [{"fecha": x.fecha.isoformat() if x.fecha else None, "destino": x.destino, "asunto": x.asunto, "motivo": x.motivo, "ok": bool(x.ok), "error": x.error} for x in f]
