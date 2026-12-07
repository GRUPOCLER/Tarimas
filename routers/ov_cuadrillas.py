"""Cuadrillas de Refacciones: equipos de surtido por almacen, cada uno con su jefe. Ver services/cuadrillas.py."""
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, func, delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import OVCuadrilla, OVCuadrillaMiembro, OrdenVenta, OVBitacora, Usuario, UsuarioModulo
from services.permisos import acceso_modulo
from services.comunes import exigir_roles
from services import cuadrillas as cq

get_current_user = acceso_modulo("refacciones")
router = APIRouter()
FINALES = ("entregada_sap", "facturada", "cancelada")


class MiembroIn(BaseModel):
    usuario: str
    es_jefe: bool = False


class CuadrillaIn(BaseModel):
    nombre: str
    almacenes: list[str] = []
    miembros: list[MiembroIn] = []
    activa: bool = True


async def _usuarios_refacciones(db) -> dict:
    r = await db.execute(
        select(Usuario.usuario, Usuario.nombre_display, UsuarioModulo.rol)
        .join(UsuarioModulo, UsuarioModulo.usuario == Usuario.usuario)
        .where(UsuarioModulo.modulo == "refacciones", Usuario.activo == True))  # noqa: E712
    return {u.lower(): {"usuario": u.lower(), "nombre": n or u, "rol": rol} for u, n, rol in r.all()}


async def _ser(db, c: OVCuadrilla, usuarios, abiertas) -> dict:
    ms = (await db.execute(select(OVCuadrillaMiembro).where(OVCuadrillaMiembro.cuadrilla_id == c.id))).scalars().all()
    return {"id": c.id, "nombre": c.nombre, "almacenes": cq.lista_almacenes(c), "activa": bool(c.activa), "ovs_abiertas": abiertas.get(c.id, 0),
            "miembros": sorted([{"usuario": m.usuario, "nombre": (usuarios.get(m.usuario) or {}).get("nombre", m.usuario), "es_jefe": bool(m.es_jefe),
                                 "rol": (usuarios.get(m.usuario) or {}).get("rol", "")} for m in ms], key=lambda x: (not x["es_jefe"], x["nombre"]))}


