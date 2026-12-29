"""Reporte interno (solo lectura): historial de movimientos de Odoo para revisar como se remueve la mercancia.
Odoo NUNCA se modifica. Para un SKU reconstruye las existencias por ubicacion con los movimientos hechos y marca las salidas que tomaron de una ubicacion cuando otra anterior en la nomenclatura todavia tenia mercancia."""
import re
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import RehabEquipo, RehabHistorial
from routers.inventario import inv_user, exige_gestor
from services import inv_odoo as O
from services.inv_core import ahora

router = APIRouter()
EPS = 1e-6
MAX_LINEAS = 5000
FUENTE_REHAB = "Rehabilitados (plataforma, fuera de Odoo)"
DESDE = {"UBICADO": "Recepción en Rehabilitados", "ALTA": "Alta en Rehabilitados", "REUBICA": "Reubicación en Rehabilitados"}


async def rehabilitados_de(db, clave: str, d_ini: datetime, d_fin: datetime) -> dict:
    """Equipos rehabilitados del SKU (modelo) con la ubicacion asignada en la plataforma y desde donde se asigno, mas sus movimientos del periodo."""
    eqs = [e for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.modelo.ilike(f"%{clave[:3]}%")))).scalars().all() if re.sub(r"[^A-Z0-9]", "", str(e.modelo or "").upper()) == re.sub(r"[^A-Z0-9]", "", clave)]
    if not eqs:
        return {"equipos": [], "movimientos": []}
    por_id = {e.id: e for e in eqs}
    hist = (await db.execute(select(RehabHistorial).where(RehabHistorial.equipo_id.in_(list(por_id))).order_by(RehabHistorial.fecha, RehabHistorial.id))).scalars().all()
    ultima = {}
    for h in hist:
        if h.accion in DESDE:
            ultima[h.equipo_id] = h
    activos = []
    for e in eqs:
        if e.estado == "salido" or not (e.ubicacion or e.ubicacion_prevista):
            continue
        h = ultima.get(e.id)
        if h:
            desde, por, en = DESDE[h.accion], h.usuario, h.fecha
        else:
            desde, por, en = "Precarga de la relación de Servicio (sin confirmar en almacén)", "", None
        activos.append({"folio": e.folio, "serie": e.serie or "", "grado": e.grado or e.grado_servicio or "", "estado": e.estado, "tarima": e.tarima_nombre or e.tarima or "",
                        "ubicacion": e.ubicacion or e.ubicacion_prevista or "", "asignada_desde": desde, "asignada_por": por or "", "asignada_en": en.isoformat() if en else "", "fuente": FUENTE_REHAB})
    movs = [{"fecha": h.fecha.isoformat() if h.fecha else "", "folio": por_id[h.equipo_id].folio, "serie": por_id[h.equipo_id].serie or "", "accion": h.accion, "detalle": h.detalle or "", "usuario": h.usuario or "", "fuente": FUENTE_REHAB}
            for h in reversed(hist) if h.fecha and d_ini <= h.fecha < d_fin and h.accion in ("UBICADO", "ALTA", "REUBICA", "SALIDA", "ENTREGA")]
    return {"equipos": sorted(activos, key=lambda x: x["ubicacion"]), "movimientos": movs}


def orden_ubic(cod: str):
    """Orden natural de la nomenclatura (A-2 antes que A-10): letras en minuscula, numeros como numeros."""
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.findall(r"\d+|[^\d]+", str(cod or "").lower())]


def analizar(movs: list) -> dict:
    """movs: ordenados por fecha. Cada uno: id, fecha, cantidad, origen, destino, orig_int, dest_int, tipo, picking.
    Regla de remocion por cercania: se agota una ubicacion (la primera segun la nomenclatura) antes de tomar de la siguiente.
    Una salida avisa cuando toma de una ubicacion y otra anterior en la nomenclatura todavia tenia existencia."""
    saldo = {}          # ubicacion -> cantidad calculada
    salida = []
    for m in movs:
        q = float(m.get("cantidad") or 0)
        r = dict(m, aviso="", antes_en="", antes_cant=0)
        if m.get("orig_int") and q > EPS:
            o = m["origen"]
            if m.get("tipo") in ("OV", "traslado"):
                antes = sorted((u for u, c in saldo.items() if c > EPS and u != o and orden_ubic(u) < orden_ubic(o)), key=orden_ubic)
                if antes:
                    r["aviso"], r["antes_en"], r["antes_cant"] = "habia_antes", antes[0], round(saldo[antes[0]], 3)
            if saldo.get(o, 0) + EPS < q:
                r["aviso"] = r["aviso"] or "sin_existencia"
            saldo[o] = saldo.get(o, 0) - q
        if m.get("dest_int") and q > EPS:
            saldo[m["destino"]] = saldo.get(m["destino"], 0) + q
        salida.append(r)
    existencias = sorted(({"ubicacion": u, "cantidad": round(c, 3)} for u, c in saldo.items() if c > EPS), key=lambda x: orden_ubic(x["ubicacion"]))
    return {"movimientos": salida, "existencias": existencias}


