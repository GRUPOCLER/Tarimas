"""Tickets de la plataforma Korei para el reporte de Servicio y Garantia. Lee el CSV/Excel del BI, lo normaliza y cruza con las ORs por el folio KMX.
No guarda cliente ni descripcion. Los tiempos son de calendario: creacion del ticket -> ultimo cierre de la bitacora (estatus 16)."""
import csv, io, re, unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from statistics import median

# GUI-ECO-SYG-003 (matriz de captura): solo estos tipos de problema nacen de un ticket de plataforma y deben traer su folio KMX.
# Rehabilitacion, despiece, ensamble, revision, activacion, devoluciones, uso interno, etc. NO llevan ticket: no se cuentan como falta.
REQUIEREN_TICKET = {"DEFECTO DE FÁBRICA", "REPARACIÓN CON COSTO", "DAÑO DE PAQUETERÍA", "MERCANCÍA INCOMPLETA"}
PLACEHOLDER_DIST = "ELIGE UN DISTRIBUIDOR"
COLS = {  # campo -> nombres posibles (normalizados)
    "ticket": ("ticket", "ticketnum", "ticketno", "folio"),
    "distribuidor": ("distribuidor",),
    "factura": ("facturaequipo", "factura", "equipofactura"),
    "modelo": ("modeloequipo", "modelo", "equipomodelo"),
    "creado": ("fechacreacionraw", "fechacreacion", "creado", "fecha"),
    "cierre": ("fechacierreraw", "fechacierre", "cierre"),
    "estatus": ("nombreestatusweb", "estatusweb", "estatus"),
    "centro": ("centrodeservicio", "centro"),
    "clasificacion": ("clasificaciondecentro", "clasificacioncentro", "clasificacion"),
}


