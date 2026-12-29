"""Cliente unico de Odoo (JSON-RPC, SOLO LECTURA) para toda la plataforma: Almacen, Forecast, Ventas, Gastos y Mesa E-commerce.

Antes habia tres copias (services/odoo.py, forecast/services/odoo.py, ventas/services/odoo.py), cada una con su propia autenticacion y una conexion
nueva por llamada. Ahora hay una sola: un login, conexiones reutilizadas, un tope de llamadas simultaneas (para no saturar Odoo cuando coinciden
la sincronizacion de inventario, la Mesa, el Forecast y un reporte) y un contador de uso por modelo (GET /api/odoo/uso)."""
import asyncio
import os
import re
import time
import httpx

ODOO_URL = os.getenv("ODOO_URL", "").rstrip("/")
ODOO_DB = os.getenv("ODOO_DB", "")
ODOO_LOGIN = os.getenv("ODOO_LOGIN", "")
ODOO_PASSWORD = os.getenv("ODOO_API_KEY", "")
ODOO_TIMEOUT = float(os.getenv("ODOO_TIMEOUT", "60"))
CONCURRENCIA = max(1, int(os.getenv("ODOO_CONCURRENCIA", "6") or 6))
LECTURA = {"search", "search_read", "search_count", "read", "read_group", "fields_get", "name_search", "name_get"}

_TRANSPORT = None          # solo para pruebas
_uid_cache: dict = {}
CAMPOS_OMITIDOS: dict = {}  # "modelo.campo" -> veces que Odoo lo rechazo (campo renombrado o eliminado entre versiones)
USO: dict = {}              # (modelo, metodo) -> {"llamadas", "cache", "ms", "errores"}
_TTL_CACHE: dict = {}       # (modelo, metodo, args, kwargs) -> (vence, resultado); solo para llamadas con ttl
_est = {"loop": None, "transport": None, "client": None, "sem": None}


def configurado() -> bool:
    return bool(ODOO_URL and ODOO_DB and ODOO_LOGIN and ODOO_PASSWORD)


def faltantes() -> list:
    return [n for n, v in (("ODOO_URL", ODOO_URL), ("ODOO_DB", ODOO_DB), ("ODOO_LOGIN", ODOO_LOGIN), ("ODOO_API_KEY", ODOO_PASSWORD)) if not v]


def _cliente(timeout=None):
    """Cliente compartido (conexiones reutilizadas). Se recrea si cambia el ciclo de eventos o el transporte de pruebas."""
    loop = asyncio.get_running_loop()
    if _est["client"] is None or _est["loop"] is not loop or _est["transport"] is not _TRANSPORT or getattr(loop, "is_closed", lambda: False)():
        _est.update(loop=loop, transport=_TRANSPORT, sem=asyncio.Semaphore(CONCURRENCIA),
                    client=httpx.AsyncClient(timeout=ODOO_TIMEOUT, transport=_TRANSPORT, limits=httpx.Limits(max_connections=CONCURRENCIA * 2, max_keepalive_connections=CONCURRENCIA)))
    return _est["client"]


async def llamar(service: str, method: str, args: list, timeout=None) -> dict:
    c = _cliente()
    async with _est["sem"]:
        r = await c.post(ODOO_URL + "/jsonrpc", json={"jsonrpc": "2.0", "method": "call", "params": {"service": service, "method": method, "args": args}},
                         timeout=timeout or ODOO_TIMEOUT)
    r.raise_for_status()
    return r.json()


async def _uid(timeout=None) -> int:
    if "uid" in _uid_cache:
        return _uid_cache["uid"]
    data = await llamar("common", "login", [ODOO_DB, ODOO_LOGIN, ODOO_PASSWORD], timeout)
    uid = data.get("result")
    if not uid:
        raise Exception("No se pudo autenticar en Odoo: " + str(data.get("error", "")))
    _uid_cache["uid"] = uid
    return uid


def _campo_invalido(msg: str, model: str):
    m = re.search(r"Invalid field '([^']+)' on '([^']+)'", msg or "")
    if m and m.group(2) == model:
        return m.group(1)
    m = re.search(r"(?:Unknown|Invalid) field '([^']+)'", msg or "")
    return m.group(1) if m else None


