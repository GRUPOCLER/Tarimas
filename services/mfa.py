"""TOTP (RFC 6238) con la libreria estandar: compatible con Microsoft Authenticator, Google Authenticator, Authy, 1Password, etc."""
import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from urllib.parse import quote
from sqlalchemy import select
from models.mfa import UsuarioMFA
from services.secretos import cifrar, descifrar

EMISOR = "Grupo CLER"
PASO = 30
VENTANA = 1          # tolera +-30 s de diferencia de reloj


def nuevo_secreto() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _codigo(secreto: str, paso: int) -> str:
    clave = base64.b32decode(secreto + "=" * (-len(secreto) % 8))
    h = hmac.new(clave, struct.pack(">Q", paso), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    return str((struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % 1_000_000).zfill(6)


def uri(usuario: str, secreto: str) -> str:
    return f"otpauth://totp/{quote(EMISOR)}:{quote(usuario)}?secret={secreto}&issuer={quote(EMISOR)}&algorithm=SHA1&digits=6&period={PASO}"


def verificar(secreto: str, codigo: str, ultimo_paso: int = 0) -> int | None:
    """Devuelve el intervalo aceptado, o None. Rechaza un codigo ya usado (paso <= ultimo_paso)."""
    c = "".join(ch for ch in (codigo or "") if ch.isdigit())
    if len(c) != 6:
        return None
    ahora = int(time.time() // PASO)
    for p in range(ahora - VENTANA, ahora + VENTANA + 1):
        if p > (ultimo_paso or 0) and hmac.compare_digest(_codigo(secreto, p), c):
            return p
    return None


def _huella(c: str) -> str:
    return hashlib.sha256(c.replace("-", "").upper().encode()).hexdigest()


def codigos_recuperacion(n: int = 8) -> tuple[list, str]:
    """Codigos de un solo uso (se muestran una vez); en la base solo queda su huella."""
    cods = [secrets.token_hex(2).upper() + "-" + secrets.token_hex(2).upper() + "-" + secrets.token_hex(2).upper() for _ in range(n)]
    return cods, json.dumps([_huella(c) for c in cods])


def usar_recuperacion(fila: UsuarioMFA, codigo: str) -> bool:
    try:
        lista = json.loads(fila.recuperacion or "[]")
    except ValueError:
        lista = []
    h = _huella(codigo or "")
    if h in lista:
        lista.remove(h); fila.recuperacion = json.dumps(lista)
        return True
    return False


async def fila_de(db, usuario: str) -> UsuarioMFA | None:
    return (await db.execute(select(UsuarioMFA).where(UsuarioMFA.usuario == usuario))).scalar_one_or_none()


async def tiene_activo(db, usuario: str) -> bool:
    f = await fila_de(db, usuario)
    return bool(f and f.activo)


def secreto_de(fila: UsuarioMFA) -> str:
    return descifrar(fila.secreto_cifrado)
