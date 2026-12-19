"""Reporte de Servicio y Garantia para Compras: lee la base de ORs (Excel), la limpia y calcula incidencias, refacciones y 80/20.
Solo lectura sobre los datos cargados; no escribe en Odoo ni SAP."""
import io, re, statistics, unicodedata
from collections import defaultdict, Counter
from datetime import datetime, date
from difflib import get_close_matches

PROBLEMAS = {"REVISION FUNCIONAMIE": "REVISIÓN DE FUNCIONAMIENTO", "REVISION FUNCIONAMIENTO": "REVISIÓN DE FUNCIONAMIENTO",
             "MERCANCIA INCOMPLETA": "MERCANCÍA INCOMPLETA", "DAÑO DE PAQUETERIA": "DAÑO DE PAQUETERÍA", "DEFECTO DE FABRICA": "DEFECTO DE FÁBRICA",
             "REHABILITACION": "REHABILITACIÓN", "REPARACION CON COSTO": "REPARACIÓN CON COSTO", "ATENCION EN SITIO": "ATENCIÓN EN SITIO"}
GENERICOS = {"CTALLER", "VES-1"}           # material de consumo y capacitacion: se cobran como refaccion pero no lo son
_SERVICIO = re.compile(r"^(VES-|ENER\d?-|ARM-|REMENP|REPPCB)|^(REHABILITACION|ATENCION|CAPACITACION|PUESTA EN MARCHA|REPARACION|SERVICIO|ENSAMBLE|GRABACION)", re.I)
_INSUMO_DESC = re.compile(r"THINNER|PINTURA|ESMALTE|AEROSOL|LIJA |LIMPIADOR|AFLOJA TODO|MEXLUB|X LITRO|CUBETA|ANTICONGELANTE|SOLVENTE|DESENGRAS", re.I)
_INSUMO_COD = re.compile(r"^(THI\d|SPRAPIN|PIN-|ESMER\d)", re.I)   # el codigo, no la descripcion: 'CUBIERTA...' es una refaccion real
ABIERTOS = ("Abierto", "Facturación", "Pedido", "Pendiente")
CAMPOS = {"id": "ID Llamada", "equipo": "Articulo", "nombre": "Nombre Articulo", "estatus": "Estatus OR", "creada": "Fecha Creacion", "cierre": "Fecha Cierre",
          "dias": "Tiempo Transcurrido en Dias", "problema": "Tipo de Problema", "area": "Usuario SAP OK", "cliente": "Tipo de Cliente", "nombre_cliente": "Nombre Cliente", "estado": "Estado Origen", "resolucion": "Resolucion",
          "ticket": "Ticket", "origen": "Etiqueta", "item": "Item", "desc": "Descripcion", "cant": "Cantidad", "importe": "Importe antes IVA", "tipo": "Tipo de Item", "folio": "Folio Entrega"}


def norm_ticket(s) -> str:
    """Ticket de la plataforma Korei: KMX + 6 digitos (en mayusculas). Cualquier otra cosa no sirve para cruzar."""
    t = re.sub(r"\s+", "", str(s or "")).upper()
    return t if re.fullmatch(r"KMX\d{6}", t) else ""


def norm(s) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(s or "").strip().upper())


def _num(v):
    try:
        if v is None or v == "":
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def _fecha(v):
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    try:
        return datetime.fromisoformat(str(v)[:19]) if v else None
    except ValueError:
        return None


def _area(u) -> str:
    t = unicodedata.normalize("NFKD", str(u or "")).encode("ascii", "ignore").decode().upper()
    if "CALIDAD" in t:
        return "Calidad y Mejora Continua"
    if "SERVICIO Y GARANTIA" in t:
        return "Servicio y Garantía"
    return "Otras áreas"


def leer_xlsx(contenido: bytes) -> list:
    """Filas de la primera hoja como diccionarios por nombre de columna."""
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(contenido), read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    it = ws.iter_rows(values_only=True)
    enc = [str(c or "").strip() for c in next(it, [])]
    faltan = [c for c in ("ID Llamada", "Articulo", "Item", "Cantidad", "Estatus OR", "Fecha Creacion") if c not in enc]
    if faltan:
        raise ValueError("Faltan columnas en el archivo: " + ", ".join(faltan))
    return [dict(zip(enc, r)) for r in it]


