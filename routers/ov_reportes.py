"""Control de OV (Refacciones): reporteria de solo lectura.
Jefe/gerente/admin ven a todo el equipo; los demas roles ven solo las OV en las que participaron.
Todo sale de ov_eventos + ordenes_venta + ov_lineas; no toca SAP ni Odoo."""
import csv
import io
from datetime import datetime, timedelta, date
from statistics import median
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import OrdenVenta, OVEvento, OVLinea
from services.permisos import acceso_modulo

router = APIRouter()
get_current_user = acceso_modulo("refacciones")
MX = ZoneInfo("America/Mexico_City")
UTC = ZoneInfo("UTC")
ROLES_JEFE = ("admin", "gerente")
FINALES = ("facturada", "cancelada")

# (id, nombre, de, a, umbral_horas)
ETAPAS = [
    ("espera_surtido", "Espera para surtir", "recibida", "en_surtido", 8),
    ("surtido", "Surtido", "en_surtido", "surtida", 4),
    ("espera_prep", "Espera para preparar", "surtida", "en_preparacion", 8),
    ("preparacion", "Preparación", "en_preparacion", "preparada", 4),
    ("entrega", "Entrega en sistema", "preparada", "entregada_sap", 4),
    ("facturacion", "Espera de factura", "entregada_sap", "facturada", 24),
]
NOMBRE_ESTATUS = {"recibida": "Recibida", "en_surtido": "En surtido", "surtida": "Surtida", "en_preparacion": "En preparación",
                  "preparada": "Entrega en sistema pendiente", "entregada_sap": "En espera de facturación", "facturada": "Facturada", "cancelada": "Cancelada"}
UMBRAL = {"recibida": 8, "en_surtido": 4, "surtida": 8, "en_preparacion": 4, "preparada": 4, "entregada_sap": 24}


def _a_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, tzinfo=MX).astimezone(UTC).replace(tzinfo=None)


def _local(dt):
    return dt.replace(tzinfo=UTC).astimezone(MX) if dt else None


def _fmt(dt):
    l = _local(dt)
    return l.strftime("%d/%m/%Y %H:%M") if l else ""


def _h(a, b):
    return round(max((b - a).total_seconds(), 0) / 3600, 2) if a and b else None


def _rango(desde, hasta):
    try:
        d1 = date.fromisoformat(hasta) if hasta else datetime.now(MX).date()
        d0 = date.fromisoformat(desde) if desde else d1 - timedelta(days=29)
    except ValueError:
        raise HTTPException(400, "Fechas con formato AAAA-MM-DD.")
    if d0 > d1:
        d0, d1 = d1, d0
    if (d1 - d0).days > 400:
        raise HTTPException(400, "El periodo máximo es de 400 días.")
    return d0, d1


async def _cargar(db, user, d0, d1):
    jefe = user.get("rol") in ROLES_JEFE
    me = user.get("sub")
    q = select(OrdenVenta).where(OrdenVenta.creado_en >= _a_utc(d0), OrdenVenta.creado_en < _a_utc(d1 + timedelta(days=1)))
    ovs = list((await db.execute(q)).scalars())
    ids = [o.id for o in ovs]
    ev = {}
    if ids:
        for e in (await db.execute(select(OVEvento).where(OVEvento.ov_id.in_(ids)).order_by(OVEvento.en, OVEvento.id))).scalars():
            ev.setdefault(e.ov_id, []).append(e)
    if not jefe:
        def mio(o):
            return me in (o.creado_por, o.asig_surtido, o.asig_prep, o.entrega_por, o.factura_por) or any(e.por == me for e in ev.get(o.id, []))
        ovs = [o for o in ovs if mio(o)]
        ids = [o.id for o in ovs]
    piezas = {}
    if ids:
        for l in (await db.execute(select(OVLinea).where(OVLinea.ov_id.in_(ids)))).scalars():
            piezas[l.ov_id] = piezas.get(l.ov_id, 0) + (l.surtida or 0)
    return jefe, ovs, ev, piezas


def _primeros(eventos):
    p = {}
    for e in eventos:
        p.setdefault(e.estatus, e)
    return p


def _tiempos(ovs, ev):
    filas = []
    por_ov = {}
    for o in ovs:
        pr = _primeros(ev.get(o.id, []))
        t = {}
        for eid, _n, de, a, _u in ETAPAS:
            t[eid] = _h(pr[de].en, pr[a].en) if de in pr and a in pr else None
        t["ciclo"] = _h(pr["recibida"].en, pr["facturada"].en) if "recibida" in pr and "facturada" in pr else None
        por_ov[o.id] = t
    for eid, nombre, _de, _a, umbral in ETAPAS + [("ciclo", "Ciclo completo (recibida a facturada)", None, None, None)]:
        v = [t[eid] for t in por_ov.values() if t.get(eid) is not None]
        filas.append({"id": eid, "nombre": nombre, "n": len(v), "promedio_h": round(sum(v) / len(v), 1) if v else None,
                      "mediana_h": round(median(v), 1) if v else None, "umbral_h": umbral,
                      "pct_en_tiempo": round(100 * sum(1 for x in v if x <= umbral) / len(v), 1) if v and umbral else None})
    return filas, por_ov


