"""Compras atipicas por cliente y por vendedor.

Una venta atipica de un mes (Seguimiento > Atipicas) dice QUE paso; esto dice QUIEN: que pedido, de que cliente
y con que vendedor. Sirve para acercarse a ellos y decidir si fue algo unico (licitacion, proyecto) o si va a repetirse.

Regla por SKU: se toma el tamano de cada pedido de ese SKU en los 24 meses anteriores (todos los clientes).
Un pedido es atipico si supera  max(mediana + K x desviacion robusta, MULT x mediana)  y su monto pasa el minimo.
La desviacion robusta es la MAD x 1.4826, con piso de la mitad de la mediana para que un SKU muy estable no
marque todo. Con menos de 5 pedidos de referencia no se juzga.

Ademas, por cliente se compara lo que compro en la ventana contra su compra mensual habitual (12 meses previos)."""
import os
from collections import defaultdict
import numpy as np
from sqlalchemy import select, func, and_
from forecast.models import Venta, Producto
from forecast.services.util import ultimo_mes_cerrado, sumar_meses, periodo as periodo_de, hoy

K = float(os.getenv("PEDIDO_ATIPICO_K", "4"))
MULT = float(os.getenv("PEDIDO_ATIPICO_MULT", "3"))
MONTO_MIN = float(os.getenv("PEDIDO_ATIPICO_MONTO_MIN", os.getenv("ATIPICA_MONTO_MIN", "20000")))
MIN_REF = 5
SIN_VENDEDOR = "Sin vendedor"
SIN_CLIENTE = "Sin cliente"


def umbral(ref) -> tuple | None:
    r = np.asarray([v for v in ref if v > 0], dtype=float)
    if len(r) < MIN_REF:
        return None
    med = float(np.median(r))
    escala = max(float(np.median(np.abs(r - med))) * 1.4826, 0.5 * med, 1.0)
    return med, max(med + K * escala, MULT * med)