def limpiar(filas: list) -> tuple:
    """-> (ors {id: dict}, lineas [dict], calidad {...}). Cada correccion queda contada para que se pueda revisar."""
    cal = Counter()
    ejemplos = defaultdict(list)

    def marca(k, ej=None):
        cal[k] += 1
        if ej is not None and len(ejemplos[k]) < 6:
            ejemplos[k].append(ej)

    ors, lineas, vistos = {}, [], set()
    desc_item = defaultdict(Counter)
    for f in filas:
        oid = _num(f.get(CAMPOS["id"]))
        if oid is None:
            marca("filas_sin_id_o_totales_descartadas")      # renglon de Total y nota "No se han aplicado filtros"
            continue
        oid = int(oid)
        o = ors.get(oid)
        if o is None:
            est = str(f.get(CAMPOS["estatus"]) or "").strip()
            prob = str(f.get(CAMPOS["problema"]) or "").strip().upper()
            if not prob:
                marca("or_sin_tipo_de_problema", oid)
                prob = "SIN CLASIFICAR"
            elif prob in PROBLEMAS:
                prob = PROBLEMAS[prob]
            o = ors[oid] = {"id": oid, "equipo": norm(f.get(CAMPOS["equipo"])) or "SIN-EQUIPO", "equipo_nombre": str(f.get(CAMPOS["nombre"]) or "").strip(),
                            "estatus": est, "grupo": "cerrado" if est == "Cerrado" else "cancelado" if est == "Cancelado" else "abierto",
                            "creada": _fecha(f.get(CAMPOS["creada"])), "cierre": _fecha(f.get(CAMPOS["cierre"])), "dias_cierre": _num(f.get(CAMPOS["dias"])),
                            "problema": prob, "area": _area(f.get(CAMPOS["area"])), "cliente_tipo": str(f.get(CAMPOS["cliente"]) or "").strip(), "cliente": str(f.get(CAMPOS["nombre_cliente"]) or "").strip(), "estado_origen": str(f.get(CAMPOS["estado"]) or "").strip(), "resolucion": "", "ticket": "", "origen": re.sub(r"\s+", " ", str(f.get(CAMPOS["origen"]) or "")).strip().upper()[:60]}
            if o["equipo"] == "SIN-EQUIPO":
                marca("or_sin_equipo", oid)
        if not o["ticket"] and f.get(CAMPOS["ticket"]):
            t_raw = str(f.get(CAMPOS["ticket"])).strip()
            t = norm_ticket(t_raw)
            if t:
                o["ticket"] = t
                if t_raw != t:
                    marca("ticket_normalizado", t_raw)
            else:
                marca("ticket_invalido", t_raw)
        if not o["resolucion"] and f.get(CAMPOS["resolucion"]):
            o["resolucion"] = re.sub(r"\s+", " ", str(f.get(CAMPOS["resolucion"]))).strip()[:500]
        item = str(f.get(CAMPOS["item"]) or "").strip()
        if not item:
            continue                                         # renglon de cabecera de la OR (equipo recibido sin refacciones)
        tipo_o = str(f.get(CAMPOS["tipo"]) or "")
        if tipo_o.startswith("Concepto"):
            # mano de obra (reparacion menor, puesta en marcha...): su Cantidad viene en pesos, no en piezas; se guarda aparte con cantidad 1
            marca("renglones_de_servicio_guardados_aparte")
            lineas.append({"or_id": oid, "tipo": "servicio", "item": item, "descripcion": str(f.get(CAMPOS["desc"]) or "").strip(), "cantidad": 1.0, "importe": _num(f.get(CAMPOS["importe"])) or 0.0, "alerta": []})
            continue
        cant, imp = _num(f.get(CAMPOS["cant"])), _num(f.get(CAMPOS["importe"]))
        llave = (oid, item, f.get(CAMPOS["folio"]), cant, imp)
        if llave in vistos:
            marca("renglones_duplicados_descartados", f"OR {oid} {item}")
            continue
        vistos.add(llave)
        tipo = "consumible" if tipo_o == "Consumible" else "refaccion"
        txt_c = str(f.get(CAMPOS["desc"]) or "")
        if item.upper() in GENERICOS or _SERVICIO.search(item) or _SERVICIO.search(txt_c):
            tipo = "otro"
            marca("servicios_o_genericos_que_no_son_refaccion", item)
        elif tipo == "refaccion" and (_INSUMO_DESC.search(txt_c) or _INSUMO_COD.search(item)):
            tipo = "consumible"
            marca("insumos_de_taller_reclasificados_a_consumible", item)
        fl = []
        if cant is None or cant <= 0:
            marca("renglones_sin_cantidad_tomados_como_1" if cant is None else "renglones_cantidad_cero_o_negativa", f"OR {oid} {item}")
            cant = 1.0
            fl.append("sin_cantidad")
        elif tipo == "refaccion" and cant > 100:
            marca("cantidades_atipicas_mayores_a_100", f"OR {oid} {item}: {cant:g}")
        if imp is None or imp <= 0:
            marca("renglones_sin_importe", f"OR {oid} {item}")
            imp = imp or 0.0
        d = str(f.get(CAMPOS["desc"]) or "").strip()
        if d:
            desc_item[item][d] += 1
        lineas.append({"or_id": oid, "tipo": tipo, "item": item, "descripcion": d, "cantidad": cant, "importe": imp, "alerta": fl})
    # una sola descripcion por codigo (la mas frecuente); el codigo con varias descripciones queda marcado para revisar
    for ln in lineas:
        c = desc_item.get(ln["item"])
        if c:
            ln["descripcion"] = c.most_common(1)[0][0]
            if len(c) > 1 and "alerta" in ln:
                ln["alerta"].append("desc_varia")
    pu = defaultdict(list)
    for ln_ in lineas:
        if ln_["tipo"] == "refaccion" and ln_["importe"] > 0 and ln_["cantidad"] > 0:
            pu[ln_["item"]].append(ln_["importe"] / ln_["cantidad"])
    for it, v in pu.items():
        if len(v) >= 3 and max(v) / min(v) > 10:
            marca("refacciones_con_precio_unitario_muy_variable_revisar", f"{it}: ${min(v):.2f} a ${max(v):.2f}")
    cal["codigos_con_varias_descripciones"] = sum(1 for c in desc_item.values() if len(c) > 1)
    for k, v in list(ejemplos.items()):
        ejemplos[k] = v
    return ors, lineas, {"conteos": dict(cal), "ejemplos": dict(ejemplos), "ors": len(ors), "lineas": len(lineas)}


