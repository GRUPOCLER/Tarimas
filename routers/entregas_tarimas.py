"""Tarimas/cajas de una entrega: crear, asignar, quitar, dimensiones, cerrar, reapertura."""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Header

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select, func, delete

from sqlalchemy.exc import IntegrityError

from pydantic import BaseModel

from typing import Optional, List

from datetime import datetime

import io, re, time, uuid, json

from database import get_db

from models.models import Entrega, Producto, Tarima, DetalleTarima, SistemaEnum, EstatusEntrega, LogAcceso, SolicitudReimpresion, SolicitudCambioSistema, CatalogoItem

from services.auth import verificar_token

from services.comunes import require_roles as _require_roles

from services.comunes import iso as _iso

# ── DEPENDENCIA DE AUTH ──────────────────────────────────────
from services.permisos import acceso_modulo

from services.entregas_comun import (
    AsignarLoteIn,
    CerrarTarimaIn,
    CrearTarimaIn,
    DimensionesIn,
    SolicitarReaperturaIn,
    _gen_id_detalle,
    _gen_id_solicitud,
    _gen_id_tarima,
    get_current_user,
    require_roles,
)

router = APIRouter()

# ── CREAR TARIMA (vacia, opcionalmente fusionada) ───────────────
@router.post("/{id_entrega}/tarimas")
async def crear_tarima(
    id_entrega: str,
    body:       CrearTarimaIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")

    fusion_str = None
    if body.ids_entregas_fusionadas and len(body.ids_entregas_fusionadas) >= 2:
        otras = await db.execute(select(Entrega).where(Entrega.id_entrega.in_(body.ids_entregas_fusionadas)))
        entregas_fusion = list(otras.scalars())
        if len(entregas_fusion) != len(set(body.ids_entregas_fusionadas)):
            raise HTTPException(status_code=404, detail="Alguna entrega de la fusion no existe")
        clientes = set((e.nombre_cliente or "").strip() for e in entregas_fusion)
        if len(clientes) > 1:
            raise HTTPException(status_code=400, detail="Solo puedes fusionar entregas del mismo cliente")
        fusion_str = ",".join(body.ids_entregas_fusionadas)

    # Buscamos el numero mas alto ya usado (no solo contamos cuantas hay),
    # para que si alguna tarima se elimino en medio, nunca se repita un ID.
    existentes = await db.execute(select(Tarima.id_tarima).where(Tarima.id_entrega == id_entrega))
    numeros = []
    for (idt,) in existentes.all():
        m = re.search(r"-T(\d+)$", idt)
        if m:
            numeros.append(int(m.group(1)))
    idx = (max(numeros) + 1) if numeros else 1

    tipo = body.tipo_bulto if body.tipo_bulto in ("tarima", "caja") else "tarima"

    # Reintenta con el siguiente numero si por alguna razon (dos clics muy
    # rapidos, por ejemplo) el ID ya existe — nunca falla por esto.
    for intento in range(5):
        id_t = _gen_id_tarima(id_entrega, idx)
        db.add(Tarima(
            id_tarima=id_t, id_entrega=id_entrega, estatus="abierta",
            peso_palet_kg=body.peso_palet_kg or 0, tipo_bulto=tipo, ids_entregas_fusionadas=fusion_str
        ))
        try:
            await db.commit()
            return {"ok": True, "id_tarima": id_t, "numero_tarima": idx}
        except IntegrityError:
            await db.rollback()
            idx += 1
    raise HTTPException(status_code=500, detail="No se pudo generar un ID de tarima despues de varios intentos")

# ── ASIGNAR CANTIDADES DE PRODUCTOS A UNA TARIMA ──────────────
@router.post("/{id_entrega}/tarimas/{id_tarima}/asignar")
async def asignar_productos(
    id_entrega: str,
    id_tarima:  str,
    body:       AsignarLoteIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    t = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima, Tarima.id_entrega == id_entrega))
    tarima = t.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")
    if tarima.estatus == "cerrada":
        raise HTTPException(status_code=400, detail="La tarima esta cerrada")

    ids_permitidos = {id_entrega}
    if tarima.ids_entregas_fusionadas:
        ids_permitidos |= set(tarima.ids_entregas_fusionadas.split(","))

    errores = []
    asignados = 0
    prods_asig = {x.id_producto: x for x in (await db.execute(
        select(Producto).where(Producto.id_producto.in_([a.id_producto for a in body.asignaciones])))).scalars()} if body.asignaciones else {}
    for asig in body.asignaciones:
        if asig.cantidad <= 0:
            continue
        prod = prods_asig.get(asig.id_producto)
        if not prod or prod.id_entrega not in ids_permitidos:
            errores.append(f"Producto no encontrado: {asig.id_producto}")
            continue
        if asig.cantidad > prod.cantidad_pendiente:
            errores.append(f"[{prod.clave}]: solicitado {asig.cantidad}, disponible {prod.cantidad_pendiente}")
            continue

        db.add(DetalleTarima(
            id_detalle=_gen_id_detalle(id_tarima), id_tarima=id_tarima, id_producto=prod.id_producto,
            clave=prod.clave, descripcion=prod.descripcion, cantidad_asignada=asig.cantidad, unidad=prod.unidad
        ))
        prod.cantidad_asignada  += asig.cantidad
        prod.cantidad_pendiente -= asig.cantidad
        asignados += 1

    if errores and asignados == 0:
        raise HTTPException(status_code=400, detail="; ".join(errores))

    await db.commit()
    return {"ok": True, "asignados": asignados, "advertencias": errores or None}

