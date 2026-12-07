"""Portal de consulta de OV.
- Vendedor: busca su OV por numero exacto y ve el tracking (sin listas, sin precios). No hay avisos que generar: consulta cuando quiere.
- Sucursal Raiker: confirma lo recibido por partida, adjunta evidencia y reporta diferencias; eso abre una incidencia para Refacciones.
"""
import io
import time
from collections import defaultdict, deque
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import (OrdenVenta, OVLinea, OVConfig, OVRecepcion, OVRecepcionLinea, OVRecepcionFoto,
                           OVIncidencia, OVIncComentario, PortalSucursal)
from services.permisos import acceso_modulo
from routers.seguimiento import armar_seguimiento

router = APIRouter()
get_user = acceso_modulo("portal_ov")

RECIBIBLES = ("preparada", "entregada_sap", "facturada")   # ya salio de Refacciones
_hits = defaultdict(deque)


def _limite(user, n=60):
    """Tope ligero por usuario (por minuto) para que nadie barra numeros de OV."""
    q = _hits[(user.get("sub") or "").lower()]
    ahora = time.time()
    while q and ahora - q[0] > 60:
        q.popleft()
    if len(q) >= n:
        raise HTTPException(429, "Demasiadas consultas seguidas. Espera un momento.")
    q.append(ahora)


def _iso(d):
    return d.isoformat() if d else None


# ---------- deteccion de OV Raiker ----------
async def patrones(db) -> List[str]:
    r = await db.get(OVConfig, "raiker_patrones")
    txt = (r.valor if r and r.valor is not None else "RAIKER")
    return [p.strip().upper() for p in txt.split(",") if p.strip()]


async def manual(db, ov_id) -> Optional[bool]:
    r = await db.get(OVConfig, "rk:" + ov_id)
    if not r or r.valor not in ("1", "0"):
        return None
    return r.valor == "1"


def _coincide(ov, pats) -> bool:
    campos = " ".join(str(x or "") for x in (ov.cliente, ov.destino, ov.destino_ciudad, ov.cliente_rfc)).upper()
    return any(p in campos for p in pats)


async def es_raiker(db, ov, pats=None) -> bool:
    m = await manual(db, ov.id)
    if m is not None:
        return m
    return _coincide(ov, pats if pats is not None else await patrones(db))


async def _alcance_sucursal(db, user):
    """Textos de destino que limitan al usuario sucursal; None = sin limite (ve toda OV Raiker)."""
    if user.get("rol") != "sucursal":
        return None
    r = await db.execute(select(PortalSucursal.patron).where(PortalSucursal.usuario == (user.get("sub") or "").lower()))
    p = [x.upper() for x in r.scalars().all() if x]
    return p or None


def _en_alcance(ov, alc) -> bool:
    if not alc:
        return True
    campos = " ".join(str(x or "") for x in (ov.destino, ov.destino_ciudad)).upper()
    return any(a in campos for a in alc)


async def _ov_por_num(db, num):
    num = (num or "").strip()
    if not num:
        raise HTTPException(400, "Escribe el numero de OV.")
    ov = await db.get(OrdenVenta, num)
    if not ov:
        r = await db.execute(select(OrdenVenta).where(OrdenVenta.num_ov == num))
        ov = r.scalars().first()
    if not ov:
        raise HTTPException(404, "No encontramos esa OV. Revisa el numero.")
    return ov


def _enviada(l) -> int:
    return int(l.empacada or l.surtida or 0)


async def _resumen_recepcion(db, ov):
    rec = (await db.execute(select(OVRecepcion).where(OVRecepcion.ov_id == ov.id))).scalars().first()
    if not rec:
        return None
    inc = (await db.execute(select(OVIncidencia).where(OVIncidencia.ov_id == ov.id).order_by(OVIncidencia.id.desc()))).scalars().first()
    return {"estado": rec.estado, "por": rec.recibido_por, "en": _iso(rec.recibido_en),
            "incidencia": ({"folio": inc.folio, "estado": inc.estado} if inc else None)}