def _pareto(filas, clave):
    tot = sum(f[clave] for f in filas) or 1
    acum = 0.0
    for f in filas:
        acum += f[clave]
        f["pct"] = round(f[clave] / tot, 4)
        f["acum"] = round(acum / tot, 4)
        f["clase"] = "A" if f["acum"] - f["pct"] < 0.8 else ("B" if f["acum"] - f["pct"] < 0.95 else "C")
    return filas


def _mes(d):
    return d.strftime("%Y-%m") if d else None


def _meses_atras(hasta: datetime, n: int) -> list:
    y, m, out = hasta.year, hasta.month, []
    for _ in range(n):
        out.append(f"{y}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


FALLAS = ("DEFECTO DE FÁBRICA", "REVISIÓN DE FUNCIONAMIENTO", "REPARACIÓN CON COSTO", "REINCIDENCIA")   # el producto fallo (no es rehabilitacion, ensamble ni devolucion)


def reporte(ors: dict, lineas: list, desde=None, hasta=None, area="", problema="", tope=15, fallas=False, refs_cat=None) -> dict:
    """Todo el reporte con un periodo (por fecha de creacion de la OR) y filtros opcionales de area y tipo de problema."""
    todas = list(ors.values())
    fechas = [o["creada"] for o in todas if o["creada"]]
    if not fechas:
        return {"vacio": True}
    fin = _fecha(hasta) or max(fechas)
    ini = _fecha(desde) or datetime(fin.year - 1, fin.month, 1)
    sel = {o["id"]: o for o in todas if o["creada"] and ini <= o["creada"] <= fin.replace(hour=23, minute=59, second=59)
           and (not area or o["area"] == area) and (not problema or o["problema"] == problema) and (not fallas or o["problema"] in FALLAS)}
    # --- general (igual que el reporte original: tasa de cierre = cerradas / (total - canceladas)) ---
    cer = [o for o in sel.values() if o["grupo"] == "cerrado"]
    can = sum(1 for o in sel.values() if o["grupo"] == "cancelado")
    abi = sum(1 for o in sel.values() if o["grupo"] == "abierto")
    dias = [o["dias_cierre"] for o in cer if o["dias_cierre"] is not None]
    util = len(sel) - can
    ln = [l for l in lineas if l["or_id"] in sel and sel[l["or_id"]]["grupo"] != "cancelado"]
    ref = [l for l in ln if l["tipo"] == "refaccion"]
    por_mes = defaultdict(lambda: {"cerrado": 0, "abierto": 0, "cancelado": 0})
    for o in sel.values():
        por_mes[_mes(o["creada"])][o["grupo"]] += 1
    causas = Counter(o["problema"] for o in sel.values())
    hoy0 = datetime.now()
    dm = defaultdict(list)
    for o in cer:
        if o["dias_cierre"] is not None:
            dm[_mes(o["creada"])].append(o["dias_cierre"])
    nc = [o for o in sel.values() if o["grupo"] != "cancelado"]
    abiertas_old = sum(1 for o in nc if o["grupo"] == "abierto" and (hoy0 - o["creada"]).days > 90)
    kpis = {"dias_mediana": _pct(dias, 0.5), "dias_p90": _pct(dias, 0.9), "pct_cerradas_30d": round(sum(1 for d in dias if d <= 30) / len(dias), 4) if dias else None,
            "abiertas_mas_90d": abiertas_old, "pct_defecto": round(sum(1 for o in nc if o["problema"] == "DEFECTO DE FÁBRICA") / len(nc), 4) if nc else None,
            "ors": len(sel), "cerradas": len(cer), "abiertas": abi, "canceladas": can, "tasa_cierre": round(len(cer) / util, 4) if util else None,
            "dias_prom": round(sum(dias) / len(dias), 1) if dias else None,
            "equipos_distintos": 0, "ors_con_refacciones": len({l["or_id"] for l in ref}),
            "refacciones_unidades": round(sum(l["cantidad"] for l in ref), 1), "refacciones_importe": round(sum(l["importe"] for l in ref), 2),
            "refacciones_distintas": len({l["item"] for l in ref}), "consumibles_importe": round(sum(l["importe"] for l in ln if l["tipo"] == "consumible"), 2)}
    # --- incidencia por equipo: veces que recibio atencion (OR no canceladas) y 80/20 ---
    ors_eq = defaultdict(list)
    sin_equipo = 0
    for o in sel.values():
        if o["grupo"] != "cancelado":
            if o["equipo"] == "SIN-EQUIPO":
                sin_equipo += 1          # no se puede asignar a un producto: se avisa, no se cuenta como un producto
                continue
            ors_eq[o["equipo"]].append(o)
    ref_eq = defaultdict(list)
    for l in ref:
        ref_eq[sel[l["or_id"]]["equipo"]].append(l)
    equipos = []
    for eq, lst in ors_eq.items():
        r = ref_eq.get(eq, [])
        ces = [o["dias_cierre"] for o in lst if o["grupo"] == "cerrado" and o["dias_cierre"] is not None]
        defecto = sum(1 for o in lst if o["problema"] == "DEFECTO DE FÁBRICA")
        top = Counter()
        for l in r:
            top[l["item"]] += l["cantidad"]
        equipos.append({"equipo": eq, "nombre": next((o["equipo_nombre"] for o in lst if o["equipo_nombre"]), ""), "atenciones": len(lst),
                        "abiertas": sum(1 for o in lst if o["grupo"] == "abierto"), "pct_defecto": round(defecto / len(lst), 3), "dias_prom": round(sum(ces) / len(ces), 1) if ces else None,
                        "refacciones_unidades": round(sum(l["cantidad"] for l in r), 1), "refacciones_importe": round(sum(l["importe"] for l in r), 2),
                        "refacciones_por_atencion": round(sum(l["cantidad"] for l in r) / len(lst), 2), "refaccion_principal": top.most_common(1)[0][0] if top else ""})
    kpis["equipos_distintos"] = len(ors_eq)
    kpis["ors_sin_equipo"] = sin_equipo
    equipos.sort(key=lambda e: (-e["atenciones"], e["equipo"]))
    _pareto(equipos, "atenciones")
    n80 = sum(1 for e in equipos if e["clase"] == "A")
    meses6 = _meses_atras(fin, 6)
    mes_eq = defaultdict(Counter)
    for eq_, lst_ in ors_eq.items():
        for o in lst_:
            mes_eq[eq_][_mes(o["creada"])] += 1
    for e in equipos:
        e["tendencia"] = [mes_eq[e["equipo"]].get(m, 0) for m in meses6]
        ult, ant = sum(e["tendencia"][3:]), sum(e["tendencia"][:3])
        # etiquetas de decision (reglas fijas y visibles en la pantalla):
        e["perfil"] = [t for t, c in (("Falla de fábrica recurrente", e["clase"] == "A" and e["pct_defecto"] >= 0.5),
                                      ("Reparación lenta", e["atenciones"] >= 5 and e["dias_prom"] is not None and kpis["dias_prom"] and e["dias_prom"] > 1.5 * kpis["dias_prom"]),
                                      ("Al alza", ult >= 5 and ult >= 1.5 * max(ant, 1)),
                                      ("Con ORs abiertas", e["abiertas"] >= 3)) if c]
    # --- refacciones: incidencia y 80/20 ---
    g = defaultdict(lambda: {"unidades": 0.0, "importe": 0.0, "ors": set(), "equipos": Counter(), "meses": Counter(), "defecto": 0.0, "desc": "", "pu": []})
    for l in ref:
        o = sel[l["or_id"]]
        x = g[l["item"]]
        x["unidades"] += l["cantidad"]; x["importe"] += l["importe"]; x["ors"].add(l["or_id"]); x["equipos"][o["equipo"]] += l["cantidad"]
        x["meses"][_mes(o["creada"])] += l["cantidad"]; x["desc"] = x["desc"] or l["descripcion"]
        if o["problema"] == "DEFECTO DE FÁBRICA":
            x["defecto"] += l["cantidad"]
        if l["importe"] > 0:
            x["pu"].append(l["importe"] / l["cantidad"])
    refs = [{"item": k, "descripcion": v["desc"], "unidades": round(v["unidades"], 1), "ors": len(v["ors"]), "equipos": len(v["equipos"]), "importe": round(v["importe"], 2),
             "precio_unit": round(statistics.median(v["pu"]), 2) if v["pu"] else None, "pct_defecto": round(v["defecto"] / v["unidades"], 3) if v["unidades"] else 0,
             "equipo_principal": v["equipos"].most_common(1)[0][0], "tendencia": [round(v["meses"].get(m, 0), 1) for m in meses6]} for k, v in g.items()]
    refs.sort(key=lambda r: (-r["unidades"], r["item"]))
    _pareto(refs, "unidades")
    al = alertas_por_item(lineas)
    marcar_alertas(refs, al, refs_cat)
    kpis["refs_con_alerta"] = sum(1 for r_ in refs if r_["revisar"])
    kpis["pct_piezas_con_alerta"] = round(sum(r_["unidades"] for r_ in refs if r_["revisar"]) / (sum(r_["unidades"] for r_ in refs) or 1), 4)
    n_m = max(2, min(36, (fin.year - ini.year) * 12 + fin.month - ini.month + 1))
    meses_p = _meses_atras(fin, n_m)
    for r_ in refs:
        # XYZ = que tan regular es el consumo mes a mes (coeficiente de variacion): X estable, Y variable, Z irregular
        v_ = [g[r_["item"]]["meses"].get(m, 0) for m in meses_p]
        mu = sum(v_) / len(v_)
        cv = (statistics.pstdev(v_) / mu) if mu else 9
        r_["xyz"] = "X" if cv < 0.5 else "Y" if cv < 1 else "Z"
    # --- refacciones principales de los equipos del 80 % ---
    a_eq = {e["equipo"] for e in equipos if e["clase"] == "A"}
    gp = defaultdict(lambda: {"unidades": 0.0, "importe": 0.0, "ors": set(), "desc": "", "equipos": Counter()})
    for l in ref:
        e = sel[l["or_id"]]["equipo"]
        if e in a_eq:
            x = gp[l["item"]]
            x["unidades"] += l["cantidad"]; x["importe"] += l["importe"]; x["ors"].add(l["or_id"]); x["desc"] = x["desc"] or l["descripcion"]; x["equipos"][e] += l["cantidad"]
    refs_a = [{"item": k, "descripcion": v["desc"], "unidades": round(v["unidades"], 1), "ors": len(v["ors"]), "importe": round(v["importe"], 2),
               "equipos": ", ".join(e for e, _ in v["equipos"].most_common(3))} for k, v in gp.items()]
    refs_a.sort(key=lambda r: (-r["unidades"], r["item"]))
    _pareto(refs_a, "unidades")
    marcar_alertas(refs_a, al, refs_cat)
    # --- consumibles ---
    gc = defaultdict(lambda: {"unidades": 0.0, "importe": 0.0, "ors": set(), "desc": ""})
    for l in ln:
        if l["tipo"] == "consumible":
            x = gc[l["item"]]
            x["unidades"] += l["cantidad"]; x["importe"] += l["importe"]; x["ors"].add(l["or_id"]); x["desc"] = x["desc"] or l["descripcion"]
    cons = sorted(({"item": k, "descripcion": v["desc"], "unidades": round(v["unidades"], 1), "ors": len(v["ors"]), "importe": round(v["importe"], 2)} for k, v in gc.items()),
                  key=lambda r: -r["importe"])
    # --- pendientes: ORs abiertas con sus refacciones (demanda inmediata para Compras) ---
    hoy = datetime.now()
    pend, dem = [], defaultdict(lambda: {"unidades": 0.0, "ors": set(), "desc": ""})
    por_or = defaultdict(list)
    for l in lineas:
        if l["or_id"] in sel and sel[l["or_id"]]["grupo"] == "abierto" and l["tipo"] == "refaccion":
            por_or[l["or_id"]].append(l)
            x = dem[l["item"]]; x["unidades"] += l["cantidad"]; x["ors"].add(l["or_id"]); x["desc"] = x["desc"] or l["descripcion"]
    for o in sel.values():
        if o["grupo"] == "abierto":
            pend.append({"or": o["id"], "equipo": o["equipo"], "estatus": o["estatus"], "problema": o["problema"], "dias_abierta": (hoy - o["creada"]).days,
                         "refacciones": [{"item": l["item"], "descripcion": l["descripcion"], "cantidad": l["cantidad"]} for l in por_or.get(o["id"], [])]})
    pend.sort(key=lambda p: -p["dias_abierta"])
    por_estatus = Counter(p["estatus"] for p in pend)
    pend_ref = sorted(({"item": k, "descripcion": v["desc"], "unidades": round(v["unidades"], 1), "ors": len(v["ors"])} for k, v in dem.items()), key=lambda r: -r["unidades"])
    marcar_alertas(pend_ref, al, refs_cat)
    return {"periodo": {"desde": ini.date().isoformat(), "hasta": fin.date().isoformat()}, "kpis": kpis,
            "por_mes": [{"mes": m, **por_mes[m], "dias_prom": (round(sum(dm[m]) / len(dm[m]), 1) if dm.get(m) else None)} for m in sorted(por_mes)], "causas": [{"problema": k, "ors": v, "pct": round(v / len(sel), 4)} for k, v in causas.most_common()],
            "equipos": equipos[:200], "curva_equipos": _curva(equipos, "atenciones"), "histograma_dias": _histograma(dias), "equipos_total": len(equipos), "equipos_80": n80, "equipos_pct_80": round(n80 / len(equipos), 3) if equipos else None,
            "refacciones": refs[:200], "curva_refacciones": _curva(refs, "unidades"), "refacciones_total": len(refs), "meses_xyz": n_m, "refacciones_80": sum(1 for r in refs if r["clase"] == "A"),
            "refacciones_de_equipos_a": refs_a[:100], "consumibles": cons[:tope], "pendientes": pend[:100], "pendientes_total": len(pend), "pendientes_por_estatus": dict(por_estatus),
            "pendientes_refacciones": pend_ref[:50], "meses_tendencia": meses6,
            "problemas": sorted({o["problema"] for o in todas}), "areas": sorted({o["area"] for o in todas})}


ALERTAS = {
    "cant_atipica": "Cantidad atípica: algún renglón trae más de 100 piezas",
    "sin_cantidad": "Algún renglón no trae cantidad (o está en cero): se contó como 1 pieza",
    "sin_importe": "Algún renglón no trae importe",
    "desc_varia": "El código se capturó con varias descripciones distintas",
    "precio_variable": "El precio unitario varía más de 10 veces entre ORs",
    "fuera_catalogo": "El código no está en el catálogo de refacciones",
    "desc_distinta": "La descripción capturada no coincide con la del catálogo",
}


def alertas_por_item(lineas: list) -> dict:
    """{codigo: [claves de alerta]} de las refacciones con algo raro en su captura. Siguen contando en todas las cifras; solo se marcan para revisarlas."""
    out, pu = defaultdict(set), defaultdict(list)
    for l in lineas:
        if l["tipo"] != "refaccion":
            continue
        it = l["item"]
        for a in l.get("alerta") or []:
            out[it].add(a)
        if l["cantidad"] > 100:
            out[it].add("cant_atipica")
        if l["importe"] <= 0:
            out[it].add("sin_importe")
        else:
            pu[it].append(l["importe"] / l["cantidad"])
    for it, v in pu.items():
        if len(v) >= 3 and max(v) / min(v) > 10:
            out[it].add("precio_variable")
    return {k: sorted(v) for k, v in out.items()}


def marcar_alertas(filas: list, alertas: dict, refs_cat: dict = None) -> int:
    """Agrega a cada fila de refaccion la lista `revisar` (textos). Con catalogo cargado tambien marca fuera de catalogo / descripcion distinta. Devuelve cuantas filas quedaron con alerta."""
    n = 0
    for f in filas:
        cl = list(alertas.get(f["item"], []))
        if refs_cat:
            k = norm(f["item"])
            if k not in refs_cat:
                cl.append("fuera_catalogo")
            else:
                dc, dx = (refs_cat.get(k) or "").strip().upper(), f.get("descripcion") or ""
                if dc and dx and norm(dc)[:12] != norm(dx)[:12]:
                    cl.append("desc_distinta")
        f["revisar"] = [ALERTAS[c] for c in cl]
        n += 1 if cl else 0
    return n


CORTES_DIAS = [(0, 7, "0 a 7"), (8, 15, "8 a 15"), (16, 30, "16 a 30"), (31, 60, "31 a 60"), (61, 90, "61 a 90"), (91, 10 ** 6, "más de 90")]


def _histograma(dias):
    return [{"rango": t, "ors": sum(1 for d in dias if a <= d <= b)} for a, b, t in CORTES_DIAS]


def _curva(filas, clave):
    """Curva de concentracion: acumulado de la metrica ordenada de mayor a menor (un punto por producto o refaccion)."""
    tot = sum(f[clave] for f in filas) or 1
    acum, out = 0.0, []
    for f in filas:
        acum += f[clave]
        out.append(round(acum / tot, 4))
    return out


def buscar(ors: dict, q: str, limite: int = 15) -> list:
    """Productos cuyo codigo o nombre coincide con lo escrito (sin importar guiones, espacios ni mayusculas); si nada coincide, los codigos mas parecidos."""
    nq = norm(q)
    if not nq:
        return []
    cuenta, nombre = Counter(), {}
    for o in ors.values():
        if o["equipo"] != "SIN-EQUIPO":
            cuenta[o["equipo"]] += 1
            nombre.setdefault(o["equipo"], o["equipo_nombre"])
    up = str(q).strip().upper()
    emp = [e for e in cuenta if e.startswith(nq)]
    con = [e for e in cuenta if nq in e and e not in emp]
    nom = [e for e in cuenta if e not in emp and e not in con and up in (nombre[e] or "").upper()]
    res = sorted(emp, key=lambda e: -cuenta[e]) + sorted(con, key=lambda e: -cuenta[e]) + sorted(nom, key=lambda e: -cuenta[e])
    parecidos = False
    if not res:
        res, parecidos = get_close_matches(nq, list(cuenta), n=5, cutoff=0.7), True
    return [{"equipo": e, "nombre": nombre[e], "ors": cuenta[e], "parecido": parecidos} for e in res[:limite]]


def _pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(round(p * (len(v) - 1))))] if v else None


