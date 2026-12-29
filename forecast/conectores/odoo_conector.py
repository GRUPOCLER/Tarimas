"""Conector Odoo v19 de SOLO LECTURA. Usa services/odoo.py (lista blanca de metodos de lectura).
Campos supuestos (confirmar con /api/odoo/diagnostico):
  sale.order.line: order_id, product_id, product_uom_qty, price_subtotal, display_type
  sale.order: date_order, state, team_id, partner_id, warehouse_id, name, user_id (vendedor)
  product.supplierinfo: product_tmpl_id, product_id, min_qty, delay, sequence  (MOQ y tiempo de entrega del proveedor)
  res.partner: category_id
  stock.quant: product_id, location_id, quantity, reserved_quantity  (ubicaciones internas)
  stock.location: warehouse_id
  purchase.order.line: order_id, product_id, product_qty, qty_received, date_planned, date_order, partner_id, display_type (OC abiertas y ultima compra)
  stock.warehouse.orderpoint: product_id, warehouse_id, product_min_qty, product_max_qty, trigger
  product.product: default_code, name, categ_id, standard_price, lst_price, type, is_storable, sale_ok
  account.move.line: move_id, product_id, quantity, price_subtotal, display_type, date (lineas de producto de facturas)
  account.move: invoice_date, move_type, state, partner_id, team_id, invoice_user_id, name, invoice_origin
"""
import os
from datetime import date
from forecast.services import odoo
from forecast.services.util import fecha, norm

LOTE = 2000
CODIGOS_EXCLUIR = {norm(c) for c in os.getenv("CODIGOS_EXCLUIR", "ANTICIPO").split(",") if c.strip()}
# Fuente de la venta: "facturas" (facturado neto de notas de credito, lo que pidio Direccion) o "pedidos" (pedidos confirmados)
VENTAS_FUENTE = os.getenv("VENTAS_FUENTE", "facturas").strip().lower()
# Solo productos que se comercializan: marcados "Se puede vender" (sale_ok), inventariables (is_storable); fuera servicios, combos, sin producto y categorias excluidas
SOLO_INVENTARIABLES = os.getenv("VENTAS_SOLO_INVENTARIABLES", "1") == "1"
CATEGORIAS_EXCLUIR = [norm(c) for c in os.getenv("CATEGORIAS_EXCLUIR", "ACTIVO FIJO,ACTIVOS FIJOS").split(",") if c.strip()]
ULTIMA_EXCLUSION: dict = {}   # lo que se dejo fuera en la ultima lectura de ventas (se reporta en la sincronizacion)

CAMPOS = {
    "sale.order.line": ["order_id", "product_id", "product_uom_qty", "price_subtotal", "display_type"],
    "sale.order": ["date_order", "state", "team_id", "partner_id", "warehouse_id", "name", "user_id"],
    "res.partner": ["category_id"],
    "stock.quant": ["product_id", "location_id", "quantity", "reserved_quantity"],
    "stock.location": ["warehouse_id", "usage"],
    "purchase.order.line": ["order_id", "product_id", "product_qty", "qty_received", "date_planned", "date_order", "partner_id", "display_type", "state"],
    "stock.warehouse.orderpoint": ["product_id", "warehouse_id", "product_min_qty", "product_max_qty", "trigger"],
    "product.product": ["default_code", "name", "categ_id", "standard_price", "lst_price", "product_tmpl_id", "type", "is_storable", "sale_ok"],
    "account.move.line": ["move_id", "product_id", "quantity", "price_subtotal", "display_type", "date"],
    "account.move": ["invoice_date", "move_type", "state", "partner_id", "team_id", "invoice_user_id", "name", "invoice_origin"],
    "product.supplierinfo": ["product_tmpl_id", "product_id", "min_qty", "delay", "sequence", "partner_id"],
}


async def _todo(modelo, dominio, campos, orden="id"):
    out, offset = [], 0
    while True:
        lote = await odoo.search_read(modelo, dominio, campos, limite=LOTE, orden=orden, offset=offset)
        out.extend(lote)
        if len(lote) < LOTE:
            return out
        offset += LOTE


async def _leer(modelo, ids, campos):
    ids = [i for i in dict.fromkeys(ids) if i]
    out = {}
    for i in range(0, len(ids), 500):
        for r in await odoo.rpc(modelo, "read", [ids[i:i + 500], campos], {"context": {"active_test": False}}):
            out[r["id"]] = r
    return out


