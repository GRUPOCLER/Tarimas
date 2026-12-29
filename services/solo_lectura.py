"""Rol 'visualizador': ve la informacion de un modulo y no puede hacer NADA mas.

Se aplica en un solo lugar (middleware), para que ninguna ruta nueva se escape:
 - Toda peticion que no sea GET/HEAD/OPTIONS se rechaza (403) si el rol del usuario en el modulo de esa ruta es 'visualizador'.
 - Rutas compartidas entre modulos (catalogo, acomodo, ...): se rechaza si TODOS sus roles en esos modulos son de solo lectura.
 - Rutas sin modulo asignado: se rechaza si todos los roles del usuario son de solo lectura (nunca queda un hueco).
 - Las pocas peticiones POST que solo consultan o calculan (EXENTAS) si se permiten.
Las rutas ven al visualizador con el rol 'admin' del modulo (para poder leer todo); aqui se le quita lo de escribir."""
from fastapi import Request
from fastapi.responses import JSONResponse

ROL = "visualizador"
SEGURAS = {"GET", "HEAD", "OPTIONS"}
# prefijo de ruta -> modulos a los que pertenece (si el usuario es visualizador en todos los que tiene de esta lista, no escribe)
PREFIJOS = {
    "/api/entregas": ["embarques"], "/api/reimpresiones": ["embarques"], "/api/analisis": ["embarques"], "/api/dashboard": ["embarques"],
    "/api/catalogo": ["catalogo"], "/api/calculadora": ["calculadora"],
    "/api/inventario": ["inventario"], "/api/acomodo": ["inventario", "rehab"], "/api/recepcion": ["inventario", "rehab"],
    "/api/ov": ["refacciones"], "/api/ov-alertas": ["refacciones"], "/api/ov-cuadrillas": ["refacciones"], "/api/ov-reportes": ["refacciones"],
    "/api/incidencias": ["refacciones"], "/api/seguimiento": ["refacciones", "comercial"],
    "/api/rehab": ["rehab"], "/api/comercial": ["comercial"], "/api/guias": ["comercial", "portal_ov"], "/api/portal": ["portal_ov"], "/api/mesa": ["mesa_ecom"], "/api/fc": ["forecast"], "/api/gastos": ["gastos"], "/api/vt": ["ventas"],
}
# POST/PUT que solo consultan, calculan o inician sesion
EXENTAS = {
    ("POST", "/api/auth/login"), ("POST", "/api/guias/ingesta"),     # la ingesta trae su propio token (Apps Script)
    ("POST", "/api/auth/cambiar-password"), ("PUT", "/api/auth/cuenta"),      # cada quien cambia su propia cuenta
    ("POST", "/api/induccion/marcar"),                                         # y deja constancia de su propia visita guiada
    ("POST", "/api/calculadora/calcular"), ("POST", "/api/calculadora/exportar"), ("POST", "/api/calculadora/ov"),
}


def modulos_de_ruta(path: str):
    p = path.rstrip("/")
    mejor = None
    for pref, mods in PREFIJOS.items():
        if (p == pref or p.startswith(pref + "/")) and (mejor is None or len(pref) > len(mejor[0])):
            mejor = (pref, mods)
    return mejor[1] if mejor else None


def bloquea(metodo: str, path: str, roles: dict) -> bool:
    """roles = {modulo: rol} crudo (con 'visualizador'). True = rechazar."""
    if metodo.upper() in SEGURAS or (metodo.upper(), path.rstrip("/")) in EXENTAS or not roles:
        return False
    mods = modulos_de_ruta(path)
    relevantes = [roles[m] for m in mods if m in roles] if mods else []
    if not relevantes:                      # ruta sin modulo o que no es de sus modulos: aplica lo general
        relevantes = list(roles.values())
    return all(r == ROL for r in relevantes)


async def middleware(request: Request, call_next):
    if request.method in SEGURAS or not request.url.path.startswith("/api/"):
        return await call_next(request)
    auth = request.headers.get("authorization") or ""
    if auth.startswith("Bearer "):
        try:
            from database import AsyncSessionLocal
            from services.auth import verificar_token
            from services.permisos import cargar_usuario, modulos_de
            payload = verificar_token(auth.split(" ", 1)[1])
            if payload:
                async with AsyncSessionLocal() as db:
                    u = await cargar_usuario(db, payload.get("sub"))
                    if u and u.activo and u.rol != "admin":
                        if bloquea(request.method, request.url.path, await modulos_de(db, u)):
                            return JSONResponse({"detail": "Tu acceso es de solo lectura: puedes ver la informacion, no modificarla."}, status_code=403)
        except Exception:
            pass        # si algo falla aqui, las rutas siguen validando el acceso normal
    return await call_next(request)