def producto(ors: dict, lineas: list, sku: str, desde=None, hasta=None, refs_cat=None) -> dict:
    """Ficha completa de un producto: ORs asignadas, fallas y su clasificacion, refacciones usadas, tiempos de cierre, servicios realizados y la lista de ORs.
    Compara contra todos los productos del mismo periodo (promedio de cierre, % de defecto de fabrica y lugar en el 80/20)."""
    eq = norm(sku)
    mias_t = [o for o in ors.values() if o["equipo"] == eq]
    if not mias_t:
        return {"encontrado": False, "sugeridos": buscar(ors, sku)}
    ini = _fecha(desde)
    fin = _fecha(hasta).replace(hour=23, minute=59, second=59) if hasta else None
    en_periodo = lambda o: o["creada"] and (not ini or o["creada"] >= ini) and (not fin or o["creada"] <= fin)
    mias = [o for o in mias_t if en_periodo(o)]
    todas = [o for o in ors.values() if en_periodo(o)]
    at = [o for o in mias if o["grupo"] != "cancelado"]
    cer = [o for o in at if o["grupo"] == "cerrado"]
    dias = [o["dias_cierre"] for o in cer if o["dias_cierre"] is not None]
    g_dias = [o["dias_cierre"] for o in todas if o["grupo"] == "cerrado" and o["dias_cierre"] is not None]
    g_at = [o for o in todas if o["grupo"] != "cancelado" and o["equipo"] != "SIN-EQUIPO"]
    g_def = sum(1 for o in g_at if o["problema"] == "DEFECTO DE FÁBRICA")
    n_def = sum(1 for o in at if o["problema"] == "DEFECTO DE FÁBRICA")
    por_eq = Counter(o["equipo"] for o in g_at)
    orden = por_eq.most_common()
    tot = sum(por_eq.values()) or 1
    acum, lugar, clase, pct_prod = 0, None, None, None
    for i, (e, n) in enumerate(orden, 1):
        if e == eq:
            lugar, clase, pct_prod = i, ("A" if acum / tot < 0.8 else "B" if acum / tot < 0.95 else "C"), n / tot
            break
        acum += n
    ids = {o["id"] for o in at}
    por_or = defaultdict(list)
    for l in lineas:
        if l["or_id"] in ids:
            por_or[l["or_id"]].append(l)

    def agrupa(tipo, tope=None):
        g = defaultdict(lambda: {"unidades": 0.0, "importe": 0.0, "ors": set(), "desc": ""})
        for oid, ls in por_or.items():
            for l in ls:
                if l["tipo"] == tipo:
                    x = g[l["item"] if tipo != "servicio" else (l["descripcion"] or l["item"])]
                    x["unidades"] += l["cantidad"]; x["importe"] += l["importe"]; x["ors"].add(oid); x["desc"] = x["desc"] or l["descripcion"]
        filas = [{"item": k, "descripcion": v["desc"], "unidades": round(v["unidades"], 1), "ors": len(v["ors"]), "pct_atenciones": round(len(v["ors"]) / len(at), 3) if at else 0,
                  "importe": round(v["importe"], 2)} for k, v in g.items()]
        filas.sort(key=lambda r: (-r["ors"] if tipo == "servicio" else -r["unidades"], r["item"]))
        return filas[:tope] if tope else filas
    refs = agrupa("refaccion")
    _pareto(refs, "unidades")
    marcar_alertas(refs, alertas_por_item(lineas), refs_cat)
    cau = Counter(o["problema"] for o in at)
    causas = []
    for p, n in cau.most_common():
        dd = [o["dias_cierre"] for o in cer if o["problema"] == p and o["dias_cierre"] is not None]
        causas.append({"problema": p, "ors": n, "pct": round(n / len(at), 4), "dias_prom": round(sum(dd) / len(dd), 1) if dd else None})
    hist = _histograma(dias)
    mes = defaultdict(lambda: {"cerrado": 0, "abierto": 0, "cancelado": 0})
    for o in mias:
        mes[_mes(o["creada"])][o["grupo"]] += 1
    hoy = datetime.now()
    lista = []
    for o in sorted(mias, key=lambda o: o["creada"], reverse=True)[:300]:
        ls = por_or.get(o["id"], [])
        lista.append({"or": o["id"], "creada": o["creada"].date().isoformat(), "cierre": o["cierre"].date().isoformat() if o["cierre"] else None, "estatus": o["estatus"], "area": o["area"],
                      "problema": o["problema"], "dias": o["dias_cierre"] if o["grupo"] == "cerrado" else (hoy - o["creada"]).days if o["grupo"] == "abierto" else None,
                      "servicios": [l["descripcion"] or l["item"] for l in ls if l["tipo"] == "servicio"], "refacciones": [{"item": l["item"], "cantidad": l["cantidad"]} for l in ls if l["tipo"] == "refaccion"],
                      "estado": o["estado_origen"], "cliente": o["cliente"], "resolucion": o["resolucion"]})
    nombre = next((o["equipo_nombre"] for o in mias_t if o["equipo_nombre"]), "")
    unid = sum(r["unidades"] for r in refs)
    return {"encontrado": True, "equipo": eq, "nombre": nombre, "primera_or": min(o["creada"] for o in mias_t).date().isoformat(), "ultima_or": max(o["creada"] for o in mias_t).date().isoformat(),
            "periodo": {"desde": ini.date().isoformat() if ini else None, "hasta": fin.date().isoformat() if fin else None},
            "kpis": {"ors_asignadas": len(mias), "atenciones": len(at), "cerradas": len(cer), "abiertas": sum(1 for o in at if o["grupo"] == "abierto"), "canceladas": len(mias) - len(at),
                     "tasa_cierre": round(len(cer) / len(at), 4) if at else None, "dias_prom": round(sum(dias) / len(dias), 1) if dias else None, "dias_mediana": _pct(dias, 0.5),
                     "dias_p90": _pct(dias, 0.9), "dias_max": max(dias) if dias else None, "dias_min": min(dias) if dias else None, "dias_prom_general": round(sum(g_dias) / len(g_dias), 1) if g_dias else None,
                     "pct_defecto": round(n_def / len(at), 4) if at else None, "pct_defecto_general": round(g_def / len(g_at), 4) if g_at else None,
                     "lugar": lugar, "de_productos": len(por_eq), "clase": clase, "pct_del_total": round(pct_prod, 4) if pct_prod else None,
                     "refacciones_unidades": round(unid, 1), "refacciones_por_atencion": round(unid / len(at), 2) if at else None, "refacciones_importe": round(sum(r["importe"] for r in refs), 2),
                     "servicio_importe": round(sum(r["importe"] for r in agrupa("servicio")), 2), "reincidencias": cau.get("REINCIDENCIA", 0), "ors_con_refacciones": sum(1 for oid in ids if any(l["tipo"] == "refaccion" for l in por_or.get(oid, [])))},
            "causas": causas, "servicios": agrupa("servicio", 15), "refacciones": refs[:60], "refacciones_total": len(refs), "refs_con_alerta": sum(1 for r_ in refs if r_["revisar"]), "consumibles": agrupa("consumible", 10), "histograma_dias": hist,
            "por_mes": [{"mes": m, **mes[m]} for m in sorted(mes)], "estados": [{"estado": k or "Sin dato", "ors": n} for k, n in Counter(o["estado_origen"] for o in at).most_common(6)],
            "clientes": [{"cliente": k or "Sin dato", "ors": n} for k, n in Counter(o["cliente"] for o in at).most_common(6)], "ors": lista, "ors_mostradas": len(lista),
            "aviso_serie": "La base no trae número de serie: se cuentan las veces que el modelo recibió atención, no las de una unidad en particular."}


