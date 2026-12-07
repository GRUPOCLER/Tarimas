"""Cuadrillas de Refacciones: equipos de surtido por almacen.
Regla: solo los operadores quedan acotados a su cuadrilla (ven y operan las OV de su equipo y las que aun no tienen cuadrilla).
Los gerentes y administradores ven y asignan todo. Si no hay cuadrillas activas, nada cambia."""
from sqlalchemy import select
from models.models import OVCuadrilla, OVCuadrillaMiembro


def norm(s) -> str:
    return " ".join(str(s or "").strip().upper().split())


def lista_almacenes(c: OVCuadrilla) -> list:
    return [a.strip() for a in (c.almacenes or "").split(",") if a.strip()]


async def activas(db) -> list:
    return list((await db.execute(select(OVCuadrilla).where(OVCuadrilla.activa == True).order_by(OVCuadrilla.nombre))).scalars())  # noqa: E712


async def cuadrilla_de_almacen(db, almacen):
    """id de la cuadrilla activa cuyo almacen coincide con el de la OV (None si no hay coincidencia o es ambigua)."""
    a = norm(almacen)
    if not a:
        return None
    hit = [c.id for c in await activas(db) if a in {norm(x) for x in lista_almacenes(c)}]
    return hit[0] if len(hit) == 1 else None


async def restriccion(db, user):
    """None = sin restriccion. Set de ids de cuadrilla = el usuario (operador) solo ve esas y las OV sin cuadrilla."""
    if user.get("rol") != "operador":
        return None
    if not await activas(db):
        return None
    yo = (user.get("sub") or "").lower()
    ids = (await db.execute(select(OVCuadrillaMiembro.cuadrilla_id).where(OVCuadrillaMiembro.usuario == yo))).scalars().all()
    activos = {c.id for c in await activas(db)}
    return {i for i in ids if i in activos}


def prep_de(ov):
    """Cuadrilla que prepara/embala la OV: la elegida para preparar o, si no hay, la misma que surte."""
    return ov.prep_cuadrilla_id or ov.cuadrilla_id


def visible(ov, restr) -> bool:
    """El operador ve la OV si es de su cuadrilla (surte o prepara) o si aun no tiene cuadrilla."""
    return restr is None or (ov.cuadrilla_id is None and ov.prep_cuadrilla_id is None) or ov.cuadrilla_id in restr or ov.prep_cuadrilla_id in restr


def puede_etapa(ov, restr, etapa) -> bool:
    """Surtido lo hace la cuadrilla que surte; preparacion, la que prepara."""
    if restr is None:
        return True
    c = ov.cuadrilla_id if etapa == "surtido" else prep_de(ov)
    return c is None or c in restr


async def miembros(db, cuadrilla_id) -> set:
    return {u.lower() for u in (await db.execute(select(OVCuadrillaMiembro.usuario).where(OVCuadrillaMiembro.cuadrilla_id == cuadrilla_id))).scalars()}
