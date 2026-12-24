"""Inventario: desempeno del equipo que cuenta (por persona y del area). Funcion pura, solo lectura.

Que mide por persona:
  - volumen: ubicaciones, renglones y piezas contados;
  - ritmo: ubicaciones y renglones por hora de trabajo activo (se descuentan huecos largos y las pausas del conteo);
  - exactitud: de sus capturas que se pudieron contrastar (hubo reconteo o decision del supervisor), cuantas coinciden con el valor final;
  - coincidencia con el sistema en su primera captura (sin diferencia contra lo esperado).
La exactitud contra el valor final solo se calcula donde hay contraste: un renglon que nadie recontó no se cuenta como acierto
(seria circular), se reporta aparte como "sin contraste"."""
from collections import defaultdict
from statistics import median

from services.inv_core import EPS, r1, r2, txt

HUECO_MAX_MIN = 20      # mas de esto entre dos capturas seguidas = descanso o cambio de tarea, no cuenta como trabajo
MIN_MUESTRA_MIN = 10    # minutos activos minimos para dar ritmo por hora
MIN_MUESTRA_UBIC = 3


def _solape_min(a, b, pausas):
    """Minutos de [a, b] que caen dentro de pausas del conteo."""
    t = 0.0
    for p0, p1 in pausas:
        lo, hi = max(a, p0), min(b, p1)
        if hi > lo: t += (hi - lo).total_seconds() / 60
    return t


def _tiempo_activo(marcas, pausas, hueco=HUECO_MAX_MIN):
    """marcas: datetimes de capturas de una persona. Devuelve (minutos activos, sesiones)."""
    ms = sorted(set(marcas))
    if len(ms) < 2: return 0.0, (1 if ms else 0)
    sesiones, total, dentro = 1, 0.0, []
    for a, b in zip(ms, ms[1:]):
        g = (b - a).total_seconds() / 60 - _solape_min(a, b, pausas)
        if g > hueco: sesiones += 1; continue
        g = max(g, 0.0); total += g; dentro.append(g)
    credito = median(dentro) if dentro else 0.0          # la primera ubicacion de cada sesion tambien llevo tiempo
    return total + credito * sesiones, sesiones


def capturas_de(ubs, lineas, rondas):
    """Todas las capturas de conteo (no decisiones): dict (codigo, producto, ronda) -> {contado, por, fecha, esperado}."""
    esp = {(txt(l.codigo), txt(l.producto)): (l.esperado or 0) for l in lineas}
    ub_estado = {txt(u.codigo): (u.estado, u.ronda or 1) for u in ubs}
    cap = {}
    for r in rondas:
        if not txt(r.ronda).isdigit() or r.contado is None or r.anulada: continue
        k = (txt(r.codigo), txt(r.producto), int(r.ronda))
        cap[k] = {"contado": r.contado, "por": txt(r.contado_por).lower(), "fecha": r.fecha_conteo, "esperado": esp.get(k[:2], 0)}
    for l in lineas:
        est, rn = ub_estado.get(txt(l.codigo), ("", 1))
        if l.contado is None or est != "contada": continue      # en reconteo la linea aun guarda la ronda anterior (ya esta en rondas)
        k = (txt(l.codigo), txt(l.producto), int(rn))
        if k not in cap: cap[k] = {"contado": l.contado, "por": txt(l.contado_por).lower(), "fecha": l.fecha_conteo, "esperado": l.esperado or 0}
    return cap


def valores_finales(lineas, rondas, cap):
    """(codigo, producto) -> (valor final, origen). Decision del supervisor si existe; si no, la ultima captura. Solo hay contraste si hay mas de una fuente."""
    fin = {}
    for r in rondas:
        if txt(r.ronda) == "final" and not r.anulada and r.contado is not None: fin[(txt(r.codigo), txt(r.producto))] = r.contado
    por = defaultdict(list)
    for (cod, prod, rn), c in cap.items(): por[(cod, prod)].append((rn, c))
    out = {}
    for k, caps in por.items():
        caps.sort(key=lambda x: x[0])
        if k in fin: out[k] = (fin[k], "decision", len(caps))
        elif len(caps) > 1: out[k] = (caps[-1][1]["contado"], "reconteo", len(caps))
        else: out[k] = (caps[0][1]["contado"], "unica", 1)
    return out