def validar_catalogos(ors: dict, lineas: list, equipos_cat: dict, refs_cat: dict) -> dict:
    """Compara lo capturado contra los catalogos del sistema para encontrar errores de captura.
    equipos_cat / refs_cat: {codigo_normalizado: descripcion}. Sugiere el codigo mas parecido cuando no existe."""
    ors_por_eq = Counter()
    for o in ors.values():
        ors_por_eq[o["equipo"]] += 1
    nombres_eq = list(equipos_cat)
    eq_mal = []
    for eq, n in ors_por_eq.most_common():
        if eq == "SIN-EQUIPO" or norm(eq) in equipos_cat:
            continue
        sug = get_close_matches(norm(eq), nombres_eq, n=1, cutoff=0.8)
        eq_mal.append({"codigo": eq, "ors": n, "sugerido": sug[0] if sug else "", "descripcion_sugerida": equipos_cat.get(sug[0], "") if sug else ""})
    cat_ref = list(refs_cat)
    cont = defaultdict(lambda: {"ors": set(), "unidades": 0.0, "desc": ""})
    for l in lineas:
        if l["tipo"] != "refaccion":
            continue
        x = cont[l["item"]]; x["ors"].add(l["or_id"]); x["unidades"] += l["cantidad"]; x["desc"] = x["desc"] or l["descripcion"]
    ref_mal, desc_dif = [], []
    for it, x in cont.items():
        k = norm(it)
        if k not in refs_cat:
            sug = get_close_matches(k, cat_ref, n=1, cutoff=0.85)
            ref_mal.append({"codigo": it, "descripcion": x["desc"], "ors": len(x["ors"]), "unidades": round(x["unidades"], 1), "sugerido": sug[0] if sug else "",
                            "descripcion_sugerida": refs_cat.get(sug[0], "") if sug else ""})
        else:
            dc = (refs_cat.get(k) or "").strip().upper()
            if dc and x["desc"] and norm(dc)[:12] != norm(x["desc"])[:12]:
                desc_dif.append({"codigo": it, "capturada": x["desc"], "catalogo": refs_cat[k], "ors": len(x["ors"])})
    ref_mal.sort(key=lambda r: -r["ors"]); desc_dif.sort(key=lambda r: -r["ors"])
    return {"equipos_fuera_de_catalogo": eq_mal[:200], "refacciones_fuera_de_catalogo": ref_mal[:300], "descripcion_distinta": desc_dif[:200],
            "resumen": {"equipos_revisados": len(ors_por_eq), "equipos_fuera": len(eq_mal), "refacciones_revisadas": len(cont), "refacciones_fuera": len(ref_mal), "descripciones_distintas": len(desc_dif)}}



