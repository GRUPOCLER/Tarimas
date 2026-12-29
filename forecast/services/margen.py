"""Matriz margen-rotacion (tambien conocida como matriz de rentabilidad o, en restaurantes, "ingenieria de menu").
Cruza cuanto se vende (piezas de los ultimos 12 meses) contra cuanto deja (margen % sobre costo actual).

  estrella   = muchas ventas, mucho margen  -> no debe faltar nunca
  volumen    = muchas ventas, poco margen   -> sostiene la operacion; cuidar precio y costo
  joya       = pocas ventas, mucho margen   -> impulsar su venta
  revisar    = pocas ventas, poco margen    -> bajo pedido o salir del catalogo

Cortes: volumen alto = piezas >= mediana de los SKU con venta; margen alto = margen % >= margen promedio ponderado.
Se pueden fijar con MARGEN_CORTE_PCT (ej. 30) y VOLUMEN_CORTE_PERCENTIL (ej. 50)."""
import os
from sqlalchemy import select, func, and_
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.models import Venta, Producto
from forecast.services.util import ultimo_mes_cerrado, sumar_meses

MARGEN_CORTE = os.getenv("MARGEN_CORTE_PCT", "")          # vacio = promedio ponderado
VOLUMEN_PCTL = float(os.getenv("VOLUMEN_CORTE_PERCENTIL", "50"))

CUADRANTES = {
    "estrella": ("Estrellas", "Muchas ventas, mucho margen", "No deben faltar: prioridad en stock de seguridad y en compras urgentes."),
    "volumen": ("Volumen", "Muchas ventas, poco margen", "Sostienen la operación: mantener disponibles y revisar precio, costo o proveedor."),
    "joya": ("Joyas", "Pocas ventas, mucho margen", "Oportunidad: impulsar su venta con los canales; stock moderado."),
    "revisar": ("Por revisar", "Pocas ventas, poco margen", "Candidatos a manejar bajo pedido, liquidar o salir del catálogo."),
}


def _percentil(vals, p):
    v = sorted(vals)
    if not v:
        return 0.0
    k = (len(v) - 1) * p / 100
    i = int(k)
    return v[i] + (v[min(i + 1, len(v) - 1)] - v[i]) * (k - i)


async def calcular(db: AsyncSession, canal: str = None) -> dict:
    """Devuelve {'skus': {sku: {...}}, 'corte_volumen', 'corte_margen', 'sin_costo': [...]}.
    Con canal: la matriz se calcula solo con las ventas de ese canal (sus propios cortes)."""
    hasta = ultimo_mes_cerrado()
    desde = sumar_meses(hasta, -11)
    q = select(Venta.sku, func.sum(Venta.cantidad), func.sum(Venta.monto)).where(
        and_(Venta.periodo >= desde, Venta.periodo <= hasta))
    if canal:
        q = q.where(Venta.canal == canal)
    q = q.group_by(Venta.sku)
    ventas = {s: (float(c or 0), float(m or 0)) for s, c, m in (await db.execute(q)).all()}
    prods = {p.sku: p for p in (await db.execute(select(Producto).where(Producto.sku.in_(list(ventas))))).scalars()} if ventas else {}
    datos, sin_costo = {}, []
    for sku, (cant, monto) in ventas.items():
        if cant <= 0 or monto <= 0:
            continue
        p = prods.get(sku)
        costo = float(p.costo or 0) if p else 0.0
        if costo <= 0:
            sin_costo.append(sku)
            continue
        utilidad = monto - cant * costo
        datos[sku] = {"sku": sku, "descripcion": p.descripcion if p else "", "categoria": (p.categoria if p else "") or "Sin categoría", "piezas": round(cant, 2), "venta": round(monto, 2),
                      "utilidad": round(utilidad, 2), "margen": round(utilidad / monto, 4)}
    if not datos:
        return {"skus": {}, "corte_volumen": 0, "corte_margen": 0, "sin_costo": sin_costo, "desde": desde, "hasta": hasta}
    corte_vol = _percentil([d["piezas"] for d in datos.values()], VOLUMEN_PCTL)
    if MARGEN_CORTE.strip():
        corte_mar = float(MARGEN_CORTE) / 100
    else:
        tv = sum(d["venta"] for d in datos.values())
        corte_mar = sum(d["utilidad"] for d in datos.values()) / tv if tv else 0
    for d in datos.values():
        alto_v, alto_m = d["piezas"] >= corte_vol, d["margen"] >= corte_mar
        d["cuadrante"] = "estrella" if alto_v and alto_m else "volumen" if alto_v else "joya" if alto_m else "revisar"
    return {"skus": datos, "corte_volumen": round(corte_vol, 2), "corte_margen": round(corte_mar, 4), "sin_costo": sin_costo, "desde": desde, "hasta": hasta}


