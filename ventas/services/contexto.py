"""Piezas comunes de los reportes (antes copiadas en cada router): validar el periodo, resolver el vendedor segun el rol,
leer catalogo y reglas (cache corto que se invalida al cambiarlos) y leer varios meses de facturas."""
import asyncio
import re
import time
from fastapi import HTTPException
from sqlalchemy import select
from ventas.models import CatProducto, ReglaExclusion
from ventas.services import ventas
from ventas.services.ventas import _n

RE_PER = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_TTL = 300   # segundos; la invalidacion explicita (invalidar) cubre los cambios hechos desde esta misma app
_C: dict = {}


def idx(p: str) -> int:
    return int(p[:4]) * 12 + int(p[5:7]) - 1


def per(i: int) -> str:
    return f"{i // 12:04d}-{i % 12 + 1:02d}"


def shift(p: str, k: int) -> str:
    """El periodo AAAA-MM desplazado k meses (negativo = hacia atras)."""
    return per(idx(p) + k)


def meses_hasta(periodo: str, n: int) -> list:
    """Los n meses anteriores y el periodo mismo, del mas viejo al mas nuevo."""
    return [shift(periodo, -k) for k in range(n, -1, -1)]


def validar_periodo(periodo: str) -> str:
    if not RE_PER.match(periodo or ""):
        raise HTTPException(400, "El periodo debe ser AAAA-MM.")
    return periodo


def vendedor_efectivo(u, vendedor: str = None):
    """Un vendedor solo consulta lo suyo; jefe y admin eligen."""
    if u.rol == "vendedor":
        if not u.vendedor_odoo:
            raise HTTPException(403, "Tu usuario no tiene vendedor de Odoo asignado.")
        return u.vendedor_odoo
    return vendedor


def alcance_equipo(u, equipo: str = None):
    return None if u.rol == "vendedor" else equipo


def invalidar():
    _C.clear()


async def catalogo_y_reglas(db):
    """(catalogo por codigo normalizado, reglas de exclusion activas). Las mismas estructuras para todos los reportes."""
    hit = _C.get("v")
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    cat = {_n(c.codigo): {"marca": (c.marca if c.marca and "ning" not in c.marca.lower() else "Sin marca"), "division": c.division, "grupo": c.grupo, "tipo": c.tipo} for c in (await db.execute(select(CatProducto))).scalars()}
    reglas = [{"vendedor": r.vendedor, "tipo": r.tipo, "valor": r.valor, "efecto": r.efecto, "activa": True, "nota": r.nota}
              for r in (await db.execute(select(ReglaExclusion).where(ReglaExclusion.activa.is_(True)))).scalars()]
    _C["v"] = (time.time(), (cat, reglas))
    return cat, reglas


async def cargar_meses(periodos, vendedor=None, notas=True, equipo=None) -> dict:
    """{periodo: lineas}. Hasta 2 meses a la vez contra Odoo; cada mes sale de la cache por mes si ya se leyo."""
    sem = asyncio.Semaphore(2)

    async def uno(p):
        async with sem:
            return p, ventas.filtrar_equipo(await ventas.lineas_facturas(p, vendedor, notas), equipo)
    try:
        return dict(await asyncio.gather(*[uno(p) for p in dict.fromkeys(periodos)]))
    except PermissionError as e:
        raise HTTPException(500, str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"No se pudo leer Odoo: {e}")
