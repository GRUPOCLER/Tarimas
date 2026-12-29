"""Ajustes al plan de demanda: se proponen (gerente, director, planeacion o el asistente) y se aprueban (planeacion o director)."""
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import Ajuste, Usuario
from forecast.auth import propone, aprueba, lectura, bitacora, puede_canal, canales_de
from forecast.services import forecast

router = APIRouter()

# Catalogo de motivos: permite medir que tipo de ajuste mejora o empeora el forecast. El texto libre queda como detalle.
CATEGORIAS = [
    ("promocion", "Promoción o campaña"), ("licitacion", "Licitación o proyecto"), ("cliente", "Cliente nuevo o pérdida de cliente"),
    ("falta_stock", "Venta perdida por falta de stock"), ("temporada", "Temporada o clima"), ("precio", "Cambio de precio o de política comercial"),
    ("ciclo_vida", "Producto nuevo, sustituido o descontinuado"), ("dato_atipico", "Corrección de dato atípico del histórico"),
    ("acuerdo_canal", "Acuerdo con el gerente del canal"), ("otro", "Otro (explicar en el detalle)"),
]
NOMBRE_CATEGORIA = dict(CATEGORIAS)


@router.get("/categorias")
async def categorias(u: Usuario = Depends(lectura)):
    return [{"clave": k, "nombre": n} for k, n in CATEGORIAS]


def ser(a: Ajuste) -> dict:
    return {"id": a.id, "sku": a.sku, "canal": a.canal, "periodo": a.periodo, "cantidad_base": a.cantidad_base, "cantidad": a.cantidad,
            "motivo": a.motivo, "categoria": a.categoria, "categoria_nombre": NOMBRE_CATEGORIA.get(a.categoria, "Sin clasificar"), "referencia": a.referencia, "origen": a.origen, "estado": a.estado, "creado_por": a.creado_por,
            "creado_en": a.creado_en.isoformat() if a.creado_en else None, "resuelto_por": a.resuelto_por, "nota_resolucion": a.nota_resolucion}


async def crear(db: AsyncSession, u: Usuario, body: dict, origen: str = "humano") -> dict:
    sku, canal, periodo = str(body.get("sku", "")).strip().upper(), str(body.get("canal", "")).strip(), str(body.get("periodo", "")).strip()
    motivo = str(body.get("motivo", "")).strip()
    try:
        cantidad = float(body.get("cantidad"))
    except (TypeError, ValueError):
        raise HTTPException(400, "La cantidad debe ser un número.")
    if not sku or not canal or len(periodo) != 7 or cantidad < 0:
        raise HTTPException(400, "SKU, canal, periodo (AAAA-MM) y cantidad mayor o igual a cero son obligatorios.")
    categoria = str(body.get("categoria") or "").strip()
    if origen == "ia" and categoria not in NOMBRE_CATEGORIA:
        categoria = "otro"
    if categoria not in NOMBRE_CATEGORIA:
        raise HTTPException(400, "Elige el tipo de motivo del ajuste.")
    if len(motivo) < (10 if categoria == "otro" else 5):
        raise HTTPException(400, "Todo ajuste necesita el detalle de lo acordado en la reunión" + (" (con «Otro» explícalo en al menos 10 caracteres)." if categoria == "otro" else "."))
    if not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    p = await forecast.plan(db, sku=sku, canal=canal, desde=periodo, hasta=periodo)
    if not p["filas"]:
        raise HTTPException(400, f"No hay forecast vigente para {sku} en {canal} ({periodo}).")
    a = Ajuste(sku=sku, canal=canal, periodo=periodo, cantidad_base=p["filas"][0]["plan"], cantidad=cantidad, motivo=motivo, categoria=categoria,
               referencia=str(body.get("referencia") or "")[:200], origen=origen, estado="borrador", creado_por=u.usuario)
    db.add(a)
    await db.commit()
    await bitacora(db, u.usuario, "ajuste_propuesto", f"{origen} {sku}/{canal}/{periodo}: {a.cantidad_base} -> {cantidad}. {motivo}"[:500])
    return ser(a)


@router.post("")
async def proponer(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(propone)):
    return await crear(db, u, body)


@router.get("")
async def listar(estado: str = "borrador", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    q = select(Ajuste)
    if estado:
        q = q.where(Ajuste.estado == estado)
    permitidos = canales_de(u)
    if permitidos is not None:
        q = q.where(Ajuste.canal.in_(list(permitidos)))
    return [ser(a) for a in (await db.execute(q.order_by(Ajuste.id.desc()).limit(500))).scalars()]


@router.post("/{aid}/resolver")
async def resolver(aid: int, body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(aprueba)):
    a = (await db.execute(select(Ajuste).where(Ajuste.id == aid))).scalar_one_or_none()
    if not a or a.estado != "borrador":
        raise HTTPException(404, "Ajuste no encontrado o ya resuelto.")
    if not puede_canal(u, a.canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    decision = body.get("decision")
    if decision not in ("aprobado", "rechazado"):
        raise HTTPException(400, "La decisión debe ser aprobado o rechazado.")
    if a.origen == "ia" and a.creado_por == u.usuario and decision == "aprobado" and u.rol not in ("planeacion", "admin"):
        raise HTTPException(403, "Un ajuste propuesto por el asistente a tu nombre debe aprobarlo Planeación.")
    nota = str(body.get("nota") or "").strip()
    if decision == "aprobado" and a.creado_por == u.usuario:   # segregacion de funciones: quien propone no aprueba su propio ajuste
        if u.rol != "admin" or len(nota) < 10:
            raise HTTPException(403, "Un ajuste lo aprueba otra persona (Planeación o Dirección). Solo el administrador puede aprobar el suyo, y debe dejar una nota de al menos 10 caracteres.")
    a.estado, a.resuelto_por, a.resuelto_en = decision, u.usuario, datetime.utcnow()
    a.nota_resolucion = nota[:300]
    await db.commit()
    await bitacora(db, u.usuario, "ajuste_" + decision, f"#{a.id} {a.sku}/{a.canal}/{a.periodo} -> {a.cantidad}")
    return ser(a)