def _pesos(n):
    return f"${n / 1e6:,.1f} M" if abs(n) >= 1e6 else f"${n / 1e3:,.0f} mil" if abs(n) >= 1e3 else f"${n:,.0f}"


async def reporte(db: AsyncSession, riesgo: dict = None, canal: str = None) -> dict:
    """riesgo: {sku: semaforo} del requerimiento de compra, para marcar estrellas en peligro."""
    from forecast.services import cache
    r = await cache.memo(("margen", canal) if canal else "margen", lambda: calcular(db, canal))
    datos = [dict(d) for d in r["skus"].values()]
    resumen = {k: {"cuadrante": k, "nombre": v[0], "descripcion": v[1], "accion": v[2], "skus": 0, "venta": 0.0, "utilidad": 0.0} for k, v in CUADRANTES.items()}
    for d in datos:
        x = resumen[d["cuadrante"]]
        x["skus"] += 1; x["venta"] += d["venta"]; x["utilidad"] += d["utilidad"]
        if riesgo is not None:
            d["semaforo"] = riesgo.get(d["sku"], "ok")
    util_total = sum(d["utilidad"] for d in datos) or 1.0
    lect = []
    if not datos:
        lect.append("No hay ventas con costo registrado en los últimos 12 meses: revisa que los productos tengan costo en Odoo.")
    else:
        e = resumen["estrella"]
        lect.append(f"{e['skus']} {'producto estrella deja' if e['skus'] == 1 else 'productos estrella dejan'} el {e['utilidad'] / util_total * 100:.0f} % de la utilidad bruta de los últimos 12 meses "
                    f"(venden {r['corte_volumen']:,.0f} piezas o más al año y su margen es de {r['corte_margen'] * 100:.0f} % o más).")
        if riesgo is not None:
            en_riesgo = [d for d in datos if d["cuadrante"] == "estrella" and d.get("semaforo") in ("sin_stock", "en_seguridad", "reordenar")]
            if en_riesgo:
                lect.append(f"{len(en_riesgo)} {'estrella está' if len(en_riesgo) == 1 else 'estrellas están'} sin stock, en stock de seguridad o por reordenar: {'atenderla' if len(en_riesgo) == 1 else 'atenderlas'} primero.")
            else:
                lect.append("Ninguna estrella está en riesgo de quiebre.")
        j = resumen["joya"]
        if j["skus"]:
            lect.append(f"{j['skus']} {'joya' if j['skus'] == 1 else 'joyas'} con buen margen pero poca venta: oportunidad para los canales.")
        rv = resumen["revisar"]
        if rv["skus"]:
            lect.append(f"{rv['skus']} SKU con poca venta y poco margen generan {_pesos(rv['venta'])} de venta: revisar si conviene manejarlos bajo pedido.")
    if r["sin_costo"]:
        lect.append(f"{len(r['sin_costo'])} SKU con venta {'no tiene' if len(r['sin_costo']) == 1 else 'no tienen'} costo registrado y no se {'pudo' if len(r['sin_costo']) == 1 else 'pudieron'} clasificar.")
    return {"canal": canal, "categorias": sorted({d["categoria"] for d in datos}), "desde": r["desde"], "hasta": r["hasta"], "corte_volumen": r["corte_volumen"], "corte_margen": r["corte_margen"],
            "cuadrantes": [{**x, "venta": round(x["venta"], 2), "utilidad": round(x["utilidad"], 2)} for x in resumen.values()],
            "skus": sorted(datos, key=lambda d: -d["utilidad"]), "sin_costo": r["sin_costo"][:100], "sin_costo_total": len(r["sin_costo"]), "lecturas": lect}