@router.get("")
async def listar(db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    jefe = user.get("rol") in ("admin", "gerente")
    usuarios = await _usuarios_refacciones(db)
    abiertas = {cid: n for cid, n in (await db.execute(select(OrdenVenta.cuadrilla_id, func.count()).where(OrdenVenta.estatus.notin_(FINALES), OrdenVenta.cuadrilla_id.is_not(None)).group_by(OrdenVenta.cuadrilla_id))).all()}
    cs = list((await db.execute(select(OVCuadrilla).order_by(OVCuadrilla.nombre))).scalars())
    if not jefe:
        mias = await cq.restriccion(db, user) or set()
        cs = [c for c in cs if c.id in mias]
    out = {"cuadrillas": [await _ser(db, c, usuarios, abiertas) for c in cs]}
    if jefe:
        out["almacenes_detectados"] = [{"almacen": a or "(vacio)", "ovs": n, "sin_cuadrilla": sc} for a, n, sc in (await db.execute(
            select(OrdenVenta.almacen, func.count(), func.count().filter(OrdenVenta.cuadrilla_id.is_(None))).group_by(OrdenVenta.almacen).order_by(func.count().desc()))).all()]
        out["usuarios"] = sorted(usuarios.values(), key=lambda x: x["nombre"])
    return out


async def _guardar(db, c: OVCuadrilla, b: CuadrillaIn, user):
    nombre = b.nombre.strip()
    if len(nombre) < 2:
        raise HTTPException(400, "Escribe el nombre de la cuadrilla.")
    dup = (await db.execute(select(OVCuadrilla).where(func.lower(OVCuadrilla.nombre) == nombre.lower(), OVCuadrilla.id != (c.id or 0)))).scalars().first()
    if dup:
        raise HTTPException(409, f"Ya existe la cuadrilla «{nombre}».")
    alms = []
    for a in b.almacenes:
        if a.strip() and cq.norm(a) not in {cq.norm(x) for x in alms}:
            alms.append(a.strip())
    otras = [o for o in await cq.activas(db) if o.id != (c.id or 0)]
    for o in otras:
        cruce = {cq.norm(x) for x in alms} & {cq.norm(x) for x in cq.lista_almacenes(o)}
        if b.activa and cruce:
            raise HTTPException(409, f"El almacén {sorted(cruce)[0]} ya pertenece a la cuadrilla «{o.nombre}». Un almacén solo puede ir en una cuadrilla.")
    usuarios = await _usuarios_refacciones(db)
    vistos = set()
    for m in b.miembros:
        u = m.usuario.strip().lower()
        if u not in usuarios:
            raise HTTPException(400, f"{m.usuario} no está activo en Refacciones.")
        if m.es_jefe and usuarios[u]["rol"] not in ("gerente", "admin"):
            raise HTTPException(400, f"{usuarios[u]['nombre']} no es gerente; el jefe de cuadrilla debe serlo.")
        if u in vistos:
            raise HTTPException(400, f"{usuarios[u]['nombre']} está repetido.")
        vistos.add(u)
    c.nombre, c.almacenes, c.activa = nombre, ", ".join(alms), bool(b.activa)
    if not c.id:
        c.creado_por = user["sub"]
        db.add(c)
    await db.flush()
    await db.execute(delete(OVCuadrillaMiembro).where(OVCuadrillaMiembro.cuadrilla_id == c.id))
    for m in b.miembros:
        db.add(OVCuadrillaMiembro(cuadrilla_id=c.id, usuario=m.usuario.strip().lower(), es_jefe=m.es_jefe))


@router.post("")
async def crear(b: CuadrillaIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    exigir_roles(user, "admin")
    await _guardar(db, OVCuadrilla(), b, user)
    await db.commit()
    return await listar(db, user)


@router.put("/{cid}")
async def editar(cid: int, b: CuadrillaIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    exigir_roles(user, "admin")
    c = await db.get(OVCuadrilla, cid)
    if not c:
        raise HTTPException(404, "No existe esa cuadrilla.")
    await _guardar(db, c, b, user)
    await db.commit()
    return await listar(db, user)


@router.delete("/{cid}")
async def borrar(cid: int, db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    exigir_roles(user, "admin")
    c = await db.get(OVCuadrilla, cid)
    if not c:
        raise HTTPException(404, "No existe esa cuadrilla.")
    n = (await db.execute(select(func.count()).select_from(OrdenVenta).where(OrdenVenta.cuadrilla_id == cid))).scalar()
    if n:
        raise HTTPException(409, f"Tiene {n} OV ligadas. Desactívala en lugar de borrarla.")
    await db.execute(delete(OVCuadrillaMiembro).where(OVCuadrillaMiembro.cuadrilla_id == cid))
    await db.delete(c)
    await db.commit()
    return await listar(db, user)


@router.post("/aplicar")
async def aplicar(db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    """Asigna cuadrilla a las OV abiertas que aun no tienen, segun su almacen. No toca las que ya tienen una (ni las movidas a mano)."""
    exigir_roles(user, "admin", "gerente")
    ovs = (await db.execute(select(OrdenVenta).where(OrdenVenta.cuadrilla_id.is_(None), OrdenVenta.estatus.notin_(FINALES)))).scalars().all()
    n = 0
    for o in ovs:
        cid = await cq.cuadrilla_de_almacen(db, o.almacen)
        if cid:
            o.cuadrilla_id = cid
            db.add(OVBitacora(ov_id=o.id, por=user["sub"], accion="cuadrilla", motivo=f"Cuadrilla asignada por almacén ({o.almacen})"))
            n += 1
    await db.commit()
    return {"asignadas": n, "revisadas": len(ovs)}


class MoverIn(BaseModel):
    cuadrilla_id: Optional[int] = None
    motivo: Optional[str] = None


@router.put("/ov/{ov_id}")
async def mover_ov(ov_id: str, b: MoverIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    """Cambia una OV de cuadrilla (ajuste manual). Si sus responsables no son del nuevo equipo, se les quita la asignacion."""
    exigir_roles(user, "admin", "gerente")
    ov = await db.get(OrdenVenta, ov_id)
    if not ov:
        raise HTTPException(404, "No existe esa OV.")
    nueva = None
    if b.cuadrilla_id:
        nueva = await db.get(OVCuadrilla, b.cuadrilla_id)
        if not nueva or not nueva.activa:
            raise HTTPException(404, "Esa cuadrilla no existe o está desactivada.")
    equipo = await cq.miembros(db, nueva.id) if nueva else set()
    quitados = []
    if nueva and equipo:
        for e in ("surtido", "prep"):
            a = (getattr(ov, "asig_" + e) or "").lower()
            if a and a not in equipo:
                setattr(ov, "asig_" + e, None); setattr(ov, f"asig_{e}_en", None); setattr(ov, f"asig_{e}_por", None)
                quitados.append(f"{e}: {a}")
    antes = ov.cuadrilla_id
    ov.cuadrilla_id = nueva.id if nueva else None
    nombres = {c.id: c.nombre for c in (await db.execute(select(OVCuadrilla))).scalars()}
    nom = lambda i: nombres.get(i) if i else "sin cuadrilla"
    db.add(OVBitacora(ov_id=ov.id, por=user["sub"], accion="cuadrilla",
                      motivo=f"{nom(antes)} -> {nom(ov.cuadrilla_id)}" + (f". {b.motivo}" if b.motivo else "") + (f". Se quitó la asignación de {', '.join(quitados)}" if quitados else "")))
    await db.commit()
    return {"ok": True, "cuadrilla_id": ov.cuadrilla_id, "asignaciones_quitadas": quitados}


class PrepIn(BaseModel):
    cuadrilla_id: Optional[int] = None      # None = que prepare la misma cuadrilla que surte
    con_complementos: bool = False          # aplica lo mismo a las OV ligadas (principal y complementos)
    motivo: Optional[str] = None


@router.put("/ov/{ov_id}/preparacion")
async def lugar_preparacion(ov_id: str, b: PrepIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    """Define que cuadrilla prepara/embala la OV (p. ej. todo en Mezzanine aunque se surta en otro almacen)."""
    exigir_roles(user, "admin", "gerente")
    ov = await db.get(OrdenVenta, ov_id)
    if not ov:
        raise HTTPException(404, "No existe esa OV.")
    nueva = None
    if b.cuadrilla_id:
        nueva = await db.get(OVCuadrilla, b.cuadrilla_id)
        if not nueva or not nueva.activa:
            raise HTTPException(404, "Esa cuadrilla no existe o está desactivada.")
    grupo = [ov]
    if b.con_complementos:
        raiz = ov.complemento_de or ov.id
        grupo = list((await db.execute(select(OrdenVenta).where((OrdenVenta.id == raiz) | (OrdenVenta.complemento_de == raiz)))).scalars())
    equipo = await cq.miembros(db, nueva.id) if nueva else set()
    nombres = {c.id: c.nombre for c in (await db.execute(select(OVCuadrilla))).scalars()}
    cambiadas, quitados = [], []
    for o in grupo:
        if o.estatus in ("entregada_sap", "facturada", "cancelada"):
            continue
        antes = cq.prep_de(o)
        o.prep_cuadrilla_id = nueva.id if nueva and nueva.id != o.cuadrilla_id else None
        despues = cq.prep_de(o)
        a = (o.asig_prep or "").lower()
        eq = equipo if nueva else (await cq.miembros(db, o.cuadrilla_id) if o.cuadrilla_id else set())
        if a and eq and a not in eq:
            o.asig_prep = o.asig_prep_en = o.asig_prep_por = None
            quitados.append(f"{o.num_ov}: {a}")
        if antes != despues:
            db.add(OVBitacora(ov_id=o.id, por=user["sub"], accion="cuadrilla",
                              motivo=f"Se prepara en: {nombres.get(despues, 'sin cuadrilla')} (antes {nombres.get(antes, 'sin cuadrilla')})" + (f". {b.motivo}" if b.motivo else "")))
            cambiadas.append(o.num_ov)
    await db.commit()
    return {"ok": True, "cambiadas": cambiadas, "asignaciones_quitadas": quitados}
