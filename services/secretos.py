"""Cifrado de secretos guardados en la base (contrasena del correo, semilla del segundo factor). Fernet con llave derivada de
SECRETOS_CLAVE o, si no existe, de JWT_SECRET. Si se cambia esa variable, lo cifrado ya no se puede leer y hay que capturarlo de nuevo."""
import base64
import hashlib
import os
from cryptography.fernet import Fernet, InvalidToken


def _fernet() -> Fernet:
    base = os.getenv("SECRETOS_CLAVE") or os.getenv("JWT_SECRET")
    if not base:
        from services.auth import SECRET_KEY
        base = SECRET_KEY
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("secretos|" + base).encode()).digest()))


def cifrar(t: str) -> str:
    return _fernet().encrypt(t.encode()).decode()


def descifrar(t: str) -> str:
    try:
        return _fernet().decrypt(t.encode()).decode()
    except (InvalidToken, ValueError):
        return ""