# ---- Politica de captura GUI-ECO-SYG-003 (matriz tecnica): lo que se puede verificar con las columnas de la base ----
ORIGENES = {"DIST-TICKET": "DIST", "DIST-TIKET": "DIST", "CF-TICKET": "CF", "REM-TICKET": "REM", "DEV": "DEV", "DEV-ECOM": "DEV", "DEV-ESP": "DEV", "INT": "INT", "SAT-FUN": "SAT", "CORTESIA": "COR", "MKT": "MKT"}
TIPOS_POR_ORIGEN = {"DIST": {"DEFECTO DE FÁBRICA", "REPARACIÓN CON COSTO"}, "CF": {"DEFECTO DE FÁBRICA", "REPARACIÓN CON COSTO"}, "REM": {"DAÑO DE PAQUETERÍA", "MERCANCÍA INCOMPLETA"},
                    "INT": {"REHABILITACIÓN", "DESPIECE", "ACTIVACIÓN", "REVISIÓN DE FUNCIONAMIENTO", "ENSAMBLE", "ATENCIÓN EN SITIO"}}
TIPOS_CON_TICKET = {"DEFECTO DE FÁBRICA", "REPARACIÓN CON COSTO", "DAÑO DE PAQUETERÍA", "MERCANCÍA INCOMPLETA"}
REGLAS = {"origen_no_estandar": "El origen (Etiqueta) no es uno de los prefijos de la política (trae un nombre, un texto libre o está vacío)",
          "tipo_no_corresponde": "El tipo de problema no corresponde al origen según la matriz de captura",
          "falta_ticket": "Debe traer ticket de plataforma y no lo trae (o no es un folio KMX válido)",
          "cerrada_sin_resolucion": "OR cerrada sin resolución capturada"}