def _m2o(v):
    return (v[0], v[1]) if isinstance(v, (list, tuple)) and len(v) >= 2 else (None, "")


async def productos_por_id(ids) -> dict:
    """id Odoo -> {sku, descripcion, categoria, costo, precio}. Productos sin codigo usan 'ID-<id>'."""
    out = {}
    try:
        leidos = await _leer("product.product", ids, CAMPOS["product.product"])
    except Exception:   # version sin type / is_storable: se lee sin ellos y no se filtra por tipo
        leidos = await _leer("product.product", ids, [c for c in CAMPOS["product.product"] if c not in ("type", "is_storable", "sale_ok")])
    for pid, r in leidos.items():
        # textos recortados al tamano de las columnas (hay descripciones y rutas de categoria muy largas)
        out[pid] = {"sku": (norm(r.get("default_code")) or f"ID-{pid}")[:80], "descripcion": " ".join(str(r.get("name") or "").split())[:300],
                    "categoria": str(_m2o(r.get("categ_id"))[1] or "")[:150], "costo": r.get("standard_price") or 0, "precio": r.get("lst_price") or 0,
                    "_tmpl": _m2o(r.get("product_tmpl_id"))[0], "_tipo": r.get("type"), "_inventariable": r.get("is_storable"),
                    "_vendible": r.get("sale_ok")}
    await _proveedor(out)
    for v in out.values():
        v.pop("_tmpl", None)
    return out


def motivo_exclusion(prod) -> str | None:
    """Por que una linea no cuenta como venta de producto comercializable (None = si cuenta)."""
    if not prod:
        return "sin_producto"
    if prod["sku"] in CODIGOS_EXCLUIR:
        return "codigo_excluido"
    if prod.get("_vendible") is False:   # "Se puede vender" desmarcado: activos fijos y articulos de uso interno
        return "no_comercializable"
    if prod.get("_tipo") in ("service", "combo"):
        return "servicio"
    if SOLO_INVENTARIABLES and prod.get("_inventariable") is False:
        return "no_inventariable"
    cat = norm(prod.get("categoria"))
    if any(c in cat for c in CATEGORIAS_EXCLUIR):
        return "categoria_excluida"
    return None


def _limpiar(prods: dict) -> list:
    for v in prods.values():
        v.pop("_tipo", None); v.pop("_inventariable", None); v.pop("_vendible", None)
    return list(prods.values())


async def _proveedor(prods: dict):
    """MOQ y tiempo de entrega (dias -> meses) del proveedor principal (menor 'sequence') de cada producto.
    Si el modelo no existe o no hay datos, se deja vacio y aplica el parametro general."""
    tmpls = list({v["_tmpl"] for v in prods.values() if v.get("_tmpl")})
    if not tmpls:
        return
    filas = []
    try:
        for i in range(0, len(tmpls), 1000):
            filas += await _todo("product.supplierinfo", [["product_tmpl_id", "in", tmpls[i:i + 1000]]], CAMPOS["product.supplierinfo"], orden="sequence, id")
    except Exception:
        return
    por_tmpl, por_prod = {}, {}
    for f in filas:
        pid = _m2o(f.get("product_id"))[0]
        if pid:
            por_prod.setdefault(pid, f)
        else:
            por_tmpl.setdefault(_m2o(f.get("product_tmpl_id"))[0], f)
    for pid, v in prods.items():
        f = por_prod.get(pid) or por_tmpl.get(v.get("_tmpl"))
        if f:
            dias = float(f.get("delay") or 0)
            v["lead_time_odoo"] = round(dias / 30.44, 2) if dias > 0 else None
            v["moq_odoo"] = float(f.get("min_qty") or 0) or None