def _k(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _fecha(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.year > 1900 else None
    t = str(v).strip()
    if not t or t.startswith("0000") or t.lower() in ("null", "none", "nan"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            d = datetime.strptime(t[:19] if "-" in t[:5] else t, fmt)
            return d if d.year > 1900 else None
        except ValueError:
            pass
    return None


def norm_folio(s) -> str:
    return re.sub(r"\s+", "", str(s or "")).upper()


def _filas_crudas(data: bytes) -> list:
    if data[:2] == b"PK":                                  # xlsx
        from openpyxl import load_workbook
        ws = load_workbook(io.BytesIO(data), read_only=True, data_only=True).worksheets[0]
        return [list(r) for r in ws.iter_rows(values_only=True)]
    try:
        txt = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        txt = data.decode("latin-1")
    sep = ";" if txt.split("\n", 1)[0].count(";") > txt.split("\n", 1)[0].count(",") else ","
    return list(csv.reader(io.StringIO(txt), delimiter=sep))


def leer(data: bytes):
    """-> (tickets {folio: dict}, calidad). Lanza ValueError si faltan columnas indispensables."""
    filas = _filas_crudas(data)
    if not filas:
        raise ValueError("El archivo esta vacio.")
    enc = [_k(c) for c in filas[0]]
    idx = {}
    for campo, nombres in COLS.items():
        for n in nombres:
            if n in enc:
                idx[campo] = enc.index(n); break
    faltan = [c for c in ("ticket", "creado") if c not in idx]
    if faltan:
        raise ValueError("Faltan columnas en el archivo: " + ", ".join(faltan) + ". Usa el resultado de la consulta del BI (Ticket #, Fecha Creación Raw...).")
    cal, ej = Counter(), defaultdict(list)

    def marca(k, v=None):
        cal[k] += 1
        if v is not None and len(ej[k]) < 6:
            ej[k].append(v)
    out = {}
    for r in filas[1:]:
        if not any(r):
            continue
        g = lambda c: (str(r[idx[c]]).strip() if c in idx and idx[c] < len(r) and r[idx[c]] is not None else "")
        f = norm_folio(g("ticket"))
        if not f:
            marca("sin_folio"); continue
        creado = _fecha(r[idx["creado"]] if idx["creado"] < len(r) else None)
        if not creado:
            marca("sin_fecha_creacion", f); continue
        cierre = _fecha(r[idx["cierre"]] if "cierre" in idx and idx["cierre"] < len(r) else None)
        if cierre and cierre < creado:
            marca("cierre_antes_de_creacion", f); cierre = None
        if f in out:
            marca("folio_repetido", f)
        dist = re.sub(r"\s+", " ", g("distribuidor"))
        if dist.upper().startswith(PLACEHOLDER_DIST):
            marca("distribuidor_sin_elegir", f); dist = ""
        out[f] = {"ticket": f, "distribuidor": dist[:120], "factura": g("factura")[:60], "modelo": re.sub(r"[^A-Z0-9]", "", g("modelo").upper())[:80], "creado": creado, "cierre": cierre,
                  "estatus": g("estatus")[:60], "centro": g("centro")[:120], "clasificacion": (g("clasificacion") or "Sin clasificar")[:40]}
    return out, {"conteos": dict(cal), "ejemplos": dict(ej)}


def _dias(t):
    return (t["cierre"] - t["creado"]).total_seconds() / 86400 if t["cierre"] else None


def _stats(ts):
    d = sorted(x for x in (_dias(t) for t in ts) if x is not None)
    n, c = len(ts), len(d)
    return {"tickets": n, "cerrados": c, "tasa_cierre": round(c / n, 4) if n else 0,
            "dias_mediana": round(median(d), 1) if d else None, "dias_p90": round(d[int(0.9 * (len(d) - 1))], 1) if d else None}


def reporte(tickets: dict, ors: dict, desde=None, hasta=None) -> dict:
    """tickets: {folio: dict}; ors: {id: dict con 'ticket'}. Cruce por folio KMX."""
    ts = [t for t in tickets.values() if (not desde or t["creado"].date().isoformat() >= desde) and (not hasta or t["creado"].date().isoformat() <= hasta)]
    folios_or = defaultdict(list)
    for o in ors.values():
        if o.get("ticket"):
            folios_or[o["ticket"]].append(o["id"])
    sin_or = [t for t in ts if t["ticket"] not in folios_or]
    con_or = len(ts) - len(sin_or)
    ors_con = sum(1 for o in ors.values() if o.get("ticket"))
    ors_ticket_desconocido = sum(1 for o in ors.values() if o.get("ticket") and o["ticket"] not in tickets)
    ult = max((t["creado"] for t in ts), default=None)
    meses = defaultdict(list)
    for t in ts:
        meses[t["creado"].strftime("%Y-%m")].append(t)
    por_mes = [{"mes": m, **_stats(v)} for m, v in sorted(meses.items())]
    if por_mes and ult:
        por_mes[-1]["incompleto"] = True                  # los recientes aun no tienen tiempo de cerrarse: no es mala tasa
    def grupo(clave):
        g = defaultdict(list)
        for t in ts:
            g[t[clave] or "Sin dato"].append(t)
        return g
    cls = [{"clasificacion": k, **_stats(v)} for k, v in grupo("clasificacion").items()]
    dist = sorted(({"distribuidor": k, **_stats(v)} for k, v in grupo("distribuidor").items()), key=lambda x: -x["tickets"])[:15]
    est = Counter(t["estatus"] or "Sin dato" for t in ts)
    por_modelo = sorted(({"modelo": k, **_stats(v)} for k, v in grupo("modelo").items()), key=lambda x: -x["tickets"])[:15]
    abiertos_viejos = sorted((t for t in ts if not t["cierre"] and (ult - t["creado"]).days > 90), key=lambda t: t["creado"])[:25] if ult else []
    return {"kpis": {**_stats(ts), "con_or": con_or, "sin_or": len(sin_or), "pct_sin_or": round(len(sin_or) / len(ts), 4) if ts else 0,
                     "ors_con_ticket": ors_con, "ors_sin_ticket": len(ors) - ors_con, "ors_garantia_sin_ticket": sum(1 for o in ors.values() if o.get("problema") in REQUIEREN_TICKET and not o.get("ticket")), "ors_ticket_no_encontrado": ors_ticket_desconocido,
                     "sin_distribuidor": sum(1 for t in ts if not t["distribuidor"]), "ultimo_ticket": ult.isoformat() if ult else None},
            "por_mes": por_mes, "por_clasificacion": sorted(cls, key=lambda x: -x["tickets"]), "por_distribuidor": dist, "por_modelo": por_modelo,
            "por_estatus": [{"estatus": k, "tickets": v} for k, v in est.most_common()],
            "abiertos_antiguos": [{"ticket": t["ticket"], "creado": t["creado"].date().isoformat(), "dias": (ult - t["creado"]).days, "centro": t["centro"], "estatus": t["estatus"], "tiene_or": t["ticket"] in folios_or} for t in abiertos_viejos],
            "nota": "La tasa del mes mas reciente es baja porque esos tickets aun estan en proceso; no es un deterioro."}


def validar_cruce(tickets: dict, ors: dict) -> dict:
    """Paso previo a la relacion: de cada OR toma su folio KMX, lo busca en los tickets cargados y dice que si y que no se pudo ligar."""
    con_folio = [o for o in ors.values() if o.get("ticket")]
    encontrados = [o for o in con_folio if o["ticket"] in tickets]
    no_enc = defaultdict(list)
    for o in con_folio:
        if o["ticket"] not in tickets:
            no_enc[o["ticket"]].append(o["id"])
    por_folio = defaultdict(list)
    for o in encontrados:
        por_folio[o["ticket"]].append(o["id"])
    deben = [o for o in ors.values() if o.get("problema") in REQUIEREN_TICKET]
    deben_sin = [o for o in deben if not o.get("ticket")]
    rango = (min(tickets), max(tickets)) if tickets else (None, None)
    fuera_de_rango = [f for f in no_enc if rango[0] and not (rango[0] <= f <= rango[1])]
    sin_or = [t for t in tickets.values() if t["ticket"] not in por_folio]
    return {"tickets_cargados": len(tickets), "ors_total": len(ors), "ors_sin_folio": len(ors) - len(con_folio), "ors_con_folio": len(con_folio),
            "ors_ligadas": len(encontrados), "folios_distintos_en_ors": len({o["ticket"] for o in con_folio}), "folios_ligados": len(por_folio),
            "folios_no_encontrados": len(no_enc), "ors_no_ligadas": sum(len(v) for v in no_enc.values()), "folios_fuera_del_rango_cargado": len(fuera_de_rango),
            "tickets_con_varias_ors": sum(1 for v in por_folio.values() if len(v) > 1), "tickets_sin_or": len(sin_or), "rango_folios_cargados": list(rango),
            "no_encontrados": [{"folio": f, "ors": v[:5], "fuera_de_rango": f in fuera_de_rango} for f, v in sorted(no_enc.items(), key=lambda x: -len(x[1]))[:200]],
            "tickets_sin_or_lista": [{"ticket": t["ticket"], "creado": t["creado"].date().isoformat(), "estatus": t["estatus"], "centro": t["centro"]} for t in sorted(sin_or, key=lambda t: t["creado"], reverse=True)[:200]],
            "ors_deben_traer_ticket": len(deben), "ors_deben_sin_folio": len(deben_sin),
            "ors_internas_sin_folio": (len(ors) - len(con_folio)) - len(deben_sin),
            "deben_sin_folio_lista": [{"or": o["id"], "problema": o["problema"], "estatus": o["estatus"], "equipo": o["equipo"], "creada": o["creada"].date().isoformat() if o.get("creada") else ""} for o in sorted(deben_sin, key=lambda o: o.get("creada") or 0, reverse=True)[:200]],
            "lectura": "Un folio de OR fuera del rango cargado casi siempre significa que falta cargar ese tramo del CSV, no que la OR este mal capturada."}


def _toks(t):
    return {w for w in re.findall(r"[a-z0-9]+", _k_espacios(t)) if len(w) >= 4 and w not in ("sociedad", "comercial", "agro", "equipos", "maquinaria", "servicios", "refacciones")}


def _k_espacios(t):
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", t)


COHERENCIA = {"modelo_distinto": "El producto de la OR no coincide con el modelo que declara el ticket",
              "distribuidor_distinto": "El socio de negocios de la OR no se parece al distribuidor del ticket",
              "or_antes_del_ticket": "La OR se creó antes que el ticket de plataforma",
              "ticket_cerrado_or_abierta": "El ticket ya cerró y la OR sigue abierta",
              "or_cerrada_ticket_abierto": "La OR está cerrada y el ticket sigue sin cierre en la plataforma"}


def coherencia(tickets: dict, ors: dict, desde=None) -> dict:
    """OR ligada contra su ticket (fuente de verdad segun la politica). Solo marca para revisar."""
    cuenta, lista, ligadas = Counter(), [], 0
    for o in ors.values():
        t = tickets.get(o.get("ticket") or "")
        if not t or (desde and (not o.get("creada") or o["creada"].date().isoformat() < desde)):
            continue
        ligadas += 1
        fallas = []
        eq, mo = re.sub(r"[^A-Z0-9]", "", str(o.get("equipo") or "").upper()), t.get("modelo") or ""
        if eq and mo and eq not in ("SINEQUIPO",) and eq not in mo and mo not in eq:
            fallas.append(("modelo_distinto", f"OR: {o.get('equipo')} · ticket: {mo}"))
        a, b = _toks(o.get("cliente")), _toks(t.get("distribuidor"))
        if a and b and not (a & b) and (o.get("origen") or "").startswith(("DIST", "CF", "REM")):
            fallas.append(("distribuidor_distinto", f"OR: {o.get('cliente')} · ticket: {t.get('distribuidor')}"))
        if o.get("creada") and o["creada"] < t["creado"].replace(hour=0, minute=0, second=0) :
            fallas.append(("or_antes_del_ticket", f"OR {o['creada'].date()} · ticket {t['creado'].date()}"))
        if t.get("cierre") and o.get("grupo") == "abierto":
            fallas.append(("ticket_cerrado_or_abierta", f"ticket cerró {t['cierre'].date()} · OR {o.get('estatus')}"))
        if o.get("grupo") == "cerrado" and not t.get("cierre"):
            fallas.append(("or_cerrada_ticket_abierto", f"ticket: {t.get('estatus') or 'sin estatus'}"))
        for r, det in fallas:
            cuenta[r] += 1
            lista.append({"or": o["id"], "ticket": t["ticket"], "regla": r, "detalle": det, "estatus": o.get("estatus", ""), "creada": o["creada"].date().isoformat() if o.get("creada") else ""})
    n_obs = len({x["or"] for x in lista})
    lista.sort(key=lambda x: x["creada"], reverse=True)
    return {"ors_ligadas": ligadas, "ors_con_observacion": n_obs, "pct": round(n_obs / ligadas, 4) if ligadas else 0,
            "reglas": [{"regla": r, "texto": t, "ors": cuenta.get(r, 0)} for r, t in COHERENCIA.items()], "lista": lista[:500],
            "nota": "El ticket de la plataforma es la fuente de verdad para el tipo de problema y el asunto (GUI-ECO-SYG-003). Son observaciones para revisar, no errores confirmados."}
