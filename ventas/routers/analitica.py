"""Monitoreo de ventas (tendencia, clientes perdidos/nuevos/reactivados, anomalias) y flujo para el diagrama Sankey."""
import asyncio
import os
import re
import statistics
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import Usuario
from ventas.auth import usuario_actual, jefe_o_admin
from ventas.services import ventas
from ventas.services import contexto as cx
from ventas.services.contexto import cargar_meses as _cargar

router = APIRouter()
MIN_MONTO = float(os.getenv("ANOMALIA_MONTO_MIN", "20000"))   # debajo de esto no se alerta por monto
SEV = {"alta": 0, "media": 1, "baja": 2}


_meses = cx.meses_hasta


async def _base(db, u, periodo, vendedor):
    cx.validar_periodo(periodo)
    return (cx.vendedor_efectivo(u, vendedor), *await cx.catalogo_y_reglas(db))


def _alerta(tipo, sev, sujeto, detalle, valor=None, esperado=None):
    return {"tipo": tipo, "severidad": sev, "sujeto": sujeto, "detalle": detalle,
            "valor": None if valor is None else round(valor, 2), "esperado": None if esperado is None else round(esperado, 2)}


@router.delete("/cache")
async def limpiar_cache(u: Usuario = Depends(jefe_o_admin)):
    """Fuerza a releer Odoo en la siguiente consulta (usar tras corregir facturas o cambiar ODOO_COMPANY_ID)."""
    return {"entradas_borradas": ventas.limpiar_cache()}