async def ventas(desde: date) -> tuple:
    """Ventas de productos comercializables desde una fecha. Devuelve (ventas, productos).
    VENTAS_FUENTE=facturas: facturas de cliente publicadas menos notas de credito (devoluciones) por fecha de factura.
    VENTAS_FUENTE=pedidos: lineas de pedidos confirmados por fecha del pedido."""
    global ULTIMA_EXCLUSION
    lineas = await (_lineas_facturas(desde) if VENTAS_FUENTE == "facturas" else _lineas_pedidos(desde))
    prods = await productos_por_id([_m2o(l["product_id"])[0] for l in lineas if l.get("product_id")])
    out, excl = [], {}
    for l in lineas:
        prod = prods.get(_m2o(l.get("product_id"))[0])
        motivo = motivo_exclusion(prod)
        if motivo:
            e = excl.setdefault(motivo, {"lineas": 0, "monto": 0.0, "ejemplos": []})
            e["lineas"] += 1
            e["monto"] += l["monto"]
            if prod and len(e["ejemplos"]) < 5 and prod["sku"] not in e["ejemplos"]:
                e["ejemplos"].append(prod["sku"])
            continue
        l.pop("product_id")
        out.append({**l, "sku_origen": prod["sku"], "canal": None})
    ULTIMA_EXCLUSION = {"fuente": VENTAS_FUENTE, **{k: {**v, "monto": round(v["monto"], 2)} for k, v in excl.items()}}
    return out, _limpiar(prods)


async def _etiquetas(partner_ids) -> tuple:
    partners = await _leer("res.partner", partner_ids, CAMPOS["res.partner"])
    tag_ids = {t for r in partners.values() for t in (r.get("category_id") or [])}
    tags = {k: v.get("name", "") for k, v in (await _leer("res.partner.category", list(tag_ids), ["name"])).items()}
    return lambda pid: [tags.get(t, "") for t in (partners.get(pid, {}).get("category_id") or [])]


async def _lineas_facturas(desde: date) -> list:
    movs = await _todo("account.move", [["move_type", "in", ["out_invoice", "out_refund"]], ["state", "=", "posted"],
                                         ["invoice_date", ">=", desde.isoformat()]], CAMPOS["account.move"])
    if not movs:
        return []
    por_id = {m["id"]: m for m in movs}
    etiquetas = await _etiquetas([_m2o(m["partner_id"])[0] for m in movs])
    # almacen: del pedido de origen cuando la factura lo trae (invoice_origin = nombre del pedido)
    origenes = sorted({o.strip() for m in movs for o in str(m.get("invoice_origin") or "").split(",") if o.strip()})
    almacen = {}
    for i in range(0, len(origenes), 500):
        for so in await _todo("sale.order", [["name", "in", origenes[i:i + 500]]], ["name", "warehouse_id"]):
            almacen[so["name"]] = _m2o(so.get("warehouse_id"))[1]
    lineas, ids = [], list(por_id)
    for i in range(0, len(ids), 500):
        lineas += await _todo("account.move.line", [["move_id", "in", ids[i:i + 500]], ["display_type", "=", "product"]],
                              CAMPOS["account.move.line"])
    out = []
    for l in lineas:
        m = por_id.get(_m2o(l["move_id"])[0])
        if not m:
            continue
        signo = -1.0 if m["move_type"] == "out_refund" else 1.0
        pid, pnom = _m2o(m["partner_id"])
        origen = str(m.get("invoice_origin") or "").split(",")[0].strip()
        out.append({"ref": f"AML-{l['id']}", "fecha": fecha(m.get("invoice_date") or l.get("date")), "product_id": l.get("product_id"),
                    "equipo": _m2o(m.get("team_id"))[1], "etiquetas": etiquetas(pid), "almacen": almacen.get(origen, ""),
                    "cliente": pnom, "documento": m.get("name") or "", "vendedor": _m2o(m.get("invoice_user_id"))[1] or "",
                    "cantidad": signo * float(l.get("quantity") or 0), "monto": signo * float(l.get("price_subtotal") or 0)})
    return out


async def _lineas_pedidos(desde: date) -> list:
    pedidos = await _todo("sale.order", [["state", "in", ["sale", "done"]], ["date_order", ">=", desde.isoformat()]],
                          CAMPOS["sale.order"])
    if not pedidos:
        return []
    por_id = {p["id"]: p for p in pedidos}
    etiquetas = await _etiquetas([_m2o(p["partner_id"])[0] for p in pedidos])
    lineas, ids = [], list(por_id)
    for i in range(0, len(ids), 500):
        lineas += await _todo("sale.order.line", [["order_id", "in", ids[i:i + 500]], ["display_type", "=", False]],
                              CAMPOS["sale.order.line"])
    out = []
    for l in lineas:
        p = por_id.get(_m2o(l["order_id"])[0])
        if not p:
            continue
        pid, pnom = _m2o(p["partner_id"])
        out.append({"ref": f"SOL-{l['id']}", "fecha": fecha(p["date_order"]), "product_id": l.get("product_id"),
                    "equipo": _m2o(p.get("team_id"))[1], "etiquetas": etiquetas(pid), "almacen": _m2o(p.get("warehouse_id"))[1],
                    "cliente": pnom, "documento": p.get("name") or "", "vendedor": _m2o(p.get("user_id"))[1] or "",
                    "cantidad": float(l.get("product_uom_qty") or 0), "monto": float(l.get("price_subtotal") or 0)})
    return out


