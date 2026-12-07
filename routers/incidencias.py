"""Incidencias de recepcion (malos surtidos): Refacciones compara lo pedido/surtido/empacado contra lo que la sucursal dice haber recibido."""
from datetime import datetime
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import (OrdenVenta, OVLinea, OVConfig, OVEscaneo, OVRecepcion, OVRecepcionLinea, OVRecepcionFoto,
                           OVIncidencia, OVIncComentario, PortalSucursal)
from services.permisos import acceso_modulo
from services.comunes import iso as _iso, exigir_roles
from routers import portal_ov as po

router = APIRouter()
get_user = acceso_modulo("refacciones")
JEFES = ("admin", "gerente")
CAUSAS = {"mal_surtido": "Mal surtido", "faltante_origen": "Faltante de origen", "error_recepcion": "Error de recepcion",
          "dano_transporte": "Dano en transporte", "otra": "Otra"}
ESTADOS = ("abierta", "en_revision", "resuelta")


def _ser(i, ov=None):
    return {"id": i.id, "folio": i.folio, "num_ov": i.ov_id, "estado": i.estado, "causa": i.causa, "causa_txt": CAUSAS.get(i.causa or "", ""),
            "faltan": i.faltan_piezas or 0, "sobran": i.sobran_piezas or 0, "creada_en": _iso(i.creada_en), "creada_por": i.creada_por,
            "resuelta_en": _iso(i.resuelta_en), "resuelta_por": i.resuelta_por, "resolucion": i.resolucion or "",
            "cliente": ov.cliente if ov else None, "destino": ov.destino if ov else None}