# ── QUITAR UNA ASIGNACION (devuelve stock al pendiente) ───────
@router.delete("/{id_entrega}/detalle/{id_detalle}")
async def quitar_detalle(
    id_entrega: str,
    id_detalle: str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    d = await db.execute(select(DetalleTarima).where(DetalleTarima.id_detalle == id_detalle))
    det = d.scalar_one_or_none()
    if not det:
        raise HTTPException(status_code=404, detail="Registro no encontrado")

    t = await db.execute(select(Tarima).where(Tarima.id_tarima == det.id_tarima))
    tarima = t.scalar_one_or_none()
    if tarima and tarima.estatus == "cerrada":
        raise HTTPException(status_code=400, detail="No se puede modificar una tarima cerrada")

    pr = await db.execute(select(Producto).where(Producto.id_producto == det.id_producto))
    prod = pr.scalar_one_or_none()
    if prod:
        prod.cantidad_asignada  = max(0, prod.cantidad_asignada - det.cantidad_asignada)
        prod.cantidad_pendiente = prod.cantidad_pendiente + det.cantidad_asignada

    await db.delete(det)
    await db.commit()
    return {"ok": True}

# ── ACTUALIZAR DIMENSIONES DE TARIMA ──────────────────────────
@router.patch("/{id_entrega}/tarimas/{id_tarima}/dimensiones")
async def actualizar_dimensiones(
    id_entrega: str,
    id_tarima:  str,
    body:       DimensionesIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima, Tarima.id_entrega == id_entrega))
    tarima = result.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")
    tarima.largo_cm = body.largo_cm
    tarima.ancho_cm = body.ancho_cm
    tarima.alto_cm  = body.alto_cm
    await db.commit()
    return {"ok": True}

# ── ELIMINAR TARIMA (devuelve todas sus cantidades) ────────────
@router.delete("/{id_entrega}/tarimas/{id_tarima}")
async def eliminar_tarima(
    id_entrega: str,
    id_tarima:  str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima, Tarima.id_entrega == id_entrega))
    tarima = result.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")

    detalles = await db.execute(select(DetalleTarima).where(DetalleTarima.id_tarima == id_tarima))
    dets = list(detalles.scalars())
    prods = {x.id_producto: x for x in (await db.execute(
        select(Producto).where(Producto.id_producto.in_([d.id_producto for d in dets])))).scalars()} if dets else {}
    for det in dets:
        prod = prods.get(det.id_producto)
        if prod:
            prod.cantidad_asignada  = max(0, prod.cantidad_asignada - det.cantidad_asignada)
            prod.cantidad_pendiente = prod.cantidad_pendiente + det.cantidad_asignada

    await db.delete(tarima)
    await db.commit()
    return {"ok": True}

# ── CERRAR TARIMA ─────────────────────────────────────────────
@router.post("/{id_entrega}/tarimas/{id_tarima}/cerrar")
async def cerrar_tarima(
    id_entrega: str,
    id_tarima:  str,
    body:       CerrarTarimaIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima))
    tarima = result.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")
    tarima.estatus      = "cerrada"
    tarima.fecha_cierre = datetime.utcnow()
    if body.categoria:
        tarima.comentario = body.categoria + (f" — {body.notas}" if body.notas else "")
    if body.largo_cm: tarima.largo_cm = body.largo_cm
    if body.ancho_cm: tarima.ancho_cm = body.ancho_cm
    if body.alto_cm:  tarima.alto_cm  = body.alto_cm
    tarima.cerrado_por = user["sub"]
    await db.commit()
    return {"ok": True}

@router.post("/{id_entrega}/tarimas/{id_tarima}/solicitar-reapertura")
async def solicitar_reapertura_tarima(
    id_entrega: str,
    id_tarima:  str,
    body:       SolicitarReaperturaIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    if not body.motivo or not body.motivo.strip():
        raise HTTPException(status_code=400, detail="Debes indicar el motivo de la reapertura")

    result = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima, Tarima.id_entrega == id_entrega))
    tarima = result.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")
    if tarima.estatus != "cerrada":
        raise HTTPException(status_code=400, detail="Esta tarima/caja no esta cerrada")

    ent_r = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = ent_r.scalar_one_or_none()

    # Admin/Gerente pueden reabrir directo (ya tienen el permiso via el
    # endpoint /reabrir de abajo); un Operador queda pendiente de aprobacion.
    if user.get("rol") in ("admin", "gerente"):
        tarima.estatus = "abierta"
        tarima.fecha_cierre = None
        db.add(SolicitudReimpresion(
            id=_gen_id_solicitud(), tipo="REAPERTURA", id_entrega=id_entrega, referencia=id_tarima,
            num_entrega=entrega.num_entrega if entrega else id_entrega,
            motivo=body.motivo.strip(), solicitado_por=user["sub"],
            estatus="aprobada", autorizado_por=user["sub"], fecha_resolucion=datetime.utcnow()
        ))
        await db.commit()
        return {"ok": True, "abierta_directo": True}

    db.add(SolicitudReimpresion(
        id=_gen_id_solicitud(), tipo="REAPERTURA", id_entrega=id_entrega, referencia=id_tarima,
        num_entrega=entrega.num_entrega if entrega else id_entrega,
        motivo=body.motivo.strip(), solicitado_por=user["sub"], estatus="pendiente"
    ))
    await db.commit()
    return {"ok": True, "abierta_directo": False}

@router.post("/{id_entrega}/tarimas/{id_tarima}/reabrir")
async def reabrir_tarima(
    id_entrega: str,
    id_tarima:  str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(require_roles("admin", "gerente"))
):
    result = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima, Tarima.id_entrega == id_entrega))
    tarima = result.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")
    tarima.estatus      = "abierta"
    tarima.fecha_cierre = None
    await db.commit()
    return {"ok": True}
