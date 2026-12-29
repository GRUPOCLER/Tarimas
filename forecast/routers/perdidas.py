"""Backorders y ventas perdidas por falta de stock. Captura individual o masiva y cierre semanal por el responsable."""
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import Response
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import VentaPerdida, CierreSemana, Canal, Usuario
from forecast.auth import captura, lectura, bitacora, canales_de, puede_canal
from forecast.services.util import fecha, periodo, semana_iso, hoy, leer_hojas, excel, num, norm

router = APIRouter()
TIPOS = ("backorder", "perdida")
MOTIVOS = ("sin_stock", "apartado_otro_canal", "llegada_lejana", "otro")
COLS = ["FECHA", "CANAL", "VENDEDOR", "CLIENTE", "SKU", "CANTIDAD", "TIPO", "MOTIVO", "SKU_SUSTITUTO", "COMENTARIO"]


def ser(v: VentaPerdida) -> dict:
    return {"id": v.id, "fecha": v.fecha.isoformat(), "canal": v.canal, "vendedor": v.vendedor, "cliente": v.cliente, "sku": v.sku,
            "cantidad": v.cantidad, "tipo": v.tipo, "motivo": v.motivo, "sku_sustituto": v.sku_sustituto, "comentario": v.comentario,
            "estado": v.estado, "capturado_por": v.capturado_por}


def _validar(f: dict, canales: dict) -> tuple:
    fe = fecha(f.get("fecha"))
    canal = canales.get(norm(f.get("canal")))
    sku = norm(f.get("sku"))
    tipo, motivo = str(f.get("tipo") or "").strip().lower(), str(f.get("motivo") or "").strip().lower()
    try:
        cant = num(f.get("cantidad"))
    except ValueError:
        cant = None
    if not fe or fe > hoy():
        return None, "fecha inválida o futura"
    if not canal:
        return None, f"canal no registrado: {f.get('canal')}"
    if not sku or not cant or cant <= 0:
        return None, "SKU y cantidad mayor a cero son obligatorios"
    if tipo not in TIPOS:
        return None, "tipo debe ser backorder o perdida"
    if motivo not in MOTIVOS:
        return None, "motivo debe ser " + ", ".join(MOTIVOS)
    return {"fecha": fe, "periodo": periodo(fe), "canal": canal, "vendedor": str(f.get("vendedor") or "")[:150], "cliente": str(f.get("cliente") or "")[:200],
            "sku": sku, "cantidad": cant, "tipo": tipo, "motivo": motivo, "sku_sustituto": norm(f.get("sku_sustituto"))[:80] or None,
            "comentario": str(f.get("comentario") or "")[:2000]}, None


async def _canales(db):
    return {norm(c.nombre): c.nombre for c in (await db.execute(select(Canal))).scalars()}


@router.post("")
async def capturar(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(captura)):
    reg, err = _validar(body, await _canales(db))
    if err:
        raise HTTPException(400, err.capitalize() + ".")
    if not puede_canal(u, reg["canal"]):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    v = VentaPerdida(**reg, capturado_por=u.usuario)
    db.add(v)
    await db.commit()
    return ser(v)


@router.get("")
async def listar(desde: str = "", tipo: str = "", estado: str = "", sku: str = "", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    q = select(VentaPerdida)
    fd = fecha(desde) or (hoy() - timedelta(days=90))
    q = q.where(VentaPerdida.fecha >= fd)
    if tipo:
        q = q.where(VentaPerdida.tipo == tipo)
    if estado:
        q = q.where(VentaPerdida.estado == estado)
    if sku:
        q = q.where(VentaPerdida.sku == sku.strip().upper())
    permitidos = canales_de(u)
    if permitidos is not None:
        q = q.where(VentaPerdida.canal.in_(list(permitidos)))
    return [ser(v) for v in (await db.execute(q.order_by(VentaPerdida.fecha.desc(), VentaPerdida.id.desc()).limit(1000))).scalars()]


@router.patch("/{vid}")
async def cambiar_estado(vid: int, body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(captura)):
    v = (await db.execute(select(VentaPerdida).where(VentaPerdida.id == vid))).scalar_one_or_none()
    if not v or not puede_canal(u, v.canal):
        raise HTTPException(404, "Registro no encontrado.")
    if body.get("estado") not in ("abierto", "surtido", "cerrado"):
        raise HTTPException(400, "Estado inválido.")
    v.estado = body["estado"]
    await db.commit()
    return ser(v)


@router.get("/plantilla")
async def plantilla(u: Usuario = Depends(lectura)):
    datos = excel({"VENTAS_PERDIDAS": (COLS, [["2026-12-07", "Mayoreo", "Juan Pérez", "Agro del Norte", "ABC-123", 5, "perdida", "sin_stock", "", "El cliente compró con la competencia"]])})
    return Response(datos, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="plantilla_ventas_perdidas.xlsx"'})


@router.post("/cargar")
async def cargar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: Usuario = Depends(captura)):
    hojas = leer_hojas(archivo.filename or "", await archivo.read())
    filas = next(iter(hojas.values()), [])
    if not filas:
        raise HTTPException(400, "El archivo está vacío.")
    canales, regs, errores = await _canales(db), [], []
    for i, f in enumerate(filas, start=2):
        reg, err = _validar({k.lower(): v for k, v in f.items()}, canales)
        if err:
            errores.append(f"Fila {i}: {err}.")
        elif not puede_canal(u, reg["canal"]):
            errores.append(f"Fila {i}: no tienes acceso al canal {reg['canal']}.")
        else:
            regs.append(reg)
    if errores:
        raise HTTPException(400, {"mensaje": "El archivo tiene errores. No se guardó nada.", "errores": errores[:50]})
    for r in regs:
        db.add(VentaPerdida(**r, capturado_por=u.usuario))
    await db.commit()
    await bitacora(db, u.usuario, "ventas_perdidas_carga", f"{len(regs)} registros")
    return {"guardados": len(regs)}


@router.get("/semanas")
async def semanas(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Ultimas 8 semanas: cuantos registros y si el responsable ya la cerro."""
    cierres = {c.semana: c for c in (await db.execute(select(CierreSemana))).scalars()}
    out = []
    for k in range(1, 9):
        d = hoy() - timedelta(weeks=k)
        s = semana_iso(d)
        ini = d - timedelta(days=d.weekday())
        n = (await db.execute(select(func.count()).select_from(VentaPerdida).where(VentaPerdida.fecha >= ini, VentaPerdida.fecha <= ini + timedelta(days=6)))).scalar()
        c = cierres.get(s)
        out.append({"semana": s, "inicio": ini.isoformat(), "registros": n, "cerrada": bool(c), "cerrado_por": c.cerrado_por if c else None})
    return out


@router.post("/semanas/{semana}/cerrar")
async def cerrar_semana(semana: str, db: AsyncSession = Depends(get_db), u: Usuario = Depends(captura)):
    if len(semana) != 8 or semana[4:6] != "-W":
        raise HTTPException(400, "Semana inválida (formato AAAA-Www).")
    if semana >= semana_iso(hoy()):
        raise HTTPException(400, "Solo se pueden cerrar semanas que ya terminaron.")
    if not (await db.execute(select(CierreSemana).where(CierreSemana.semana == semana))).scalar_one_or_none():
        db.add(CierreSemana(semana=semana, cerrado_por=u.usuario))
        await db.commit()
        await bitacora(db, u.usuario, "cierre_semana_vp", semana)
    return {"ok": True}