def por_documento(salidas: list) -> list:
    """Por cada documento (OV / picking): ubicaciones de las que tomo, en el orden en que lo hizo, y cuantos avisos tuvo."""
    docs = {}
    for m in salidas:
        d = docs.setdefault(m["picking"] or m["ov"] or "-", {"documento": m["picking"] or "-", "ov": m["ov"], "cliente": m["cliente"], "fecha": m["fecha"], "ubicaciones": [], "avisos": 0})
        d["ubicaciones"].append([m["origen"], m["cantidad"]]) if all(x[0] != m["origen"] for x in d["ubicaciones"]) else None
        if m["aviso"] == "habia_antes":
            d["avisos"] += 1
    return sorted(docs.values(), key=lambda d: d["fecha"], reverse=True)


async def _lineas_de_producto(pids: list, desde: datetime):
    dom = [["state", "=", "done"], ["product_id", "in", pids], ["date", ">=", O.fecha_odoo(desde)]]
    return await O._leer_paginado("stock.move.line", dom, O._CAMPOS_LINEA, order="date,id")


async def _usos_ubicacion(ids: list) -> dict:
    uso = {}
    for t in O._trozos(sorted(set(ids)), 500):
        for l in await O.rpc("stock.location", "search_read", [[["id", "in", t]]], {"fields": ["usage"]}):
            uso[l["id"]] = l.get("usage") or ""
    return uso


@router.get("/movimientos-odoo")
async def movimientos_odoo(sku: str, desde: str = "", hasta: str = "", historia_dias: int = 540,
                           db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    if not O.configurado():
        raise HTTPException(409, "Odoo no esta configurado en este entorno")
    clave = O.norm_sku(sku)
    if len(clave) < 3:
        raise HTTPException(422, "Escribe el SKU completo")
    hoy = ahora()
    try:
        d_ini = datetime.strptime(desde, "%Y-%m-%d") if desde else hoy - timedelta(days=30)
        d_fin = datetime.strptime(hasta, "%Y-%m-%d") + timedelta(days=1) if hasta else hoy + timedelta(days=1)
    except ValueError:
        raise HTTPException(422, "Fechas en formato AAAA-MM-DD")
    historia = max(30, min(int(historia_dias), 1100))
    inicio = min(d_ini, hoy) - timedelta(days=historia)

    prods = await O.rpc("product.product", "search_read", [[["default_code", "ilike", sku.strip()]]], {"fields": ["default_code", "name"], "limit": 50})
    prods = [p for p in prods if O.norm_sku(p.get("default_code")) == clave]
    reh = await rehabilitados_de(db, clave, d_ini, d_fin)
    if not prods and not reh["equipos"]:
        raise HTTPException(404, "Ese SKU no esta en Odoo ni en Rehabilitados")
    raw = await _lineas_de_producto([p["id"] for p in prods], inicio) if prods else []
    truncado = len(raw) > MAX_LINEAS
    raw = raw[-MAX_LINEAS:]
    if not raw:
        return {"sku": clave, "descripcion": (prods[0].get("name") if prods else "") or "", "desde": d_ini.strftime("%Y-%m-%d"), "rehabilitados": reh["equipos"], "rehab_movimientos": reh["movimientos"], "movimientos": [], "existencias": [], "documentos": [], "resumen": {"salidas": 0, "avisos": 0}, "ventana_dias": historia, "truncado": False}

    uso = await _usos_ubicacion([l[k][0] for l in raw for k in ("location_id", "location_dest_id") if l.get(k)])
    fmt = await O._formatear_lineas(raw)
    movs = []
    for l, f in zip(raw, fmt):
        movs.append({"id": f["id"], "fecha": (f.get("fecha") or "")[:19], "cantidad": f["cantidad"], "origen": f["origen"], "destino": f["destino"],
                     "orig_int": uso.get(l["location_id"][0]) == "internal" if l.get("location_id") else False,
                     "dest_int": uso.get(l["location_dest_id"][0]) == "internal" if l.get("location_dest_id") else False,
                     "tipo": f["tipo"], "picking": f["picking"], "ov": f["ov"], "cliente": f["cliente"]})
    res = analizar(movs)
    ini_txt, fin_txt = O.fecha_odoo(d_ini), O.fecha_odoo(d_fin)
    en_rango = [m for m in res["movimientos"] if ini_txt <= m["fecha"] < fin_txt]
    salidas = [m for m in en_rango if m["orig_int"]]
    por_ub = {}
    for m in salidas:
        por_ub[m["origen"]] = por_ub.get(m["origen"], 0) + m["cantidad"]
    return {"sku": clave, "descripcion": (prods[0].get("name") if prods else "") or "", "rehabilitados": reh["equipos"], "rehab_movimientos": reh["movimientos"], "desde": d_ini.strftime("%Y-%m-%d"), "hasta": (d_fin - timedelta(days=1)).strftime("%Y-%m-%d"),
            "ventana_dias": historia, "truncado": truncado, "movimientos": list(reversed(en_rango)), "existencias": res["existencias"], "documentos": por_documento([m for m in salidas if m["tipo"] == "OV"])[:300],
            "resumen": {"salidas": len(salidas), "avisos": sum(1 for m in salidas if m["aviso"]),
                        "por_ubicacion": sorted(([k, round(v, 3)] for k, v in por_ub.items()), key=lambda x: -x[1])}}