def _personas(ovs, ev, piezas, jefe, me):
    acc = {}
    def fila(u):
        return acc.setdefault(u, {"usuario": u, "ov_surtidas": 0, "piezas_surtidas": 0, "ov_preparadas": 0, "ov_entregadas": 0, "ov_facturadas": 0, "ov_cargadas": 0})
    for o in ovs:
        for e in _primeros(ev.get(o.id, [])).values():
            if not e.por:
                continue
            if not jefe and e.por != me:
                continue
            f = fila(e.por)
            if e.estatus == "recibida": f["ov_cargadas"] += 1
            elif e.estatus == "surtida": f["ov_surtidas"] += 1; f["piezas_surtidas"] += int(piezas.get(o.id, 0))
            elif e.estatus == "preparada": f["ov_preparadas"] += 1
            elif e.estatus == "entregada_sap": f["ov_entregadas"] += 1
            elif e.estatus == "facturada": f["ov_facturadas"] += 1
    return sorted(acc.values(), key=lambda f: -(f["ov_surtidas"] + f["ov_preparadas"] + f["ov_entregadas"] + f["ov_facturadas"]))


def _estado(ovs, ahora):
    por = {k: 0 for k in NOMBRE_ESTATUS}
    atoradas = []
    for o in ovs:
        por[o.estatus] = por.get(o.estatus, 0) + 1
        if o.estatus in FINALES:
            continue
        horas = _h(o.estatus_desde, ahora)
        u = UMBRAL.get(o.estatus)
        if u and horas is not None and horas > u:
            atoradas.append({"ov": o.num_ov, "cliente": o.cliente, "estatus": o.estatus, "estatus_nombre": NOMBRE_ESTATUS.get(o.estatus, o.estatus),
                             "horas": round(horas, 1), "umbral_h": u, "responsable": o.asig_prep if o.estatus in ("en_preparacion", "surtida") else o.asig_surtido})
    atoradas.sort(key=lambda a: -(a["horas"] - a["umbral_h"]))
    return por, atoradas


@router.get("/resumen")
async def resumen(desde: str = "", hasta: str = "", db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    d0, d1 = _rango(desde, hasta)
    jefe, ovs, ev, piezas = await _cargar(db, user, d0, d1)
    ahora = datetime.utcnow()
    tiempos, _ = _tiempos(ovs, ev)
    por, atoradas = _estado(ovs, ahora)
    ilegibles = sum(1 for o in ovs for e in ev.get(o.id, []) if (e.nota or "").lower().startswith("pdf no legible"))
    activas = sum(1 for o in ovs if o.estatus not in FINALES)
    ciclo = next(t for t in tiempos if t["id"] == "ciclo")
    return {
        "alcance": "equipo" if jefe else "propio", "desde": d0.isoformat(), "hasta": d1.isoformat(),
        "kpi": {"ov": len(ovs), "facturadas": por.get("facturada", 0), "canceladas": por.get("cancelada", 0), "activas": activas,
                "atoradas": len(atoradas), "ciclo_mediana_h": ciclo["mediana_h"], "pdf_no_legible": ilegibles,
                "piezas_surtidas": int(sum(piezas.values()))},
        "tiempos": tiempos, "personas": _personas(ovs, ev, piezas, jefe, user.get("sub")),
        "por_estatus": [{"id": k, "nombre": NOMBRE_ESTATUS[k], "n": v} for k, v in por.items() if k in NOMBRE_ESTATUS],
        "atoradas": atoradas[:30],
    }


@router.get("/csv")
async def exportar(reporte: str = "ovs", desde: str = "", hasta: str = "", db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    d0, d1 = _rango(desde, hasta)
    jefe, ovs, ev, piezas = await _cargar(db, user, d0, d1)
    buf = io.StringIO(); w = csv.writer(buf)
    if reporte == "tiempos":
        filas, por_ov = _tiempos(ovs, ev)
        w.writerow(["Etapa", "OV medidas", "Promedio (h)", "Mediana (h)", "Meta (h)", "% dentro de la meta"])
        for f in filas: w.writerow([f["nombre"], f["n"], f["promedio_h"], f["mediana_h"], f["umbral_h"], f["pct_en_tiempo"]])
    elif reporte == "personas":
        w.writerow(["Usuario", "OV cargadas", "OV surtidas", "Piezas surtidas", "OV preparadas", "OV con entrega en sistema", "OV facturadas"])
        for f in _personas(ovs, ev, piezas, jefe, user.get("sub")):
            w.writerow([f["usuario"], f["ov_cargadas"], f["ov_surtidas"], f["piezas_surtidas"], f["ov_preparadas"], f["ov_entregadas"], f["ov_facturadas"]])
    elif reporte == "atrasos":
        _, atoradas = _estado(ovs, datetime.utcnow())
        w.writerow(["OV", "Cliente", "Etapa actual", "Horas en la etapa", "Meta (h)", "Responsable"])
        for a in atoradas: w.writerow([a["ov"], a["cliente"], a["estatus_nombre"], a["horas"], a["umbral_h"], a["responsable"] or ""])
    elif reporte == "ovs":
        _, por_ov = _tiempos(ovs, ev)
        w.writerow(["OV", "Cliente", "Estatus", "Cargada", "Surtida por", "Preparada por", "Entrega", "Factura", "Piezas surtidas", "Ciclo (h)"] + [e[1] + " (h)" for e in ETAPAS])
        for o in sorted(ovs, key=lambda x: x.creado_en or datetime.min):
            t = por_ov[o.id]
            w.writerow([o.num_ov, o.cliente, NOMBRE_ESTATUS.get(o.estatus, o.estatus), _fmt(o.creado_en), o.asig_surtido or "", o.asig_prep or "",
                        o.entrega_folio or "", o.factura_folio or "", int(piezas.get(o.id, 0)), t["ciclo"] if t["ciclo"] is not None else ""] + [t[e[0]] if t[e[0]] is not None else "" for e in ETAPAS])
    else:
        raise HTTPException(400, "Reporte desconocido.")
    return {"nombre": f"refacciones_{reporte}_{d0.isoformat()}_{d1.isoformat()}.csv", "csv": "﻿" + buf.getvalue()}
