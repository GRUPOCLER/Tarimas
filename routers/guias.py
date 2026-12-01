"""Guias de paqueteria. La hoja de Google las manda aqui con un Apps Script (token en GUIAS_TOKEN).
Solo se LEE de la hoja: nada de esto escribe en Odoo ni en SAP."""
import hmac
import os
import re
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import GuiaEnvio

router = APIRouter()
MAX_FILAS = 1000


def norm(v) -> str:
    """Clave comparable: mayusculas, sin espacios; numericas sin ceros a la izquierda ni decimales."""
    s = re.sub(r"\s+", "", str(v or "")).upper()
    if re.fullmatch(r"\d+(\.0+)?", s):
        s = str(int(float(s)))
    return s[:40]


def _txt(v, n):
    s = str(v).strip() if v is not None else ""
    return s[:n] or None


def _int(v) -> Optional[int]:
    try:
        return int(float(str(v).replace(",", "").strip()))
    except Exception:
        return None


def _fila(r: dict, hoja: str) -> Optional[dict]:
    guia = _txt(r.get("guia"), 80)
    orden, factura, entrega = _txt(r.get("orden"), 40), _txt(r.get("factura"), 40), _txt(r.get("entrega"), 40)
    if not guia or not (orden or factura or entrega):
        return None
    on, fn, en = norm(orden), norm(factura), norm(entrega)
    return {
        "llave": f"{on or fn or en}|{norm(guia)}"[:120],  # OV + guia: si luego se captura la factura, actualiza la misma fila
        "orden": orden, "orden_n": on or None, "factura": factura, "factura_n": fn or None,
        "entrega": entrega, "entrega_n": en or None,
        "paqueteria": _txt(r.get("paqueteria"), 60), "guia": guia, "bultos": _int(r.get("bultos")),
        "origen": _txt(r.get("origen"), 40), "cp": _txt(r.get("cp"), 12), "municipio": _txt(r.get("municipio"), 120),
        "estado": _txt(r.get("estado"), 80), "cliente": _txt(r.get("cliente"), 200), "vendedor": _txt(r.get("vendedor"), 120),
        "fecha_envio": _txt(r.get("fecha_envio"), 30), "hoja": _txt(hoja, 40),
    }


def _revisar_token(token: Optional[str]):
    esperado = os.getenv("GUIAS_TOKEN", "")
    if not esperado:
        raise HTTPException(503, "GUIAS_TOKEN no está configurado en el servidor.")
    if not token or not hmac.compare_digest(token.encode(), esperado.encode()):
        raise HTTPException(401, "Token inválido.")


@router.post("/ingesta")
async def ingesta(body: dict, x_token: Optional[str] = Header(None), db: AsyncSession = Depends(get_db)):
    """Recibe {"hoja": "...", "filas": [{orden, factura, entrega, paqueteria, guia, bultos, origen, cp, municipio, estado,
    cliente, vendedor, fecha_envio}]}. Inserta o actualiza por llave; reenviar filas no duplica."""
    _revisar_token(x_token)
    filas = body.get("filas") or []
    if not isinstance(filas, list) or len(filas) > MAX_FILAS:
        raise HTTPException(400, f"Manda entre 1 y {MAX_FILAS} filas por llamada.")
    hoja = body.get("hoja") or ""
    buenas, omitidas, vistos = [], 0, set()
    for r in filas:
        f = _fila(r, hoja) if isinstance(r, dict) else None
        if not f:
            omitidas += 1
        elif f["llave"] in vistos:
            omitidas += 1
        else:
            vistos.add(f["llave"])
            buenas.append(f)
    if buenas:
        ahora = datetime.utcnow()
        for f in buenas:
            f["actualizada_en"] = ahora
        st = pg_insert(GuiaEnvio).values(buenas)
        cols = {c: getattr(st.excluded, c) for c in buenas[0] if c != "llave"}
        await db.execute(st.on_conflict_do_update(index_elements=["llave"], set_=cols))
        await db.commit()
    return {"ok": True, "recibidas": len(filas), "guardadas": len(buenas), "omitidas": omitidas}


@router.get("/ping")
async def ping(x_token: Optional[str] = Header(None), db: AsyncSession = Depends(get_db)):
    _revisar_token(x_token)
    from sqlalchemy import func
    n = (await db.execute(select(func.count()).select_from(GuiaEnvio))).scalar() or 0
    return {"ok": True, "guias": n}


def _ser(g: GuiaEnvio) -> dict:
    return {"paqueteria": g.paqueteria or "", "guia": g.guia, "bultos": g.bultos, "origen": g.origen or "",
            "cp": g.cp or "", "municipio": g.municipio or "", "estado": g.estado or "", "fecha_envio": g.fecha_envio or "",
            "orden": g.orden or "", "factura": g.factura or ""}


async def guias_de(db: AsyncSession, claves) -> list:
    """Guias cuya OV, factura o entrega coincida con alguna de las claves (OV, factura, entrega, numero de entrega...)."""
    ns = {norm(c) for c in claves if c and norm(c)}
    if not ns:
        return []
    ns = list(ns)
    q = select(GuiaEnvio).where(or_(GuiaEnvio.orden_n.in_(ns), GuiaEnvio.factura_n.in_(ns), GuiaEnvio.entrega_n.in_(ns)))
    rs = (await db.execute(q.order_by(GuiaEnvio.fecha_envio.desc().nullslast(), GuiaEnvio.id.desc()))).scalars()
    return [_ser(g) for g in rs]