def calcular_desempeno(ubs, lineas, rondas, pausas):
    """pausas: lista de (inicio, fin) datetimes. Devuelve {resumen, personas, por_dia, notas}."""
    cap = capturas_de(ubs, lineas, rondas)
    fin = valores_finales(lineas, rondas, cap)
    P = defaultdict(lambda: {"ubs": set(), "renglones": 0, "piezas": 0.0, "marcas": [], "contrast": 0, "aciertos": 0, "sin_contraste": 0,
                             "recuentos": 0, "primera": 0, "primera_ok": 0, "errores": [], "dias": set()})
    por_dia = defaultdict(lambda: {"ubs": set(), "renglones": 0})
    for (cod, prod, rn), c in cap.items():
        who = c["por"] or "(sin dato)"; p = P[who]
        p["ubs"].add(cod); p["renglones"] += 1; p["piezas"] += c["contado"] or 0
        if c["fecha"]: p["marcas"].append(c["fecha"]); p["dias"].add(c["fecha"].date()); d = por_dia[c["fecha"].date()]; d["ubs"].add((who, cod)); d["renglones"] += 1
        if rn > 1: p["recuentos"] += 1
        if rn == 1:
            p["primera"] += 1
            if abs((c["contado"] or 0) - (c["esperado"] or 0)) <= EPS: p["primera_ok"] += 1
        f = fin.get((cod, prod))
        if not f or f[1] == "unica": p["sin_contraste"] += 1; continue
        p["contrast"] += 1
        if abs((c["contado"] or 0) - f[0]) <= EPS: p["aciertos"] += 1
        else: p["errores"].append({"ubicacion": cod, "producto": prod, "ronda": rn, "contado": c["contado"], "final": f[0], "origen": f[1]})
    personas = []
    for who, p in P.items():
        act, ses = _tiempo_activo(p["marcas"], pausas)
        u = len(p["ubs"])
        muestra = act >= MIN_MUESTRA_MIN and u >= MIN_MUESTRA_UBIC
        personas.append({
            "persona": who, "ubicaciones": u, "renglones": p["renglones"], "piezas": r1(p["piezas"]),
            "minutos_activos": r1(act), "sesiones": ses, "dias": len(p["dias"]),
            "ubic_hora": r1(u * 60 / act) if muestra else None, "renglones_hora": r1(p["renglones"] * 60 / act) if muestra else None,
            "contrastadas": p["contrast"], "aciertos": p["aciertos"], "errores": p["contrast"] - p["aciertos"], "sin_contraste": p["sin_contraste"],
            "exactitud_pct": r1(p["aciertos"] * 100 / p["contrast"]) if p["contrast"] else None,
            "recuentos_hechos": p["recuentos"],
            "primera_captura": p["primera"], "primera_sin_dif_pct": r1(p["primera_ok"] * 100 / p["primera"]) if p["primera"] else None,
            "primero": min(p["marcas"]).isoformat(timespec="minutes") if p["marcas"] else "", "ultimo": max(p["marcas"]).isoformat(timespec="minutes") if p["marcas"] else "",
            "detalle_errores": p["errores"][:1000]})
    personas.sort(key=lambda x: (-x["ubicaciones"], x["persona"]))
    # area
    tot_u = len({txt(u.codigo) for u in ubs if u.estado == "contada" or (u.ronda or 1) > 1})
    rondas_por_ubic = defaultdict(int)
    for (cod, _, rn) in cap: rondas_por_ubic[cod] = max(rondas_por_ubic[cod], rn)
    con_reco = sum(1 for v in rondas_por_ubic.values() if v > 1)
    contr = sum(x["contrastadas"] for x in personas); ac = sum(x["aciertos"] for x in personas)
    act_tot = sum(x["minutos_activos"] for x in personas); ub_tot = sum(x["ubicaciones"] for x in personas if x["ubic_hora"] is not None)
    act_m = sum(x["minutos_activos"] for x in personas if x["ubic_hora"] is not None)
    pr = sum(x["primera_captura"] for x in personas); pk = sum(x["primera_sin_dif_pct"] * x["primera_captura"] / 100 for x in personas if x["primera_sin_dif_pct"] is not None)
    dias = [{"fecha": d.isoformat(), "ubicaciones": len({c for _, c in v["ubs"]}), "contadores": len({w for w, _ in v["ubs"]}), "renglones": v["renglones"]} for d, v in sorted(por_dia.items())]
    resumen = {"contadores": len([x for x in personas if x["persona"] != "(sin dato)"]), "ubicaciones_con_captura": len(rondas_por_ubic), "ubicaciones_con_reconteo": con_reco,
               "reconteo_pct": r1(con_reco * 100 / len(rondas_por_ubic)) if rondas_por_ubic else 0.0,
               "exactitud_equipo_pct": r1(ac * 100 / contr) if contr else None, "capturas_contrastadas": contr,
               "primera_sin_dif_pct": r1(pk * 100 / pr) if pr else None,
               "horas_activas": r2(act_tot / 60), "ubic_hora_equipo": r1(ub_tot * 60 / act_m) if act_m else None,
               "minutos_pausado": r1(sum((b - a).total_seconds() / 60 for a, b in pausas)), "ubicaciones_totales_conteo": tot_u}
    notas = ["El ritmo cuenta solo tiempo de trabajo: entre dos capturas seguidas de la misma persona, mas de %d min se toma como descanso, y se descuentan las pausas del conteo." % HUECO_MAX_MIN,
             "La exactitud compara cada captura con el valor final (decision del supervisor o ultimo reconteo). Lo que nadie recontó se muestra como 'sin contraste' y no cuenta como acierto.",
             "Una diferencia contra el sistema no es un error de quien conto: puede ser un faltante real. Por eso la medida de calidad es contra el valor final, no contra Odoo.",
             "Con menos de %d min activos o %d ubicaciones no se da ritmo por hora (muestra chica)." % (MIN_MUESTRA_MIN, MIN_MUESTRA_UBIC)]
    return {"resumen": resumen, "personas": personas, "por_dia": dias, "notas": notas}