# ---------- vendedor / consulta ----------
@router.get("/ov/{num}")
async def consultar(num: str, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    _limite(user)
    ov = await _ov_por_num(db, num)
    rk = await es_raiker(db, ov)
    if user.get("rol") == "sucursal" and not (rk and _en_alcance(ov, await _alcance_sucursal(db, user))):
        raise HTTPException(404, "No encontramos esa OV. Revisa el numero.")
    d = await armar_seguimiento(db, ov)
    d["num_ov"] = ov.num_ov
    d["raiker"] = rk
    d["recibible"] = rk and ov.estatus in RECIBIBLES
    d["recepcion"] = await _resumen_recepcion(db, ov) if rk else None
    return d


# ---------- sucursal Raiker ----------
def _solo_sucursal(user):
    if user.get("rol") not in ("sucursal", "admin"):
        raise HTTPException(403, "Solo la sucursal Raiker captura la recepcion.")


@router.get("/recepciones")
async def pendientes(db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    _solo_sucursal(user)
    pats = await patrones(db)
    alc = await _alcance_sucursal(db, user)
    ovs = (await db.execute(select(OrdenVenta).where(OrdenVenta.estatus.in_(RECIBIBLES)).order_by(OrdenVenta.estatus_desde.desc()).limit(400))).scalars().all()
    recs = {r.ov_id: r for r in (await db.execute(select(OVRecepcion))).scalars().all()}
    pend, hechas = [], []
    for ov in ovs:
        m = await manual(db, ov.id)
        rk = m if m is not None else _coincide(ov, pats)
        if not rk or not _en_alcance(ov, alc):
            continue
        base = {"num_ov": ov.num_ov, "cliente": ov.cliente, "destino": ov.destino, "estatus": ov.estatus, "desde": _iso(ov.estatus_desde)}
        rec = recs.get(ov.id)
        if rec:
            hechas.append({**base, "estado": rec.estado, "en": _iso(rec.recibido_en)})
        else:
            pend.append(base)
    hechas.sort(key=lambda x: x["en"] or "", reverse=True)
    return {"pendientes": pend, "recibidas": hechas[:30]}


async def _guardia(db, user, num):
    ov = await _ov_por_num(db, num)
    if not await es_raiker(db, ov) or not _en_alcance(ov, await _alcance_sucursal(db, user)):
        raise HTTPException(404, "No encontramos esa OV. Revisa el numero.")
    return ov


@router.get("/recepciones/{num}")
async def checklist(num: str, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    _solo_sucursal(user)
    ov = await _guardia(db, user, num)
    ls = (await db.execute(select(OVLinea).where(OVLinea.ov_id == ov.id).order_by(OVLinea.linea))).scalars().all()
    rec = (await db.execute(select(OVRecepcion).where(OVRecepcion.ov_id == ov.id))).scalars().first()
    previo, fotos = {}, []
    if rec:
        for rl in (await db.execute(select(OVRecepcionLinea).where(OVRecepcionLinea.recepcion_id == rec.id))).scalars():
            previo[rl.linea_id] = rl
        fr = await db.execute(select(OVRecepcionFoto.id, OVRecepcionFoto.linea_id, OVRecepcionFoto.nota, OVRecepcionFoto.subido_en)
                              .where(OVRecepcionFoto.recepcion_id == rec.id).order_by(OVRecepcionFoto.subido_en))
        fotos = [{"id": i, "linea_id": li, "nota": n or "", "en": _iso(e)} for i, li, n, e in fr.all()]
    partidas = []
    for l in ls:
        env = _enviada(l)
        if env <= 0:
            continue
        p = previo.get(l.id)
        partidas.append({"linea_id": l.id, "linea": l.linea, "codigo": l.codigo, "descripcion": l.descripcion, "enviada": env,
                         "recibida": p.recibida if p else None, "nota": (p.nota if p else "") or ""})
    return {"num_ov": ov.num_ov, "cliente": ov.cliente, "destino": ov.destino, "estatus": ov.estatus, "partidas": partidas, "fotos": fotos,
            "recepcion": ({"estado": rec.estado, "por": rec.recibido_por, "en": _iso(rec.recibido_en), "observaciones": rec.observaciones or ""} if rec else None),
            "incidencia": await _inc_de(db, ov.id)}


async def _inc_de(db, ov_id):
    i = (await db.execute(select(OVIncidencia).where(OVIncidencia.ov_id == ov_id).order_by(OVIncidencia.id.desc()))).scalars().first()
    return {"folio": i.folio, "estado": i.estado, "faltan": i.faltan_piezas, "sobran": i.sobran_piezas} if i else None


class LineaIn(BaseModel):
    linea_id: int
    recibida: int
    nota: Optional[str] = ""


class RecepcionIn(BaseModel):
    lineas: List[LineaIn]
    observaciones: Optional[str] = ""


@router.post("/recepciones/{num}")
async def confirmar(num: str, body: RecepcionIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    _solo_sucursal(user)
    ov = await _guardia(db, user, num)
    if ov.estatus not in RECIBIBLES:
        raise HTTPException(400, "Esta OV todavia no sale de Refacciones.")
    ls = {l.id: l for l in (await db.execute(select(OVLinea).where(OVLinea.ov_id == ov.id))).scalars().all()}
    enviadas = {i: _enviada(l) for i, l in ls.items() if _enviada(l) > 0}
    dado = {x.linea_id: x for x in body.lineas}
    faltan_cap = [ls[i].codigo for i in enviadas if i not in dado]
    if faltan_cap:
        raise HTTPException(400, "Falta indicar lo recibido de: " + ", ".join(str(c) for c in faltan_cap[:5]) + ("..." if len(faltan_cap) > 5 else ""))
    for i, x in dado.items():
        if i not in enviadas:
            raise HTTPException(400, "Partida invalida.")
        if x.recibida < 0 or x.recibida > 100000:
            raise HTTPException(400, "Cantidad recibida invalida.")
    yo = (user.get("sub") or "").lower()
    ahora = datetime.now()
    rec = (await db.execute(select(OVRecepcion).where(OVRecepcion.ov_id == ov.id))).scalars().first()
    inc = (await db.execute(select(OVIncidencia).where(OVIncidencia.ov_id == ov.id).order_by(OVIncidencia.id.desc()))).scalars().first()
    if rec and inc and inc.estado == "resuelta":
        raise HTTPException(400, "La incidencia de esta OV ya se resolvio; no se puede modificar la recepcion.")
    if not rec:
        rec = OVRecepcion(ov_id=ov.id, recibido_por=yo, recibido_en=ahora)
        db.add(rec)
        await db.flush()
    else:
        for rl in (await db.execute(select(OVRecepcionLinea).where(OVRecepcionLinea.recepcion_id == rec.id))).scalars().all():
            await db.delete(rl)
    faltan = sobran = 0
    for i, env in enviadas.items():
        x = dado[i]
        faltan += max(env - x.recibida, 0)
        sobran += max(x.recibida - env, 0)
        db.add(OVRecepcionLinea(recepcion_id=rec.id, linea_id=i, codigo=ls[i].codigo, descripcion=ls[i].descripcion,
                                enviada=env, recibida=x.recibida, nota=(x.nota or "")[:200]))
    dif = faltan > 0 or sobran > 0
    rec.estado = "con_diferencias" if dif else "completa"
    rec.actualizado_en = ahora
    rec.observaciones = (body.observaciones or "")[:1000]
    if dif:
        if not inc:
            inc = OVIncidencia(folio="TMP", ov_id=ov.id, recepcion_id=rec.id, estado="abierta", creada_por=yo)
            db.add(inc)
            await db.flush()
            inc.folio = "INC-%04d" % inc.id
        inc.recepcion_id = rec.id
        inc.faltan_piezas, inc.sobran_piezas = faltan, sobran
        if inc.estado == "resuelta":
            inc.estado = "abierta"
    elif inc and inc.estado != "resuelta":
        # la sucursal corrigio su captura y ya no hay diferencia
        inc.faltan_piezas = inc.sobran_piezas = 0
        inc.estado, inc.causa = "resuelta", "error_recepcion"
        inc.resuelta_en, inc.resuelta_por = ahora, yo
        inc.resolucion = "La sucursal corrigio su captura: recibio todo."
    await db.commit()
    return {"ok": True, "estado": rec.estado, "faltan": faltan, "sobran": sobran, "incidencia": await _inc_de(db, ov.id)}


@router.post("/recepciones/{num}/fotos")
async def subir_foto(num: str, archivo: UploadFile = File(...), linea_id: Optional[int] = Form(None), nota: str = Form(""),
                     db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    _solo_sucursal(user)
    ov = await _guardia(db, user, num)
    rec = (await db.execute(select(OVRecepcion).where(OVRecepcion.ov_id == ov.id))).scalars().first()
    if not rec:
        raise HTTPException(400, "Primero guarda la recepcion y luego adjunta la evidencia.")
    n = (await db.execute(select(func.count()).select_from(OVRecepcionFoto).where(OVRecepcionFoto.recepcion_id == rec.id))).scalar() or 0
    if n >= 20:
        raise HTTPException(400, "Maximo 20 fotos por recepcion.")
    datos = await archivo.read()
    if len(datos) > 15 * 1024 * 1024:
        raise HTTPException(400, "La foto pesa demasiado (maximo 15 MB).")
    from routers.ov import _procesar_foto
    grande, mini = _procesar_foto(datos)
    f = OVRecepcionFoto(recepcion_id=rec.id, linea_id=linea_id, nota=(nota or "")[:120], nombre=(archivo.filename or "foto.jpg")[:150],
                        tam=len(grande), subido_por=(user.get("sub") or "").lower(), contenido=grande, miniatura=mini)
    db.add(f)
    await db.commit()
    return {"ok": True, "id": f.id}


@router.get("/recepciones/{num}/fotos/{foto_id}")
async def ver_foto(num: str, foto_id: str, mini: bool = False, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    _solo_sucursal(user)
    ov = await _guardia(db, user, num)
    f = await db.get(OVRecepcionFoto, foto_id)
    rec = (await db.execute(select(OVRecepcion).where(OVRecepcion.ov_id == ov.id))).scalars().first()
    if not f or not rec or f.recepcion_id != rec.id:
        raise HTTPException(404, "Foto no encontrada.")
    return Response(content=(f.miniatura if mini and f.miniatura else f.contenido), media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


@router.delete("/recepciones/{num}/fotos/{foto_id}")
async def borrar_foto(num: str, foto_id: str, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    _solo_sucursal(user)
    ov = await _guardia(db, user, num)
    f = await db.get(OVRecepcionFoto, foto_id)
    rec = (await db.execute(select(OVRecepcion).where(OVRecepcion.ov_id == ov.id))).scalars().first()
    if not f or not rec or f.recepcion_id != rec.id:
        raise HTTPException(404, "Foto no encontrada.")
    await db.delete(f)
    await db.commit()
    return {"ok": True}