async def stock() -> tuple:
    quants = await _todo("stock.quant", [["location_id.usage", "=", "internal"]], CAMPOS["stock.quant"])
    locs = await _leer("stock.location", [_m2o(q["location_id"])[0] for q in quants], CAMPOS["stock.location"])
    prods = await productos_por_id([_m2o(q["product_id"])[0] for q in quants])
    agg = {}
    for q in quants:
        prod = prods.get(_m2o(q["product_id"])[0])
        if not prod:
            continue
        alm = _m2o(locs.get(_m2o(q["location_id"])[0], {}).get("warehouse_id"))[1] or "SIN ALMACEN"
        k = (prod["sku"], alm)
        a = agg.setdefault(k, {"sku_origen": prod["sku"], "almacen": alm, "cantidad": 0.0, "reservado": 0.0})
        a["cantidad"] += float(q.get("quantity") or 0)
        a["reservado"] += float(q.get("reserved_quantity") or 0)
    return list(agg.values()), _limpiar(prods)


async def oc_abiertas() -> tuple:
    lineas = await _todo("purchase.order.line", [["order_id.state", "in", ["draft", "sent", "to approve", "purchase", "done"]], ["display_type", "=", False]],
                         CAMPOS["purchase.order.line"])
    prods = await productos_por_id([_m2o(l["product_id"])[0] for l in lineas])
    out = []
    for l in lineas:
        pend = float(l.get("product_qty") or 0) - float(l.get("qty_received") or 0)
        prod = prods.get(_m2o(l["product_id"])[0])
        if not prod:
            continue
        firme = l.get("state") in ("purchase", "done")
        # ultima compra del producto (de las mismas lineas, sin otra consulta): solo ordenes en firme
        f = fecha(l.get("date_order") or l.get("date_planned"))
        if firme and f and (not prod.get("ultima_compra") or f > prod["ultima_compra"]):
            prod["ultima_compra"], prod["ultima_compra_cant"] = f, float(l.get("product_qty") or 0)
            prod["ultima_compra_proveedor"] = str(_m2o(l.get("partner_id"))[1] or "")[:150]
        if pend <= 0:
            continue
        out.append({"referencia": _m2o(l["order_id"])[1], "sku_origen": prod["sku"], "almacen": "",
                    "cantidad_pendiente": pend, "fecha_esperada": fecha(l.get("date_planned")), "proveedor": _m2o(l.get("partner_id"))[1],
                    "tipo": "firme" if firme else "cotizacion", "fecha_orden": fecha(l.get("date_order"))})
    return out, _limpiar(prods)


async def seguridad() -> tuple:
    reglas = await _todo("stock.warehouse.orderpoint", [], CAMPOS["stock.warehouse.orderpoint"])
    prods = await productos_por_id([_m2o(r["product_id"])[0] for r in reglas])
    out = []
    for r in reglas:
        prod = prods.get(_m2o(r["product_id"])[0])
        if not prod:
            continue
        out.append({"sku_origen": prod["sku"], "almacen": _m2o(r.get("warehouse_id"))[1], "minimo": float(r.get("product_min_qty") or 0),
                    "maximo": float(r.get("product_max_qty") or 0), "disparador": r.get("trigger") or ""})
    return out, _limpiar(prods)


async def diagnostico() -> dict:
    """Confirma que los campos que usa el conector existen en esta version de Odoo."""
    out = {}
    for modelo, campos in CAMPOS.items():
        try:
            existentes = await odoo.rpc(modelo, "fields_get", [], {"attributes": ["type"]})
            out[modelo] = {"ok": all(c in existentes for c in campos), "faltan": [c for c in campos if c not in existentes]}
        except Exception as e:
            out[modelo] = {"ok": False, "error": str(e)[:200]}
    return out
