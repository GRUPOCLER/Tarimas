"""Reporte narrativo: conjunto de periodos (meses) comparado contra el periodo anterior y/o el mismo periodo del anio anterior,
con mensajes escritos para Direccion General (dg), Direccion Comercial (dc) o vendedor (vend).
Estructura de cada mensaje: situacion -> que cambio -> por que -> que hacer (titular con la conclusion primero)."""
import calendar
import re
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import Meta, Usuario
from ventas.auth import usuario_actual
from ventas.services import ventas
from ventas.routers.analitica import _base, _cargar
from ventas.services import contexto as cx
from ventas.services.contexto import RE_PER

router = APIRouter()
MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
CORTO = [m[:3] for m in MESES]
COMP = {"anterior": "el periodo anterior", "anio": "el mismo periodo del año anterior"}


_idx, _per, _shift = cx.idx, cx.per, cx.shift


def _etq(ps):
    """Texto corto del conjunto de periodos."""
    ps = sorted(ps)
    if len(ps) == 1:
        return f"{MESES[int(ps[0][5:7]) - 1]} {ps[0][:4]}"
    contiguo = _idx(ps[-1]) - _idx(ps[0]) + 1 == len(ps)
    a, b = ps[0], ps[-1]
    if contiguo:
        if a[:4] == b[:4]:
            return f"{CORTO[int(a[5:7]) - 1]} a {CORTO[int(b[5:7]) - 1]} {b[:4]}"
        return f"{CORTO[int(a[5:7]) - 1]} {a[:4]} a {CORTO[int(b[5:7]) - 1]} {b[:4]}"
    return ", ".join(f"{CORTO[int(x[5:7]) - 1]} {x[2:4]}" for x in ps)


def _m(x):
    s = "-" if x < 0 else ""
    x = abs(x)
    return f"{s}${x / 1e6:,.1f} M" if x >= 1_000_000 else f"{s}${x:,.0f}"


def _p(x): return f"{abs(x):.1%}" if abs(x) < 0.1 else f"{abs(x):.0%}"
def _pl(n, uno, varios): return f"{n} {uno if n == 1 else varios}"
def _var(a, b): return round(a / b - 1, 4) if b else None


def _sumar(res_m, periodos):
    out = {"monto": 0.0, "piezas": 0.0, "vend": defaultdict(lambda: {"monto": 0.0, "piezas": 0.0}), "eq": defaultdict(float), "div": defaultdict(float),
           "marca": defaultdict(float), "cli": {}, "princ": defaultdict(lambda: defaultdict(float))}
    for per in periodos:
        res = res_m[per]
        for nv, v in res["vendedores"].items():
            out["monto"] += v["monto"]; out["piezas"] += v["piezas"]
            out["vend"][nv]["monto"] += v["monto"]; out["vend"][nv]["piezas"] += v["piezas"]
            for d, x in v["divisiones"].items(): out["div"][d] += x["monto"]
            for mk, x in v["marcas"].items(): out["marca"][mk] += x["monto"]
            for cid, c in v["clientes"].items():
                f = out["cli"].setdefault(cid, {"cliente": c["cliente"], "zona": ventas.zona_de(c.get("etiquetas", [])), "monto": 0.0, "vend": set()})
                f["monto"] += c["monto"]
                if c["monto"] > 0: f["vend"].add(nv)
        for ne, e in res["equipos"].items():
            out["eq"][ne] += e["monto"]
            for nv, x in e["vendedores"].items(): out["princ"][nv][ne] += x["monto"]
    return out


def _top_delta(act, base, n=1, positivo=True):
    """Claves con mayor aumento (positivo) o mayor caida entre dos dicts clave->monto."""
    d = {k: act.get(k, 0.0) - base.get(k, 0.0) for k in set(act) | set(base)}
    r = sorted(((k, v) for k, v in d.items() if (v > 0 if positivo else v < 0)), key=lambda kv: -kv[1] if positivo else kv[1])
    return r[:n]