@router.get("/monitoreo")
async def monitoreo(periodo: str, vendedor: str = None, equipo: str = None, meses_hist: int = 6, meses_sin: int = 2, notas_credito: bool = True,
                    db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    meses_hist = max(3, min(12, meses_hist)); meses_sin = max(1, min(4, meses_sin, meses_hist - 1))
    vendedor, cat, reglas = await _base(db, u, periodo, vendedor)
    meses = _meses(periodo, meses_hist)
    equipo = None if u.rol == "vendedor" else equipo
    lineas_m = await _cargar(meses, vendedor, notas_credito, equipo)

    serie, cli, vend_mes, eq_mes = [], {}, defaultdict(dict), defaultdict(dict)
    for m in meses:
        res = ventas.calcular(lineas_m[m], cat, reglas)
        activos = set()
        for nombre_e, e in res["equipos"].items():
            eq_mes[nombre_e][m] = e["monto"]
        for nombre_v, v in res["vendedores"].items():
            vend_mes[nombre_v][m] = v["monto"]
            for cid, c in v["clientes"].items():
                f = cli.setdefault(cid, {"cliente": c["cliente"], "zona": ventas.zona_de(c.get("etiquetas", [])), "vendedores": set(), "meses": {}})
                f["meses"][m] = f["meses"].get(m, 0.0) + c["monto"]
                if c["monto"] > 0:
                    f["vendedores"].add(nombre_v); activos.add(cid)
        serie.append({"periodo": m, "monto": round(sum(v["monto"] for v in res["vendedores"].values()), 2),
                      "piezas": round(sum(v["piezas"] for v in res["vendedores"].values()), 2), "clientes": len(activos)})
        if m == periodo:
            res_p = res

    previos, recientes = meses[:-meses_sin], meses[-meses_sin:]
    antes_gap = meses[:-1 - meses_sin]
    perdidos, nuevos, reactivados, a_la_baja, anomalias = [], [], [], [], []
    for cid, f in cli.items():
        mm = f["meses"]; x = mm.get(periodo, 0.0)
        pos_prev = [(m, mm[m]) for m in previos if mm.get(m, 0) > 0]
        base = {"cliente": f["cliente"], "zona": f["zona"], "vendedor": ", ".join(sorted(f["vendedores"])) or "-"}
        if pos_prev and all(mm.get(m, 0) <= 0 for m in recientes):
            ult = pos_prev[-1][0]
            perdidos.append({**base, "ultima_compra": ult, "meses_sin_compra": meses.index(periodo) - meses.index(ult),
                             "monto_historico": round(sum(v for _, v in pos_prev), 2), "promedio_mensual": round(sum(v for _, v in pos_prev) / len(pos_prev), 2)})
        elif x > 0 and not pos_prev and all(mm.get(m, 0) <= 0 for m in meses[:-1]):
            nuevos.append({**base, "monto": round(x, 2)})
        elif x > 0 and all(mm.get(m, 0) <= 0 for m in meses[-1 - meses_sin:-1]) and any(mm.get(m, 0) > 0 for m in antes_gap):
            reactivados.append({**base, "monto": round(x, 2), "ultima_compra_previa": [m for m in antes_gap if mm.get(m, 0) > 0][-1]})
        elif x > 0 and len(pos_prev) >= 3:
            prom = sum(v for _, v in pos_prev) / len(pos_prev)
            if x < 0.5 * prom and prom >= MIN_MONTO / 2:
                a_la_baja.append({**base, "monto": round(x, 2), "promedio_previo": round(prom, 2), "variacion": round(x / prom - 1, 4)})
            if x >= 3 * prom and x >= MIN_MONTO:
                anomalias.append(_alerta("cliente_pico", "media", f["cliente"], f"Compró {x / prom:.1f} veces su promedio mensual previo", x, prom))
    perdidos.sort(key=lambda r: -r["monto_historico"]); nuevos.sort(key=lambda r: -r["monto"])
    reactivados.sort(key=lambda r: -r["monto"]); a_la_baja.sort(key=lambda r: r["variacion"])

    # Anomalias de venta por vendedor y total (z-score contra los meses previos con venta)
    sujetos = dict(vend_mes)
    if not vendedor and len(eq_mes) > 1:
        sujetos.update({f"Equipo {k}": v for k, v in eq_mes.items()})
    if not vendedor:
        sujetos["TODOS LOS VENDEDORES"] = {s["periodo"]: s["monto"] for s in serie}
    for nombre, mm in sujetos.items():
        hist = [mm[m] for m in meses[:-1] if mm.get(m, 0) > 0]
        x = mm.get(periodo, 0.0)
        if len(hist) >= 4:
            mu, sd = statistics.mean(hist), statistics.pstdev(hist)
            if sd > 0 and abs(x - mu) >= MIN_MONTO and abs((x - mu) / sd) >= 2:
                z = (x - mu) / sd
                anomalias.append(_alerta("venta_vendedor", "alta" if abs(z) >= 3 else "media", nombre,
                                         f"Venta {'muy por encima' if z > 0 else 'muy por debajo'} de su comportamiento ({z:+.1f} desviaciones)", x, mu))

    # Calidad de datos y riesgos del periodo actual
    lp = lineas_m[periodo]
    por_v = defaultdict(lambda: {"fact": 0.0, "nc": 0.0})
    sin_cat, total_abs, ceros = 0.0, 0.0, 0
    for l in lp:
        por_v[l["vendedor"]]["nc" if l.get("nota_credito") else "fact"] += l["subtotal"]
        total_abs += abs(l["subtotal"])
        if ventas._n(l["codigo"]) not in cat:
            sin_cat += abs(l["subtotal"])
        if l["subtotal"] == 0:
            ceros += 1
    for nombre, d in por_v.items():
        if d["fact"] > 0 and d["nc"] / d["fact"] > 0.10 and d["nc"] >= MIN_MONTO / 2:
            anomalias.append(_alerta("notas_credito", "alta" if d["nc"] / d["fact"] > 0.25 else "media", nombre,
                                     f"Notas de crédito equivalen a {d['nc'] / d['fact']:.0%} de lo facturado", d["nc"], d["fact"] * 0.10))
    if total_abs and sin_cat / total_abs > 0.02:
        anomalias.append(_alerta("sin_categoria", "media", "Catálogo", f"{sin_cat / total_abs:.1%} de la venta tiene códigos que no están en el catálogo "
                                 f"(ej. {', '.join(res_p['codigos_sin_categoria'][:3])}). Actualiza el catálogo en Administración.", sin_cat))
    if por_v.get("SIN VENDEDOR") and abs(por_v["SIN VENDEDOR"]["fact"] - por_v["SIN VENDEDOR"]["nc"]) > 0:
        anomalias.append(_alerta("sin_vendedor", "media", "SIN VENDEDOR", "Hay facturas sin vendedor asignado en Odoo; no cuentan para ninguna meta.",
                                 por_v["SIN VENDEDOR"]["fact"] - por_v["SIN VENDEDOR"]["nc"]))
    if ceros:
        anomalias.append(_alerta("lineas_en_cero", "baja", "Facturas", f"{ceros} línea(s) con importe 0 (posible regalo, error de captura o descuento total)."))
    for nombre, v in res_p["vendedores"].items():
        if v["monto"] > 0 and v["clientes"]:
            top = max(v["clientes"].values(), key=lambda c: c["monto"])
            if top["monto"] / v["monto"] > 0.40 and top["monto"] >= MIN_MONTO:
                anomalias.append(_alerta("concentracion", "baja", nombre, f"{top['cliente']} concentra {top['monto'] / v['monto']:.0%} de su venta", top["monto"], v["monto"]))
    anomalias.sort(key=lambda a: (SEV[a["severidad"]], -(abs(a["valor"] or 0))))

    act, prev = serie[-1], serie[-2]
    return {"periodo": periodo, "vendedor": vendedor, "meses": meses, "parametros": {"meses_hist": meses_hist, "meses_sin": meses_sin, "monto_minimo_alerta": MIN_MONTO},
            "kpis": {"monto": act["monto"], "monto_mes_anterior": prev["monto"], "var_mes": round(act["monto"] / prev["monto"] - 1, 4) if prev["monto"] else None,
                     "clientes_activos": act["clientes"], "nuevos": len(nuevos), "perdidos": len(perdidos), "reactivados": len(reactivados),
                     "monto_perdidos_historico": round(sum(p["monto_historico"] for p in perdidos), 2), "anomalias": len(anomalias)},
            "serie": serie, "perdidos": perdidos[:300], "nuevos": nuevos[:300], "reactivados": reactivados[:300], "a_la_baja": a_la_baja[:300], "anomalias": anomalias}


def _top(d: dict, n: int, otros: str) -> dict:
    """Conserva las n llaves de mayor valor y agrupa el resto en `otros`."""
    ordenado = sorted(d.items(), key=lambda kv: -kv[1])
    out = dict(ordenado[:n])
    resto = sum(v for _, v in ordenado[n:])
    if resto > 0:
        out[otros] = resto
    return out


@router.get("/flujo")
async def flujo(periodo: str, vendedor: str = None, equipo: str = None, agrupar: str = "vendedor", notas_credito: bool = True, max_vendedores: int = 8, max_marcas: int = 8,
                db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    """Datos del diagrama Sankey: vendedor -> division -> marca (monto sin IVA). Solo flujos positivos."""
    vendedor, cat, reglas = await _base(db, u, periodo, vendedor)
    lineas = (await _cargar([periodo], vendedor, notas_credito, None if u.rol == "vendedor" else equipo))[periodo]
    res = ventas.calcular(lineas, cat, reglas)
    por_equipo = agrupar == "equipo"
    fuente, otros = (res["equipos"], "Otros equipos") if por_equipo else (res["vendedores"], "Otros vendedores")
    v_div, div_marca, omitido = defaultdict(float), defaultdict(float), 0.0
    tot_v = {n: v["monto"] for n, v in fuente.items() if v["monto"] > 0}
    top_v = set(_top(tot_v, max(1, max_vendedores), otros))
    marca_tot = defaultdict(float)
    for nombre, v in fuente.items():
        for div, d in v["divisiones"].items():
            if d["monto"] <= 0:
                omitido += d["monto"]; continue
            v_div[(nombre if nombre in top_v else otros, div)] += d["monto"]
    for v in res["vendedores"].values():
        for (div, marca), d in v["div_marca"].items():
            if d["monto"] > 0:
                div_marca[(div, marca)] += d["monto"]; marca_tot[marca] += d["monto"]
    top_m = set(_top(dict(marca_tot), max(1, max_marcas), "Otras marcas"))
    dm = defaultdict(float)
    for (div, marca), val in div_marca.items():
        dm[(div, marca if marca in top_m else "Otras marcas")] += val
    nodos, idx = [], {}

    def nodo(col, nombre):
        k = (col, nombre)
        if k not in idx:
            idx[k] = len(nodos); nodos.append({"id": len(nodos), "nombre": nombre, "col": col, "valor": 0.0})
        return idx[k]
    links = []
    for (a, b), val in v_div.items():
        links.append({"source": nodo(0, a), "target": nodo(1, b), "valor": round(val, 2)})
    for (a, b), val in dm.items():
        links.append({"source": nodo(1, a), "target": nodo(2, b), "valor": round(val, 2)})
    for l in links:
        nodos[l["target"]]["valor"] += l["valor"]
    for l in links:
        if nodos[l["source"]]["col"] == 0:
            nodos[l["source"]]["valor"] += l["valor"]
    for n in nodos:
        n["valor"] = round(n["valor"], 2)
    return {"periodo": periodo, "vendedor": vendedor, "columnas": ["Equipo" if por_equipo else "Vendedor", "División", "Marca"], "nodos": nodos, "enlaces": links,
            "total": round(sum(v_div.values()), 2), "omitido_negativo": round(omitido, 2)}