def _marcar(model, method, ms=0, cache=False, error=False):
    u = USO.setdefault((model, method), {"llamadas": 0, "cache": 0, "ms": 0, "errores": 0})
    u["cache" if cache else "llamadas"] += 1
    u["ms"] += ms
    u["errores"] += 1 if error else 0


async def rpc(model: str, method: str, args: list, kwargs: dict = None, _reintento: bool = True, timeout: float = None, ttl: int = 0, al_omitir=None):
    """execute_kw de solo lectura. ttl > 0 guarda el resultado esos segundos (para catalogos que cambian poco); sin ttl siempre consulta."""
    if method not in LECTURA:
        raise PermissionError(f"Metodo '{method}' bloqueado: esta plataforma solo lee de Odoo.")
    if not configurado():
        raise Exception("Faltan variables de Odoo en Railway: " + ", ".join(faltantes()) + ".")
    clave = None
    if ttl:
        clave = (model, method, repr(args), repr(sorted((kwargs or {}).items())))
        hit = _TTL_CACHE.get(clave)
        if hit and hit[0] > time.time():
            _marcar(model, method, cache=True)
            return hit[1]
    t0 = time.time()
    try:
        data = await llamar("object", "execute_kw", [ODOO_DB, await _uid(timeout), ODOO_PASSWORD, model, method, args, kwargs or {}], timeout)
    except httpx.TimeoutException:
        _marcar(model, method, (time.time() - t0) * 1000, error=True)
        raise Exception("Odoo no respondio a tiempo. Intenta de nuevo en un momento.")
    if "error" in data:
        msg = data["error"].get("data", {}).get("message", "Error Odoo")
        # El uid guardado pudo caducar (cambio de clave, reinicio de Odoo): se reautentica una vez.
        if _reintento and any(p in msg.lower() for p in ("access", "denied", "session")):
            _uid_cache.clear()
            return await rpc(model, method, args, kwargs, _reintento=False, timeout=timeout, ttl=ttl, al_omitir=al_omitir)
        # Red de seguridad entre versiones: si Odoo rechaza un campo pedido en 'fields', se omite y se reintenta.
        kw = dict(kwargs or {})
        malo = _campo_invalido(msg, model)
        if malo and isinstance(kw.get("fields"), list) and malo in kw["fields"]:
            kw["fields"] = [f for f in kw["fields"] if f != malo]
            CAMPOS_OMITIDOS[model + "." + malo] = CAMPOS_OMITIDOS.get(model + "." + malo, 0) + 1
            if al_omitir:
                al_omitir(model)
            return await rpc(model, method, args, kw, _reintento=_reintento, timeout=timeout, ttl=ttl, al_omitir=al_omitir)
        _marcar(model, method, (time.time() - t0) * 1000, error=True)
        raise Exception(msg)
    _marcar(model, method, (time.time() - t0) * 1000)
    if clave:
        _TTL_CACHE[clave] = (time.time() + ttl, data["result"])
    return data["result"]


async def search_read(model: str, dominio: list, campos: list, limite: int = 0, orden: str = None, offset: int = 0, ttl: int = 0):
    kw = {"fields": campos, "offset": offset}
    if limite:
        kw["limit"] = limite
    if orden:
        kw["order"] = orden
    return await rpc(model, "search_read", [dominio], kw, ttl=ttl)


async def estado() -> dict:
    """Diagnostico sin exponer valores: que variables hay, version de Odoo y si el login funciona."""
    out = {"configurado": configurado(), "faltan": faltantes(), "version": None, "login_ok": False, "error": None}
    if not ODOO_URL:
        return out
    try:
        v = (await llamar("common", "version", [], 15)).get("result") or {}
        out["version"] = v.get("server_version")
        if configurado():
            out["login_ok"] = bool(await _uid(15))
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def uso() -> list:
    """Llamadas a Odoo desde que arranco el servidor, por modelo y metodo (para ver que se consulta de mas)."""
    filas = [{"modelo": m, "metodo": k, **v, "ms_promedio": round(v["ms"] / v["llamadas"]) if v["llamadas"] else 0} for (m, k), v in USO.items()]
    return sorted(filas, key=lambda x: -x["llamadas"])
