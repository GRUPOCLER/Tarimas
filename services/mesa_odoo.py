"""Mesa de Control E-commerce: lectura de Odoo (solo lectura; nunca crea ni modifica registros)."""
from services import odoo as _o

# modelo -> campos que la herramienta usa (seccion 7 del documento de casos de uso)
REQUERIDOS = {
    "sale.order": ["name", "state", "amount_total", "company_id"],
    "sale.order.line": ["order_id", "product_id", "name", "product_uom_qty", "price_unit", "price_subtotal"],
    "stock.picking": ["name", "state", "date_done", "origin", "picking_type_code", "company_id"],
    "account.move": ["name", "state", "amount_total", "invoice_origin", "ref", "move_type", "company_id"],
    "stock.quant": ["product_id", "quantity", "reserved_quantity", "location_id"],
}


async def diagnostico(campo_uuid: str = "l10n_mx_edi_cfdi_uuid") -> dict:
    """Verifica que existan los modelos y campos configurados y lista companias y almacenes visibles."""
    out = {"modelos": [], "companias": [], "almacenes": [], "errores": []}
    for modelo, campos in REQUERIDOS.items():
        f = await _o._fields(modelo)
        if not f:
            out["modelos"].append({"modelo": modelo, "existe": False, "faltan": campos}); continue
        faltan = [c for c in campos if c not in f]
        if modelo == "account.move" and campo_uuid not in f: faltan.append(campo_uuid + " (UUID)")
        out["modelos"].append({"modelo": modelo, "existe": True, "faltan": faltan})
    try:
        out["companias"] = [{"id": c["id"], "nombre": c["name"]} for c in await _o._rpc("res.company", "search_read", [[]], {"fields": ["name"]})]
    except Exception as e: out["errores"].append("res.company: " + str(e)[:150])
    try:
        out["almacenes"] = [{"id": w["id"], "nombre": w["name"], "codigo": w.get("code") or "", "compania": (w.get("company_id") or [0, ""])[1]}
                            for w in await _o._rpc("stock.warehouse", "search_read", [[]], {"fields": ["name", "code", "company_id"]})]
    except Exception as e: out["errores"].append("stock.warehouse: " + str(e)[:150])
    out["ok"] = not out["errores"] and all(m["existe"] and not m["faltan"] for m in out["modelos"])
    return out


async def notas_credito(folios: list, campo_uuid: str = "l10n_mx_edi_cfdi_uuid") -> dict:
    """{folio de excepcion: [notas de credito publicadas con ese folio en la referencia]}. Una sola consulta por lote."""
    res = {f: [] for f in folios}
    if not folios: return res
    campos = ["name", "state", "amount_total", "company_id", "ref"]
    if campo_uuid in await _o._fields("account.move"): campos.append(campo_uuid)
    ors = []
    for f in folios:
        ors.append(["ref", "ilike", f])
    dom = [["move_type", "=", "out_refund"], ["state", "=", "posted"]] + ["|"] * (len(ors) - 1) + ors
    for r in await _o._rpc("account.move", "search_read", [dom], {"fields": campos, "limit": 500}):
        for f in folios:
            if f.lower() in (r.get("ref") or "").lower():
                res[f].append({"name": r.get("name"), "amount_total": r.get("amount_total"), "company_id": (r.get("company_id") or [0])[0],
                               "compania": (r.get("company_id") or [0, ""])[1], "uuid": r.get(campo_uuid) or ""})
    return res