@router.get("/reporte")
async def reporte(periodos: str, comparar: str = "anterior,anio", audiencia: str = "dg", vendedor: str = None, equipo: str = None,
                  notas_credito: bool = True, db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    P = sorted({x.strip() for x in periodos.split(",") if x.strip()})
    if not P or any(not RE_PER.match(x) for x in P):
        raise HTTPException(400, "Indica los periodos como AAAA-MM separados por coma.")
    if len(P) > 12:
        raise HTTPException(400, "Elige máximo 12 meses.")
    if audiencia not in ("dg", "dc", "vend"):
        raise HTTPException(400, "Audiencia inválida.")
    if u.rol == "vendedor":
        audiencia, equipo = "vend", None
    if audiencia == "vend" and u.rol != "vendedor" and not vendedor:
        raise HTTPException(400, "Elige un vendedor para el reporte de vendedor.")
    vendedor, cat, reglas = await _base(db, u, P[-1], vendedor)
    span = _idx(P[-1]) - _idx(P[0]) + 1
    claves = [c for c in dict.fromkeys(x.strip() for x in comparar.split(",")) if c in COMP]
    sets = {c: sorted(_shift(x, -span if c == "anterior" else -12) for x in P) for c in claves}
    todos = sorted(set(P).union(*[set(v) for v in sets.values()]))
    lineas_m = await _cargar(todos, vendedor, notas_credito, None if u.rol == "vendedor" else equipo)
    res_m = {per: ventas.calcular(lineas_m[per], cat, reglas) for per in todos}
    A = _sumar(res_m, P)
    B = {c: _sumar(res_m, sets[c]) for c in claves}
    prim = claves[0] if claves else None
    Bp = B[prim] if prim else None
    etq, etq_c = _etq(P), {c: _etq(sets[c]) for c in claves}

    # Meta del periodo (suma de las metas mensuales de los vendedores del alcance)
    metas = (await db.execute(select(Meta).where(Meta.periodo.in_(P)))).scalars().all()
    nombres_alcance = {vendedor} if vendedor else (set(A["vend"]) if equipo else None)
    meta = sum(float(x.monto) for x in metas if nombres_alcance is None or x.vendedor in nombres_alcance)
    meta_v = defaultdict(float)
    for x in metas: meta_v[x.vendedor] += float(x.monto)
    V = A["monto"]
    cump = V / meta if meta else None

    hoy = datetime.now(ZoneInfo("America/Mexico_City"))
    en_curso = _per(hoy.year * 12 + hoy.month - 1) in P
    dia, dias = hoy.day, calendar.monthrange(hoy.year, hoy.month)[1]

    # Clientes
    cli_a = {k: v for k, v in A["cli"].items() if v["monto"] > 0}
    cli_p = {k: v for k, v in Bp["cli"].items() if v["monto"] > 0} if Bp else {}
    perdidos = sorted([{"cliente": v["cliente"], "zona": v["zona"], "monto_base": round(v["monto"], 2), "vendedor": ", ".join(sorted(v["vend"])) or "-"}
                       for k, v in cli_p.items() if k not in cli_a], key=lambda r: -r["monto_base"])
    nuevos = sorted([{"cliente": v["cliente"], "zona": v["zona"], "monto": round(v["monto"], 2), "vendedor": ", ".join(sorted(v["vend"])) or "-"}
                     for k, v in cli_a.items() if Bp and k not in cli_p], key=lambda r: -r["monto"])
    camb = []
    for k, v in cli_a.items():
        if k in cli_p:
            camb.append({"cliente": v["cliente"], "zona": v["zona"], "monto": round(v["monto"], 2), "monto_base": round(cli_p[k]["monto"], 2),
                         "delta": round(v["monto"] - cli_p[k]["monto"], 2), "vendedor": ", ".join(sorted(v["vend"])) or "-"})
    suben = sorted([c for c in camb if c["delta"] > 0], key=lambda c: -c["delta"])[:8]
    bajan = sorted([c for c in camb if c["delta"] < 0], key=lambda c: c["delta"])[:8]
    top5 = sorted(cli_a.values(), key=lambda c: -c["monto"])[:5]
    conc5 = sum(c["monto"] for c in top5) / V if V > 0 else 0
    monto_perdido = sum(r["monto_base"] for r in perdidos)

    # Tablas por dimension
    def tabla(clave_dim, extra=None):
        out = []
        for k in set(A[clave_dim]) | {k for c in claves for k in B[c][clave_dim]}:
            val = lambda S: (S[clave_dim][k]["monto"] if isinstance(S[clave_dim].get(k), dict) else S[clave_dim].get(k, 0.0)) if k in S[clave_dim] else 0.0
            a = val(A)
            fila = {"nombre": k, "monto": round(a, 2), "pct": round(a / V, 4) if V > 0 else None, "comp": {c: {"monto": round(val(B[c]), 2), "var": _var(a, val(B[c]))} for c in claves}}
            if extra: fila.update(extra(k, a))
            out.append(fila)
        return sorted(out, key=lambda r: -r["monto"])
    principal = {nv: max(d, key=d.get) for nv, d in A["princ"].items() if d}
    def extra_v(k, a):
        mt = meta_v.get(k, 0.0)
        return {"equipo": principal.get(k, ventas.SIN_EQUIPO), "meta": round(mt, 2) if mt else None, "cumplimiento": round(a / mt, 4) if mt else None}
    t_vend = tabla("vend", extra_v)
    eq_meta = defaultdict(float)
    for nv, mt in meta_v.items(): eq_meta[principal.get(nv, ventas.SIN_EQUIPO)] += mt
    t_eq = tabla("eq", lambda k, a: {"meta": round(eq_meta[k], 2) if eq_meta.get(k) else None, "cumplimiento": round(a / eq_meta[k], 4) if eq_meta.get(k) else None})
    t_div, t_marca = tabla("div"), tabla("marca")
    # Serie mensual alineada
    serie = []
    for p in P:
        fila = {"periodo": p, "monto": round(res_m[p] and sum(v["monto"] for v in res_m[p]["vendedores"].values()), 2)}
        for c in claves:
            q = _shift(p, -span if c == "anterior" else -12)
            fila[c] = round(sum(v["monto"] for v in res_m[q]["vendedores"].values()), 2)
        serie.append(fila)

    # Puente de variacion contra la comparacion principal
    puente = None
    if prim:
        dimension = {"dg": ("división", A["div"], Bp["div"]), "dc": ("vendedor", {k: v["monto"] for k, v in A["vend"].items()}, {k: v["monto"] for k, v in Bp["vend"].items()}),
                     "vend": ("cliente", {v["cliente"]: v["monto"] for v in A["cli"].values()}, {v["cliente"]: v["monto"] for v in Bp["cli"].values()})}[audiencia]
        deltas = {k: dimension[1].get(k, 0.0) - dimension[2].get(k, 0.0) for k in set(dimension[1]) | set(dimension[2])}
        orden = sorted(deltas.items(), key=lambda kv: -abs(kv[1]))
        pasos = [{"nombre": k, "delta": round(v, 2)} for k, v in orden[:5] if round(v, 2) != 0]
        resto = sum(v for _, v in orden[5:])
        if abs(resto) >= 1: pasos.append({"nombre": "Otros", "delta": round(resto, 2)})
        puente = {"dimension": dimension[0], "base": round(Bp["monto"], 2), "base_etiqueta": etq_c[prim], "final": round(V, 2), "final_etiqueta": etq, "pasos": pasos}

    # ---------------- Narrativa ----------------
    d_p = V - Bp["monto"] if prim else None
    v_p = _var(V, Bp["monto"]) if prim else None
    alcance = vendedor or equipo or "Todo el equipo comercial"
    que_comp = COMP.get(prim, "")
    kpis = [{"clave": "venta", "titulo": "Venta sin IVA", "valor": round(V, 2), "tipo": "dinero", "deltas": {c: _var(V, B[c]["monto"]) for c in claves}},
            {"clave": "meta", "titulo": "Cumplimiento de meta", "valor": round(cump, 4) if cump is not None else None, "tipo": "porcentaje",
             "nota": f"Meta {_m(meta)}" if meta else "Sin meta cargada para estos meses"},
            {"clave": "clientes", "titulo": "Clientes con compra", "valor": len(cli_a), "tipo": "numero",
             "deltas": {c: _var(len(cli_a), sum(1 for v in B[c]["cli"].values() if v["monto"] > 0)) for c in claves}},
            {"clave": "piezas", "titulo": "Piezas (sin flete)", "valor": round(A["piezas"], 2), "tipo": "numero", "deltas": {c: _var(A["piezas"], B[c]["piezas"]) for c in claves}}]
    if audiencia != "vend":
        kpis.append({"clave": "nuevos_perdidos", "titulo": "Clientes nuevos / perdidos", "valor": f"{len(nuevos)} / {len(perdidos)}", "tipo": "texto",
                     "nota": f"Frente a {que_comp}" if prim else ""})
    mensajes, acciones = [], []
    suben_div = _top_delta(A["div"], Bp["div"] if Bp else {}, 1, True) if Bp else []
    bajan_div = _top_delta(A["div"], Bp["div"] if Bp else {}, 1, False) if Bp else []
    suben_eq = _top_delta(A["eq"], Bp["eq"], 1, True) if Bp else []
    bajan_eq = _top_delta(A["eq"], Bp["eq"], 1, False) if Bp else []
    vs = {k: v["monto"] for k, v in A["vend"].items()}
    vb = {k: v["monto"] for k, v in Bp["vend"].items()} if Bp else {}
    suben_v, bajan_v = (_top_delta(vs, vb, 1, True), _top_delta(vs, vb, 1, False)) if Bp else ([], [])
    bajo_meta = [r for r in t_vend if r["cumplimiento"] is not None and r["cumplimiento"] < 0.8]
    en_riesgo = [r for r in t_vend if r["cumplimiento"] is not None and 0.8 <= r["cumplimiento"] < 1.0]
    cumplidos = [r for r in t_vend if r["cumplimiento"] is not None and r["cumplimiento"] >= 1.0]

    def titular_base():
        if prim:
            if v_p is None or abs(v_p) < 0.01:
                t = f"Nos mantuvimos estables: vendimos {_m(V)} en {etq} frente a {_m(Bp['monto'])} en {etq_c[prim]}"
            else:
                t = f"{'Crecimos' if v_p >= 0 else 'Caímos'} {_p(v_p)}: vendimos {_m(V)} en {etq} frente a {_m(Bp['monto'])} en {etq_c[prim]}"
        else:
            t = f"Vendimos {_m(V)} en {etq}"
        if meta: t += f", {cump:.0%} de la meta de {_m(meta)}"
        return t

    if audiencia == "dg":
        titular = titular_base()
        resumen = (f"Venta sin IVA de {etq}, {'con' if prim else 'sin'} comparación" + (f" contra {que_comp} ({etq_c[prim]})" if prim else "") +
                   (f". El cierre de meta va en {cump:.0%}." if meta else ". Aún no hay meta cargada para estos meses."))
        if prim:
            partes = []
            if suben_div: partes.append(f"{suben_div[0][0]} aportó {_m(suben_div[0][1])} más")
            if bajan_div: partes.append(f"{bajan_div[0][0]} restó {_m(abs(bajan_div[0][1]))}")
            mensajes.append({"id": "causa", "titulo": "Qué explica el cambio", "tipo": "bien" if (v_p or 0) >= 0 else "alerta",
                             "texto": ("; ".join(partes) + "." if partes else "No hubo cambios relevantes por división.") +
                                      (f" Por equipo, {suben_eq[0][0]} es el que más sumó ({_m(suben_eq[0][1])})." if suben_eq else "") +
                                      (f" {bajan_eq[0][0]} es el que más cayó ({_m(abs(bajan_eq[0][1]))})." if bajan_eq else "")})
        riesgo = []
        if perdidos: riesgo.append(f"{_pl(len(perdidos), 'cliente que compró', 'clientes que compraron')} {_m(monto_perdido)} en {etq_c[prim]} no {'compró' if len(perdidos) == 1 else 'compraron'} en {etq}")
        if V > 0: riesgo.append(f"los 5 clientes principales concentran {conc5:.0%} de la venta")
        if bajo_meta: riesgo.append(f"{_pl(len(bajo_meta), 'vendedor está', 'vendedores están')} por debajo de 80% de su meta")
        mensajes.append({"id": "riesgo", "titulo": "Dónde está el riesgo", "tipo": "alerta" if (perdidos or bajo_meta or conc5 > 0.4) else "bien",
                         "texto": ("; ".join(riesgo).capitalize() + ".") if riesgo else "Sin riesgos relevantes con los datos del periodo."})
        decide = []
        if perdidos: decide.append(f"Activar la recuperación de {_pl(len(perdidos), 'cliente', 'clientes')} (hasta {_m(monto_perdido)} por periodo)")
        if bajan_div: decide.append(f"Revisar causa y plan en {bajan_div[0][0]}")
        if bajo_meta: decide.append(f"Acordar un plan con {', '.join(r['nombre'] for r in bajo_meta[:3])}")
        mensajes.append({"id": "decision", "titulo": "Qué necesitamos decidir", "tipo": "info",
                         "texto": ("; ".join(decide) + ".") if decide else "Mantener el rumbo; no hay decisiones urgentes."})
        for d_ in decide: acciones.append({"quien": "Dirección", "que": d_, "valor": None})
    elif audiencia == "dc":
        mejor, peor = (t_eq[0], t_eq[-1]) if t_eq else (None, None)
        titular = (f"{len(cumplidos)} de {_pl(len(t_vend), 'vendedor cumplió', 'vendedores cumplieron')} su meta en {etq}; " + (f"{_pl(len(bajo_meta), 'está', 'están')} por debajo de 80%" if bajo_meta else "ninguno está por debajo de 80%") if meta and t_vend
                   else titular_base())
        resumen = titular_base() + "."
        if meta and t_eq:
            con = [r for r in t_eq if r["cumplimiento"] is not None]
            if con:
                a_, b_ = max(con, key=lambda r: r["cumplimiento"]), min(con, key=lambda r: r["cumplimiento"])
                mensajes.append({"id": "equipos", "titulo": "Cumplimiento por equipo", "tipo": "info",
                                 "texto": f"{a_['nombre']} lidera con {a_['cumplimiento']:.0%} de su meta" + (f"; {b_['nombre']} va al final con {b_['cumplimiento']:.0%}." if b_ is not a_ else ".")})
        if prim and (suben_v or bajan_v):
            mensajes.append({"id": "vendedores", "titulo": "Quién empuja y quién frena", "tipo": "info",
                             "texto": (f"{suben_v[0][0]} sumó {_m(suben_v[0][1])} frente a {que_comp}. " if suben_v else "") + (f"{bajan_v[0][0]} restó {_m(abs(bajan_v[0][1]))}." if bajan_v else "")})
        if t_div:
            top_d = t_div[0]
            cambio = max(t_div, key=lambda r: abs((r["pct"] or 0) - ((B[prim]["div"].get(r["nombre"], 0) / B[prim]["monto"]) if prim and B[prim]["monto"] else 0)))
            mensajes.append({"id": "mezcla", "titulo": "Mezcla de producto", "tipo": "info",
                             "texto": f"{top_d['nombre']} es la división principal ({_p(top_d['pct'] or 0)} de la venta)." +
                                      (f" La mezcla que más cambió es {cambio['nombre']}." if prim and cambio['nombre'] != top_d['nombre'] else "")})
        partes = []
        if perdidos: partes.append(f"{_pl(len(perdidos), 'cliente dejó', 'clientes dejaron')} de comprar ({_m(monto_perdido)} en {etq_c[prim]})")
        if nuevos: partes.append(f"{_pl(len(nuevos), 'cliente nuevo suma', 'clientes nuevos suman')} {_m(sum(r['monto'] for r in nuevos))}")
        if bajan: partes.append(f"{_pl(len(bajan), 'cliente compra', 'clientes compran')} menos")
        mensajes.append({"id": "clientes", "titulo": "Clientes para accionar", "tipo": "alerta" if perdidos else "bien",
                         "texto": ("; ".join(partes).capitalize() + ".") if partes else "Sin movimientos relevantes de clientes."})
        for r in bajo_meta:
            falta = (meta_v.get(r["nombre"], 0) - r["monto"])
            acciones.append({"quien": r["nombre"], "que": f"Plan de recuperación: va al {r['cumplimiento']:.0%} de su meta", "valor": round(max(falta, 0), 2)})
        porv = defaultdict(lambda: [0, 0.0])
        for r in perdidos:
            for nv in (r["vendedor"].split(", ") if r["vendedor"] != "-" else []): porv[nv][0] += 1; porv[nv][1] += r["monto_base"]
        for nv, (n, mt) in sorted(porv.items(), key=lambda kv: -kv[1][1])[:5]:
            acciones.append({"quien": nv, "que": f"Reactivar {_pl(n, 'cliente', 'clientes')} que dejaron de comprar", "valor": round(mt, 2)})
    else:   # vendedor
        nombre = vendedor or "tú"
        faltante = max(meta - V, 0) if meta else None
        titular = (f"Llevas {_m(V)} en {etq}: {cump:.0%} de tu meta" + (f"; te faltan {_m(faltante)}" if faltante else "; ¡meta cumplida!")) if meta else f"Llevas {_m(V)} en {etq}"
        resumen = (("Tu venta se mantuvo estable" if abs(v_p) < 0.01 else f"Tu venta {'subió' if v_p >= 0 else 'bajó'} {_p(v_p)}") + f" frente a {que_comp}." if prim and v_p is not None else "Resultado de tu periodo.")
        mensajes.append({"id": "avance", "titulo": "Tu avance", "tipo": "bien" if (not meta or cump >= 0.8) else "alerta",
                         "texto": (f"Vas en {cump:.0%} de tu meta de {_m(meta)}. " if meta else "Aún no hay meta cargada para estos meses. ") +
                                  (f"Frente a {que_comp} ({etq_c[prim]}), {'sumaste' if (d_p or 0) >= 0 else 'perdiste'} {_m(abs(d_p))}." if prim else "")})
        if suben:
            mensajes.append({"id": "crecen", "titulo": "Lo que va bien", "tipo": "bien",
                             "texto": "Clientes que más crecieron: " + "; ".join(f"{c['cliente']} (+{_m(c['delta'])})" for c in suben[:3]) + "."})
        if perdidos or bajan:
            tx = []
            if perdidos: tx.append("no han vuelto: " + "; ".join(f"{r['cliente']} ({_m(r['monto_base'])})" for r in perdidos[:3]))
            if bajan: tx.append("compran menos: " + "; ".join(f"{c['cliente']} ({_m(c['delta'])})" for c in bajan[:3]))
            mensajes.append({"id": "llamar", "titulo": "A quién llamar esta semana", "tipo": "alerta", "texto": "Clientes que " + ". Clientes que ".join(tx) + "."})
        for r in perdidos[:5]: acciones.append({"quien": r["cliente"], "que": "Llamar para reactivar (compró en el periodo de comparación y no en este)", "valor": r["monto_base"]})
        for c in bajan[:3]: acciones.append({"quien": c["cliente"], "que": "Entender por qué compra menos y ofrecer reposición", "valor": abs(c["delta"])})
    if en_curso:
        mensajes.append({"id": "en_curso", "titulo": "El mes aún no cierra", "tipo": "info",
                         "texto": f"El reporte incluye el mes en curso, que va al día {dia} de {dias}. Lee la comparación como avance, no como cierre."})

    return {"periodos": P, "etiqueta": etq, "comparaciones": [{"clave": c, "etiqueta": etq_c[c], "descripcion": COMP[c]} for c in claves],
            "audiencia": audiencia, "alcance": alcance, "generado": hoy.strftime("%d/%m/%Y"), "en_curso": en_curso,
            "titular": titular, "resumen": resumen, "mensajes": mensajes, "kpis": kpis, "serie": serie, "puente": puente, "acciones": acciones,
            "tablas": {"vendedores": t_vend, "equipos": t_eq, "divisiones": t_div, "marcas": t_marca, "suben": suben, "bajan": bajan, "perdidos": perdidos[:30], "nuevos": nuevos[:30]},
            "metodologia": ["Facturas publicadas (sin borrador ni canceladas), subtotal sin IVA, por fecha de factura.",
                            "Notas de crédito restadas." if notas_credito else "Sin restar notas de crédito.",
                            "Se aplican las reglas de exclusión vigentes y se omite el producto anticipo.",
                            "Periodo anterior = mismos meses desplazados hacia atrás la misma cantidad de meses; año anterior = los mismos meses un año antes.",
                            "Piezas excluyen flete y conceptos marcados sin piezas."]}