async def analizar(db, meses: int = 3, canales=None) -> dict:
    fin = periodo_de(hoy())
    ini = sumar_meses(ultimo_mes_cerrado(), -(meses - 1))
    ref_ini = sumar_meses(ini, -24)
    q = select(Venta.sku, Venta.documento, Venta.cliente, Venta.vendedor, Venta.canal, Venta.periodo, func.min(Venta.fecha),
               func.sum(Venta.cantidad), func.sum(Venta.monto)).where(and_(Venta.periodo >= ref_ini, Venta.periodo <= fin))
    if canales is not None:
        q = q.where(Venta.canal.in_(list(canales)))
    q = q.group_by(Venta.sku, Venta.documento, Venta.cliente, Venta.vendedor, Venta.canal, Venta.periodo)
    ref = defaultdict(list)
    ventana = []
    cli_ref = defaultdict(lambda: defaultdict(float))    # cliente -> periodo -> monto (12 meses antes de la ventana)
    cli_ven = defaultdict(float)
    cli_ref_ini = sumar_meses(ini, -12)
    for sku, doc, cli, ven, canal, per, f, cant, monto in (await db.execute(q)).all():
        cant, monto = float(cant or 0), float(monto or 0)
        if cant <= 0:
            continue
        cli = (cli or "").strip() or SIN_CLIENTE
        if per < ini:
            ref[sku].append(cant)
            if per >= cli_ref_ini:
                cli_ref[cli][per] += monto
        else:
            cli_ven[cli] += monto
            ventana.append((sku, doc or "", cli, (ven or "").strip() or SIN_VENDEDOR, canal, per, f, cant, monto))
    umbrales = {}
    pedidos = []
    for sku, doc, cli, ven, canal, per, f, cant, monto in ventana:
        if sku not in umbrales:
            umbrales[sku] = umbral(ref.get(sku, []))
        u = umbrales[sku]
        if not u or cant <= u[1] or monto < MONTO_MIN:
            continue
        med, lim = u
        precio = monto / cant if cant else 0
        pedidos.append({"sku": sku, "documento": doc, "cliente": cli, "vendedor": ven, "canal": canal, "periodo": per,
                        "fecha": f.isoformat() if f else None, "cantidad": round(cant, 2), "monto": round(monto, 2),
                        "pedido_tipico": round(med, 2), "umbral": round(lim, 2), "veces": round(cant / med, 1) if med else None,
                        "excedente": round(cant - med, 2), "monto_excedente": round((cant - med) * precio, 2)})
    if pedidos:
        desc = {p.sku: p.descripcion for p in (await db.execute(select(Producto.sku, Producto.descripcion).where(
            Producto.sku.in_(list({p["sku"] for p in pedidos}))))).all()}
        for p in pedidos:
            p["descripcion"] = desc.get(p["sku"], "")
    pedidos.sort(key=lambda p: -p["monto_excedente"])

    def agrupar(campo):
        g = {}
        for p in pedidos:
            x = g.setdefault(p[campo], {campo: p[campo], "pedidos": 0, "monto": 0.0, "monto_excedente": 0.0, "skus": set(), "otros": set()})
            x["pedidos"] += 1
            x["monto"] += p["monto"]
            x["monto_excedente"] += p["monto_excedente"]
            x["skus"].add(p["sku"])
            x["otros"].add(p["vendedor"] if campo == "cliente" else p["cliente"])
        out = []
        for x in g.values():
            x["skus"], x["otros"] = sorted(x["skus"]), sorted(x["otros"])
            x["monto"], x["monto_excedente"] = round(x["monto"], 2), round(x["monto_excedente"], 2)
            out.append(x)
        return sorted(out, key=lambda x: -x["monto_excedente"])

    por_cliente = agrupar("cliente")
    for c in por_cliente:
        hist = cli_ref.get(c["cliente"], {})
        habitual = sum(hist.values()) / 12 if hist else 0.0
        c["compra_ventana"] = round(cli_ven.get(c["cliente"], 0.0), 2)
        c["habitual_mensual"] = round(habitual, 2)
        c["veces_habitual"] = round(c["compra_ventana"] / meses / habitual, 1) if habitual > 0 else None
        c["cliente_nuevo"] = not hist
        c["vendedores"] = c.pop("otros")
    por_vendedor = agrupar("vendedor")
    for v in por_vendedor:
        v["clientes"] = v.pop("otros")
    lect = []
    if not pedidos:
        lect.append(f"Sin pedidos atípicos en los últimos {meses} meses: ningún pedido salió del tamaño habitual de su producto.")
    else:
        tot = sum(p["monto_excedente"] for p in pedidos)
        lect.append(f"{len(pedidos)} pedido{'s' if len(pedidos) != 1 else ''} fuera de lo normal en los últimos {meses} meses, "
                    f"con ${tot:,.0f} arriba de lo que se vende en un pedido típico.")
        c0 = por_cliente[0]
        lect.append(f"El cliente con más compra extraordinaria es {c0['cliente']} ({c0['pedidos']} pedido{'s' if c0['pedidos'] != 1 else ''}, "
                    f"${c0['monto_excedente']:,.0f} de excedente)" + (", y es cliente nuevo." if c0["cliente_nuevo"] else "."))
        v0 = por_vendedor[0]
        if v0["vendedor"] != SIN_VENDEDOR:
            lect.append(f"{v0['vendedor']} es quien más ventas atípicas cerró: conviene preguntarle si se repetirán (proyecto, licitación, reventa).")
        nuevos = sum(1 for c in por_cliente if c["cliente_nuevo"])
        if nuevos:
            lect.append(f"{nuevos} de los {len(por_cliente)} clientes con compras atípicas no habían comprado en los 12 meses previos.")
        lect.append("Si la compra fue única, márcala como evento único en Atípicas para que no infle el forecast; si se repetirá, regístrala como evento.")
    return {"meses": meses, "desde": ini, "hasta": fin, "pedidos": pedidos[:1000], "total_pedidos": len(pedidos),
            "por_cliente": por_cliente[:300], "por_vendedor": por_vendedor[:300], "lecturas": lect,
            "regla": {"k": K, "veces_mediana": MULT, "monto_minimo": MONTO_MIN, "pedidos_referencia_min": MIN_REF}}


async def quien_explica(db, sku: str, canal: str, per: str, n: int = 3) -> list:
    """Principales clientes (y su vendedor) de un SKU x canal en un mes: para entender una venta atipica mensual."""
    rows = (await db.execute(select(Venta.cliente, Venta.vendedor, func.sum(Venta.cantidad), func.sum(Venta.monto)).where(
        and_(Venta.sku == sku, Venta.canal == canal, Venta.periodo == per)).group_by(Venta.cliente, Venta.vendedor))).all()
    tot = sum(float(r[2] or 0) for r in rows) or 1.0
    out = [{"cliente": (c or "").strip() or SIN_CLIENTE, "vendedor": (v or "").strip() or SIN_VENDEDOR, "cantidad": round(float(q or 0), 2),
            "monto": round(float(m or 0), 2), "participacion": round(float(q or 0) / tot, 3)} for c, v, q, m in rows]
    return sorted(out, key=lambda x: -x["cantidad"])[:n]