def politica(ors: dict, desde=None) -> dict:
    """Revisa cada OR contra la politica de captura. Solo marca para revision; no cambia ninguna cifra del reporte."""
    if desde:
        ors = {k: o for k, o in ors.items() if o.get("creada") and o["creada"].date().isoformat() >= desde}
    cuenta, lista = Counter(), []
    variante = 0
    por_origen = Counter()
    for o in ors.values():
        og, pr = o.get("origen", ""), o.get("problema", "")
        fam = ORIGENES.get(og)
        por_origen[og or "(vacío)"] += 1
        fallas = []
        if not fam:
            fallas.append(("origen_no_estandar", og or "(vacío)"))
        else:
            if og == "DIST-TIKET":
                variante += 1
            if fam in TIPOS_POR_ORIGEN and pr and pr not in TIPOS_POR_ORIGEN[fam]:
                fallas.append(("tipo_no_corresponde", f"{og} con {pr}"))
        if (fam in ("DIST", "CF", "REM") or pr in TIPOS_CON_TICKET) and not o.get("ticket"):
            fallas.append(("falta_ticket", f"{og or '(sin origen)'} / {pr}"))
        if o.get("grupo") == "cerrado" and len((o.get("resolucion") or "").strip()) < 10:
            fallas.append(("cerrada_sin_resolucion", ""))
        for r, det in fallas:
            cuenta[r] += 1
            lista.append({"or": o["id"], "regla": r, "detalle": det, "origen": og, "problema": pr, "estatus": o.get("estatus", ""), "equipo": o.get("equipo", ""), "creada": o["creada"].date().isoformat() if o.get("creada") else ""})
    con_falla = len({x["or"] for x in lista})
    lista.sort(key=lambda x: x["creada"], reverse=True)
    return {"ors": len(ors), "ors_con_observacion": con_falla, "pct_con_observacion": round(con_falla / len(ors), 4) if ors else 0,
            "reglas": [{"regla": r, "texto": t, "ors": cuenta.get(r, 0)} for r, t in REGLAS.items()],
            "origenes": [{"origen": k, "ors": v, "estandar": k in ORIGENES} for k, v in por_origen.most_common(20)],
            "variante_dist_tiket": variante, "lista": lista[:500],
            "nota": "Política GUI-ECO-SYG-003. El origen DIST-TIKET (con una sola C) es como se captura hoy en SAP; la política lo escribe DIST-TICKET. Se acepta como válido y se cuenta aparte."}
