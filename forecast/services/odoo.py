"""Cliente Odoo de SOLO LECTURA (JSON-RPC). La configuracion vive en las variables de Railway:
ODOO_URL, ODOO_DB, ODOO_LOGIN, ODOO_API_KEY (y opcional ODOO_TIMEOUT). Mismo patron que el Sistema Operativo.
Nunca se escribe en Odoo: cualquier metodo fuera de LECTURA se rechaza antes de salir a la red."""
import os
import httpx

ODOO_URL      = os.getenv("ODOO_URL", "").rstrip("/")
ODOO_DB       = os.getenv("ODOO_DB", "")
ODOO_LOGIN    = os.getenv("ODOO_LOGIN", "")
ODOO_PASSWORD = os.getenv("ODOO_API_KEY", "")
ODOO_TIMEOUT  = float(os.getenv("ODOO_TIMEOUT", "60"))

LECTURA = {"search", "search_read", "search_count", "read", "read_group", "fields_get", "name_search", "name_get"}
_TRANSPORT = None   # solo para pruebas
_uid_cache: dict = {}


def configurado() -> bool:
    return bool(ODOO_URL and ODOO_DB and ODOO_LOGIN and ODOO_PASSWORD)


def faltantes() -> list:
    pares = {"ODOO_URL": ODOO_URL, "ODOO_DB": ODOO_DB, "ODOO_LOGIN": ODOO_LOGIN, "ODOO_API_KEY": ODOO_PASSWORD}
    return [k for k, v in pares.items() if not v]


def _cliente(timeout=None):
    return httpx.AsyncClient(timeout=timeout or ODOO_TIMEOUT, transport=_TRANSPORT)


async def _llamar(client, service: str, method: str, args: list) -> dict:
    r = await client.post(ODOO_URL + "/jsonrpc", json={"jsonrpc": "2.0", "method": "call",
                                                       "params": {"service": service, "method": method, "args": args}})
    r.raise_for_status()
    return r.json()


async def _uid(client) -> int:
    if "uid" in _uid_cache:
        return _uid_cache["uid"]
    data = await _llamar(client, "common", "login", [ODOO_DB, ODOO_LOGIN, ODOO_PASSWORD])
    uid = data.get("result")
    if not uid:
        raise Exception("No se pudo autenticar en Odoo: " + str(data.get("error", "")))
    _uid_cache["uid"] = uid
    return uid


async def rpc(model: str, method: str, args: list, kwargs: dict = None, _reintento: bool = True, timeout: float = None):
    if method not in LECTURA:
        raise PermissionError(f"Metodo '{method}' bloqueado: este sistema solo lee de Odoo.")
    if not configurado():
        raise Exception("Faltan variables de Odoo en Railway: " + ", ".join(faltantes()) + ".")
    try:
        async with _cliente(timeout) as client:
            data = await _llamar(client, "object", "execute_kw",
                                 [ODOO_DB, await _uid(client), ODOO_PASSWORD, model, method, args, kwargs or {}])
    except httpx.TimeoutException:
        raise Exception("Odoo no respondio a tiempo. Intenta de nuevo en un momento.")
    if "error" in data:
        msg = data["error"].get("data", {}).get("message", "Error Odoo")
        # El uid guardado puede haber caducado (cambio de clave, reinicio de Odoo): se reautentica una vez.
        if _reintento and any(p in msg.lower() for p in ("access", "denied", "session")):
            _uid_cache.clear()
            return await rpc(model, method, args, kwargs, _reintento=False, timeout=timeout)
        raise Exception(msg)
    return data["result"]


async def search_read(model: str, dominio: list, campos: list, limite: int = 0, orden: str = None, offset: int = 0):
    kw = {"fields": campos, "offset": offset}
    if limite:
        kw["limit"] = limite
    if orden:
        kw["order"] = orden
    return await rpc(model, "search_read", [dominio], kw)


async def estado() -> dict:
    """Diagnostico sin exponer valores: que variables hay, version de Odoo y si el login funciona."""
    out = {"configurado": configurado(), "faltan": faltantes(), "version": None, "login_ok": False, "error": None}
    if not ODOO_URL:
        return out
    try:
        async with _cliente(15) as client:
            v = (await _llamar(client, "common", "version", [])).get("result") or {}
            out["version"] = v.get("server_version")
            if configurado():
                out["login_ok"] = bool(await _uid(client))
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out