@router.get("")
async def listar(estado: Optional[str] = None, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    q = select(OVIncidencia, OrdenVenta).join(OrdenVenta, OrdenVenta.id == OVIncidencia.ov_id).order_by(OVIncidencia.id.desc()).limit(300)
    if estado in ESTADOS:
        q = q.where(OVIncidencia.estado == estado)
    return [_ser(i, ov) for i, ov in (await db.execute(q)).all()]


@router.get("/resumen")
async def resumen(db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    """Cuantas incidencias hay por causa y quien surtio/preparo las OV con mal surtido (para medir y corregir)."""
    filas = (await db.execute(select(OVIncidencia, OrdenVenta).join(OrdenVenta, OrdenVenta.id == OVIncidencia.ov_id))).all()
    por_causa, por_surt, por_prep = {}, {}, {}
    abiertas = 0
    for i, ov in filas:
        if i.estado != "resuelta":
            abiertas += 1
        c = i.causa or "sin_clasificar"
        por_causa[c] = por_causa.get(c, 0) + 1
        if i.causa == "mal_surtido":
            if ov.asig_surtido:
                por_surt[ov.asig_surtido] = por_surt.get(ov.asig_surtido, 0) + 1
            if ov.asig_prep:
                por_prep[ov.asig_prep] = por_prep.get(ov.asig_prep, 0) + 1
    ordenar = lambda d: sorted(({"usuario": k, "incidencias": v} for k, v in d.items()), key=lambda x: -x["incidencias"])
    return {"total": len(filas), "abiertas": abiertas,
            "por_causa": [{"causa": k, "texto": CAUSAS.get(k, "Sin clasificar"), "cantidad": v} for k, v in sorted(por_causa.items(), key=lambda x: -x[1])],
            "mal_surtido_por_surtidor": ordenar(por_surt), "mal_surtido_por_preparador": ordenar(por_prep)}


# ---- configuracion de la deteccion Raiker y sucursales (antes de /{id} para no chocar) ----
class RaikerIn(BaseModel):
    patrones: Optional[str] = None
    sucursales: Optional[List[dict]] = None   # [{usuario, patron}]


@router.get("/config")
async def config(db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    exigir_roles(user, *JEFES)
    suc = (await db.execute(select(PortalSucursal).order_by(PortalSucursal.usuario))).scalars().all()
    return {"patrones": ", ".join(await po.patrones(db)), "sucursales": [{"usuario": s.usuario, "patron": s.patron} for s in suc]}


@router.put("/config")
async def guardar_config(body: RaikerIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    if user.get("rol") != "admin":
        raise HTTPException(403, "Solo un administrador cambia esto.")
    if body.patrones is not None:
        r = await db.get(OVConfig, "raiker_patrones")
        v = body.patrones.strip()[:200]
        if r:
            r.valor = v
        else:
            db.add(OVConfig(clave="raiker_patrones", valor=v))
    if body.sucursales is not None:
        await db.execute(delete(PortalSucursal))
        for s in body.sucursales:
            u, p = (s.get("usuario") or "").strip().lower(), (s.get("patron") or "").strip()
            if u and p:
                db.add(PortalSucursal(usuario=u, patron=p[:120]))
    await db.commit()
    return {"ok": True}


class MarcaIn(BaseModel):
    raiker: Optional[bool] = None   # None = volver a la deteccion automatica


@router.put("/raiker/{num}")
async def marcar_raiker(num: str, body: MarcaIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    exigir_roles(user, *JEFES)
    ov = await po._ov_por_num(db, num)
    r = await db.get(OVConfig, "rk:" + ov.id)
    if body.raiker is None:
        if r:
            await db.delete(r)
    elif r:
        r.valor = "1" if body.raiker else "0"
    else:
        db.add(OVConfig(clave="rk:" + ov.id, valor="1" if body.raiker else "0"))
    await db.commit()
    return {"ok": True, "raiker": await po.es_raiker(db, ov)}


@router.get("/de-ov/{num}")
async def de_ov(num: str, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    """Chip en el detalle de la OV: si es Raiker, si ya se recibio y la incidencia ligada."""
    ov = await po._ov_por_num(db, num)
    rk = await po.es_raiker(db, ov)
    m = await po.manual(db, ov.id)
    return {"raiker": rk, "manual": m is not None, "recepcion": await po._resumen_recepcion(db, ov) if rk else None}


@router.get("/{inc_id}")
async def detalle(inc_id: int, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    i = await db.get(OVIncidencia, inc_id)
    if not i:
        raise HTTPException(404, "Incidencia no encontrada.")
    ov = await db.get(OrdenVenta, i.ov_id)
    ls = (await db.execute(select(OVLinea).where(OVLinea.ov_id == ov.id).order_by(OVLinea.linea))).scalars().all()
    rec = await db.get(OVRecepcion, i.recepcion_id) if i.recepcion_id else None
    rl = {}
    fotos = []
    if rec:
        rl = {x.linea_id: x for x in (await db.execute(select(OVRecepcionLinea).where(OVRecepcionLinea.recepcion_id == rec.id))).scalars()}
        fr = await db.execute(select(OVRecepcionFoto.id, OVRecepcionFoto.linea_id, OVRecepcionFoto.nota, OVRecepcionFoto.subido_en, OVRecepcionFoto.subido_por)
                              .where(OVRecepcionFoto.recepcion_id == rec.id).order_by(OVRecepcionFoto.subido_en))
        fotos = [{"id": a, "linea_id": b, "nota": c or "", "en": _iso(d), "por": e} for a, b, c, d, e in fr.all()]
    # quien escaneo cada partida en surtido/preparacion (para ubicar el origen del error)
    esc = {}
    for lid, et, us, cant in (await db.execute(select(OVEscaneo.linea_id, OVEscaneo.etapa, OVEscaneo.usuario, OVEscaneo.cantidad).where(OVEscaneo.ov_id == ov.id))).all():
        d = esc.setdefault(lid, {})
        d.setdefault(et, set()).add(us)
    comp = []
    for l in ls:
        x = rl.get(l.id)
        if not x and not (l.empacada or l.surtida):
            continue
        env = int(l.empacada or l.surtida or 0)
        rec_q = x.recibida if x else None
        e = esc.get(l.id, {})
        comp.append({"linea_id": l.id, "linea": l.linea, "codigo": l.codigo, "descripcion": l.descripcion, "pedida": l.cantidad, "surtida": l.surtida,
                     "empacada": l.empacada, "entrega_sap": l.entrega_cantidad, "recibida": rec_q, "nota": (x.nota if x else "") or "",
                     "diferencia": (rec_q - env) if rec_q is not None else None,
                     "surtio": sorted(e.get("surtido", [])), "preparo": sorted(e.get("preparacion", []))})
    coms = (await db.execute(select(OVIncComentario).where(OVIncComentario.incidencia_id == i.id).order_by(OVIncComentario.id))).scalars().all()
    return {**_ser(i, ov), "estatus_ov": ov.estatus, "recibido_por": rec.recibido_por if rec else None, "recibido_en": _iso(rec.recibido_en) if rec else None,
            "observaciones": (rec.observaciones if rec else "") or "", "asig_surtido": ov.asig_surtido, "asig_prep": ov.asig_prep,
            "entrega_folio": ov.entrega_folio, "partidas": comp, "fotos": fotos,
            "comentarios": [{"id": c.id, "en": _iso(c.en), "por": c.por, "texto": c.texto} for c in coms]}


@router.get("/{inc_id}/fotos/{foto_id}")
async def foto(inc_id: int, foto_id: str, mini: bool = False, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    i = await db.get(OVIncidencia, inc_id)
    f = await db.get(OVRecepcionFoto, foto_id)
    if not i or not f or f.recepcion_id != i.recepcion_id:
        raise HTTPException(404, "Foto no encontrada.")
    return Response(content=(f.miniatura if mini and f.miniatura else f.contenido), media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=3600"})


class ComIn(BaseModel):
    texto: str


@router.post("/{inc_id}/comentarios")
async def comentar(inc_id: int, body: ComIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    exigir_roles(user, *JEFES, "operador")
    i = await db.get(OVIncidencia, inc_id)
    if not i:
        raise HTTPException(404, "Incidencia no encontrada.")
    t = (body.texto or "").strip()
    if not t:
        raise HTTPException(400, "Escribe el comentario.")
    db.add(OVIncComentario(incidencia_id=i.id, por=(user.get("sub") or "").lower(), texto=t[:1000]))
    await db.commit()
    return {"ok": True}


class EstadoIn(BaseModel):
    estado: str
    causa: Optional[str] = None
    resolucion: Optional[str] = ""


@router.put("/{inc_id}")
async def cambiar(inc_id: int, body: EstadoIn, db: AsyncSession = Depends(get_db), user: dict = Depends(get_user)):
    exigir_roles(user, *JEFES)
    i = await db.get(OVIncidencia, inc_id)
    if not i:
        raise HTTPException(404, "Incidencia no encontrada.")
    if body.estado not in ESTADOS:
        raise HTTPException(400, "Estado invalido.")
    if body.causa and body.causa not in CAUSAS:
        raise HTTPException(400, "Causa invalida.")
    if body.estado == "resuelta" and not (body.causa or i.causa):
        raise HTTPException(400, "Para resolver indica la causa (mal surtido, faltante de origen, etc.).")
    if body.causa:
        i.causa = body.causa
    i.estado = body.estado
    yo = (user.get("sub") or "").lower()
    if body.estado == "resuelta":
        i.resuelta_en, i.resuelta_por, i.resolucion = datetime.now(), yo, (body.resolucion or "")[:1000]
    else:
        i.resuelta_en = i.resuelta_por = None
    await db.commit()
    return {"ok": True}
