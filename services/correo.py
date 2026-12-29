"""Envio de correo (SMTP) para alertas, avisos y notificaciones. La configuracion la captura el administrador en la plataforma.
La contrasena se guarda cifrada (Fernet, clave derivada de SECRETOS_CLAVE o, si no existe, de JWT_SECRET) y no se devuelve nunca."""
import asyncio
import base64
import hashlib
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from database import AsyncSessionLocal
from models.correo import CorreoConfig, CorreoEnvio

_EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
TIMEOUT = 20


def _fernet() -> Fernet:
    base = os.getenv("SECRETOS_CLAVE") or os.getenv("JWT_SECRET") or "sin-clave"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("correo|" + base).encode()).digest()))


def cifrar(t: str) -> str:
    return _fernet().encrypt(t.encode()).decode()


def descifrar(t: str) -> str:
    try:
        return _fernet().decrypt(t.encode()).decode()
    except (InvalidToken, ValueError):
        return ""


def correo_valido(c: str) -> bool:
    return bool(c and _EMAIL.match(c.strip()) and len(c) <= 200)


async def leer() -> CorreoConfig | None:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(CorreoConfig).where(CorreoConfig.id == 1))).scalar_one_or_none()


def _enviar_sync(c: dict, para: list, asunto: str, texto: str, html: str | None):
    m = EmailMessage()
    m["From"] = formataddr((c["nombre"], c["correo"]))
    m["To"] = ", ".join(para)
    m["Subject"] = asunto.replace("\n", " ")[:200]
    if c.get("responder_a"):
        m["Reply-To"] = c["responder_a"]
    m.set_content(texto)
    if html:
        m.add_alternative(html, subtype="html")
    ctx = ssl.create_default_context()           # valida el certificado del servidor
    if c["seguridad"] == "ssl":
        s = smtplib.SMTP_SSL(c["servidor"], c["puerto"], timeout=TIMEOUT, context=ctx)
    else:
        s = smtplib.SMTP(c["servidor"], c["puerto"], timeout=TIMEOUT)
    try:
        s.ehlo()
        if c["seguridad"] == "starttls":
            s.starttls(context=ctx); s.ehlo()
        if c["usuario"]:
            s.login(c["usuario"], c["clave"])
        s.send_message(m)
    finally:
        try:
            s.quit()
        except Exception:
            pass


async def enviar(para, asunto: str, texto: str, html: str | None = None, motivo: str = "aviso") -> dict:
    """Devuelve {ok, error}. Nunca lanza: un correo que falla no debe romper el proceso que lo pidio."""
    lista = [p.strip() for p in ([para] if isinstance(para, str) else list(para)) if correo_valido(p)]
    if not lista:
        return {"ok": False, "error": "No hay un destinatario valido."}
    cfg = await leer()
    if not cfg or not cfg.activo or not cfg.servidor or not correo_valido(cfg.remitente_correo or ""):
        return {"ok": False, "error": "El correo de avisos no esta configurado o esta apagado."}
    c = dict(servidor=cfg.servidor, puerto=int(cfg.puerto or 587), seguridad=cfg.seguridad or "starttls", usuario=cfg.usuario or "",
             clave=descifrar(cfg.clave_cifrada or ""), correo=cfg.remitente_correo, nombre=cfg.remitente_nombre or "Plataforma Grupo CLER", responder_a=cfg.responder_a or "")
    ok, err = True, ""
    try:
        await asyncio.to_thread(_enviar_sync, c, lista, asunto, texto, html)
    except Exception as e:
        ok = False
        err = (type(e).__name__ + ": " + str(e)).replace(c["clave"], "***")[:300] if c["clave"] else (type(e).__name__ + ": " + str(e))[:300]
    try:
        async with AsyncSessionLocal() as db:
            db.add(CorreoEnvio(destino=", ".join(lista)[:300], asunto=asunto[:200], motivo=motivo, ok=ok, error=err or None)); await db.commit()
    except Exception:
        pass
    return {"ok": ok, "error": err}
