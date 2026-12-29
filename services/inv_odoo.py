"""Lecturas de Odoo para Inventario y Operaciones. SOLO LECTURA: aqui no hay create/write/unlink.
Port de Odoo.gs (Apps Script). Timeout largo porque las existencias son miles de quants."""
import os, re
from datetime import datetime, timezone
from services import odoo as _o

TIMEOUT = float(os.getenv("INV_ODOO_TIMEOUT", "120"))


def configurado() -> bool:
    return bool(os.getenv("ODOO_URL"))


def modo_filtro() -> str:
    """Que productos entran al inventario. Por defecto: los vendibles Y comprados en Odoo (sale_ok y purchase_ok).
    INVENTARIO_FILTRO=etiqueta usa INVENTARIO_ETIQUETA (una o varias, separadas por coma); INVENTARIO_FILTRO=todos no filtra."""
    v = re.sub(r"\s", "", os.getenv("INVENTARIO_FILTRO", "")).lower()
    return v if v in ("etiqueta", "todos") else "vendible_comprado"


def etiquetas_filtro() -> list:
    """Etiquetas de INVENTARIO_ETIQUETA (solo con INVENTARIO_FILTRO=etiqueta). Vacia / TODOS = sin etiquetas."""
    v = os.getenv("INVENTARIO_ETIQUETA", "Maquinaria")
    limpio = re.sub(r"[\"'“”\s]", "", v or "")
    if re.fullmatch(r"(todos|todas|ninguna|no|-)?", limpio, re.I):
        return []
    out = []
    for x in re.split(r"[;,|]", v):
        x = x.strip().strip("\"'“” ")
        if x and x not in out:
            out.append(x)
    return out


def nombre_sin_codigo() -> str:
    """Ubicaciones internas SIN codigo de barras que tambien se leen (por su nombre completo). Por defecto solo ALM-PT/Exis (donde Odoo tiene el stock sin ubicacion). INVENTARIO_SIN_CODIGO: texto del nombre, o * para todas."""
    return (os.getenv("INVENTARIO_SIN_CODIGO", "ALM-PT/Exis") or "").strip()


LARGO_CODIGO = 40   # inv_existencias.codigo / inv_conteo_ubic.codigo son VARCHAR(40)


def filtro_producto(prefijo: str = "") -> list:
    """Terminos de dominio Odoo para limitar productos. prefijo: 'product_id.' en stock.quant, '' en product.product."""
    m = modo_filtro()
    if m == "todos":
        return []
    if m == "etiqueta":
        e = etiquetas_filtro()
        return [[prefijo + "product_tag_ids.name", "in", e]] if e else []
    return [[prefijo + "sale_ok", "=", True]]


async def rpc(model, method, args, kwargs=None):
    """Mismo canal que services.odoo._rpc (reautenticacion, omision de campos que la version no tiene)."""
    return await _o._rpc(model, method, args, kwargs, timeout=TIMEOUT)


def clave_nombre(display: str):
    m = re.match(r"^\[(.+?)\]\s*(.*)$", display or "")
    return (m.group(1), m.group(2)) if m else ("", display or "")


def fecha_odoo(d: datetime) -> str:
    if d.tzinfo:
        d = d.astimezone(timezone.utc).replace(tzinfo=None)
    return d.strftime("%Y-%m-%d %H:%M:%S")


def parse_odoo(s):
    s = (s or "").strip()
    return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S") if s else None


def norm_sku(s) -> str:
    """Igual que norm_clave: no se quitan puntos ni guiones (RMW1.5-0 y RMW150 son productos distintos)."""
    return re.sub(r"\s+", "", re.sub(r"[\u2010-\u2015\u2212]", "-", str(s or "").upper()))


def _trozos(lista, n):
    for i in range(0, len(lista), n):
        yield lista[i:i + n]


async def _leer_paginado(model, dom, fields, lote=2000, order="id"):
    out, off = [], 0
    while True:
        pag = await rpc(model, "search_read", [dom], {"fields": fields, "limit": lote, "offset": off, "order": order})
        out += pag
        off += lote
        if len(pag) < lote:
            return out


async def existencias_odoo():
    """stock.quant internos (ubicacion sin codigo de barras: se usa su nombre completo como codigo). [{barcode, clave, nombre, cantidad, reservado}]"""
    ns = nombre_sin_codigo()
    dom = [["location_id.usage", "=", "internal"], ["quantity", ">", 0]] + filtro_producto("product_id.")
    if ns != "*":
        dom += ["|", ["location_id.barcode", "!=", False]] + ([["location_id.complete_name", "ilike", ns]] if ns else [["location_id.barcode", "!=", False]])
    quants = await _leer_paginado("stock.quant", dom, ["product_id", "location_id", "quantity", "reserved_quantity"])
    loc_ids = sorted({q["location_id"][0] for q in quants if q.get("location_id")})
    prod_ids = sorted({q["product_id"][0] for q in quants if q.get("product_id")})
    barcodes, prods = {}, {}
    for t in _trozos(loc_ids, 500):
        for l in await rpc("stock.location", "search_read", [[["id", "in", t]]], {"fields": ["barcode", "complete_name"]}):
            bc_ = (l.get("barcode") or "").strip()
            if not bc_ and ns and (ns == "*" or ns.lower() in (l.get("complete_name") or "").lower()):
                bc_ = (l.get("complete_name") or "").strip()   # sin codigo de barras: se usa el nombre completo
            barcodes[l["id"]] = bc_[:LARGO_CODIGO] or None
    for t in _trozos(prod_ids, 500):
        for p in await rpc("product.product", "search_read", [[["id", "in", t]]], {"fields": ["default_code", "name"]}):
            prods[p["id"]] = (p.get("default_code") or "", p.get("name") or "")
    out = []
    for q in quants:
        bc = barcodes.get(q["location_id"][0]) if q.get("location_id") else None
        if not bc:
            continue
        p = prods.get(q["product_id"][0]) or clave_nombre(q["product_id"][1])
        out.append({"barcode": str(bc), "clave": p[0] or p[1], "nombre": p[1],
                    "cantidad": q.get("quantity") or 0, "reservado": q.get("reserved_quantity") or 0})
    return out


_CAMPOS_LINEA = ["date", "product_id", "location_id", "location_dest_id", "quantity", "picking_id", "reference"]


async def _formatear_lineas(lineas):
    """stock.move.line -> movimientos legibles (ubicacion, producto, tipo, OV, cliente)."""
    if not lineas:
        return []
    locs, prod_ids, pk_ids = set(), set(), set()
    for l in lineas:
        if l.get("location_id"): locs.add(l["location_id"][0])
        if l.get("location_dest_id"): locs.add(l["location_dest_id"][0])
        if l.get("product_id"): prod_ids.add(l["product_id"][0])
        if l.get("picking_id"): pk_ids.add(l["picking_id"][0])
    nombres, prods, pickings = {}, {}, {}
    for t in _trozos(sorted(locs), 500):
        for l in await rpc("stock.location", "search_read", [[["id", "in", t]]], {"fields": ["barcode", "complete_name"]}):
            nombres[l["id"]] = l.get("barcode") or l.get("complete_name") or str(l["id"])
    for t in _trozos(sorted(prod_ids), 500):
        for p in await rpc("product.product", "search_read", [[["id", "in", t]]], {"fields": ["default_code", "name"]}):
            prods[p["id"]] = (p.get("default_code") or "", p.get("name") or "")
    for t in _trozos(sorted(pk_ids), 500):
        dom = [["id", "in", t]]
        try:
            rows = await rpc("stock.picking", "search_read", [dom], {"fields": ["name", "origin", "picking_type_code", "sale_id", "partner_id"]})
        except Exception:
            rows = await rpc("stock.picking", "search_read", [dom], {"fields": ["name", "origin", "picking_type_code", "partner_id"]})
        for p in rows:
            pickings[p["id"]] = p
    out = []
    for l in lineas:
        p = pickings.get(l["picking_id"][0]) if l.get("picking_id") else None
        t = p.get("picking_type_code") if p else ""
        tipo = "OV" if t == "outgoing" else "traslado" if t == "internal" else "entrada" if t == "incoming" else "ajuste"
        ov = ((p.get("sale_id") or [0, ""])[1] if p and p.get("sale_id") else (p.get("origin") if p else "")) or ""
        pr = prods.get(l["product_id"][0], ("", "")) if l.get("product_id") else ("", "")
        out.append({"id": l["id"], "fecha": l.get("date"), "producto": pr[0] or pr[1], "descripcion": pr[1],
                    "cantidad": l.get("quantity") or 0,
                    "origen": nombres.get(l["location_id"][0], "") if l.get("location_id") else "",
                    "destino": nombres.get(l["location_dest_id"][0], "") if l.get("location_dest_id") else "",
                    "tipo": tipo, "picking": p["name"] if p else (l.get("reference") or ""), "ov": ov,
                    "cliente": p["partner_id"][1] if p and p.get("partner_id") else ""})
    return out


async def _lineas_hechas(dom_extra, desde: datetime, hasta: datetime = None):
    dom = [["state", "=", "done"], ["date", ">=", fecha_odoo(desde)]] + dom_extra
    if hasta:
        dom.insert(2, ["date", "<=", fecha_odoo(hasta)])
    return await _leer_paginado("stock.move.line", dom, _CAMPOS_LINEA, order="date")


async def movimientos_odoo(codigos, desde: datetime, hasta: datetime):
    """Movimientos hechos entre desde y hasta que tocan alguna de las ubicaciones (por codigo de barras)."""
    cods = sorted({c for c in codigos if c})
    if not cods:
        return []
    ids = []
    for t in _trozos(cods, 500):
        for l in await rpc("stock.location", "search_read", [[["barcode", "in", t]]], {"fields": ["barcode"]}):
            ids.append(l["id"])
    ns = nombre_sin_codigo()   # ubicaciones sin codigo de barras que tambien se leen en el inventario (Exis): sus movimientos tambien cuentan
    if ns and ns != "*":
        for l in await rpc("stock.location", "search_read", [[["complete_name", "ilike", ns], ["usage", "=", "internal"], ["barcode", "=", False]]], {"fields": ["id"]}):
            if l["id"] not in ids: ids.append(l["id"])
    por_id = {}
    for t in _trozos(ids, 400):
        for l in await _lineas_hechas(["|", ["location_id", "in", t], ["location_dest_id", "in", t]], desde, hasta):
            por_id[l["id"]] = l
    return await _formatear_lineas(list(por_id.values()))


async def almacenes_de_ubicaciones(codigos):
    """Almacen (stock.warehouse) de cada ubicacion: {porCodigo, whIds}. Si Odoo no lo informa, 1er segmento del nombre."""
    cods = sorted({c for c in codigos if c})
    por_codigo, wh_ids = {}, {}
    for t in _trozos(cods, 500):
        dom = [[["barcode", "in", t]]]
        try:
            locs = await rpc("stock.location", "search_read", dom, {"fields": ["barcode", "warehouse_id", "complete_name"]})
            for l in locs:
                if l.get("warehouse_id"):
                    por_codigo[l["barcode"]] = l["warehouse_id"][1]
                    wh_ids[l["warehouse_id"][0]] = l["warehouse_id"][1]
                else:
                    por_codigo[l["barcode"]] = (l.get("complete_name") or "").split("/")[0] or None
        except Exception:
            for l in await rpc("stock.location", "search_read", dom, {"fields": ["barcode", "complete_name"]}):
                por_codigo[l["barcode"]] = (l.get("complete_name") or "").split("/")[0] or None
    return {"porCodigo": por_codigo, "whIds": wh_ids}


async def salidas_almacen(wh_ids, productos, desde, hasta, excluir_codigos):
    """Movimientos hechos que SALEN de ubicaciones internas de esos almacenes y que NO estan en el conteo (mal surtido)."""
    prods = sorted({p for p in productos if p})
    out = []
    if not wh_ids or not prods:
        return out
    excl = []
    for t in _trozos(sorted({c for c in excluir_codigos if c}), 500):
        for l in await rpc("stock.location", "search_read", [[["barcode", "in", t]]], {"fields": ["id"]}):
            excl.append(l["id"])
    for wid, wnombre in wh_ids.items():
        por_id = {}
        for t in _trozos(prods, 200):
            extra = [["location_id.warehouse_id", "=", int(wid)], ["location_id.usage", "=", "internal"], ["product_id.default_code", "in", t]]
            if excl:
                extra.append(["location_id", "not in", excl[:5000]])
            for l in await _lineas_hechas(extra, desde, hasta):
                por_id[l["id"]] = l
        for m in await _formatear_lineas(list(por_id.values())):
            m["almacen"] = wnombre
            out.append(m)
    return out


async def salidas_pendientes(claves, almacenes=None):
    """Salidas (outgoing) aun no hechas: {CLAVE_NORM: {demanda, reservado, docs}}. Odoo 17+: stock.move.quantity = reservado."""
    out = {}
    lista = sorted({c for c in claves if c})
    for t in _trozos(lista, 300):
        dom = [["picking_type_id.code", "=", "outgoing"], ["state", "in", ["confirmed", "waiting", "partially_available", "assigned"]],
               ["product_id.default_code", "in", t]]
        if almacenes:
            dom.append(["picking_type_id.warehouse_id.name", "in", almacenes])
        for m in await rpc("stock.move", "search_read", [dom], {"fields": ["product_id", "product_uom_qty", "quantity", "state", "picking_id", "reference"]}):
            cd = clave_nombre(m["product_id"][1] if m.get("product_id") else "")[0]
            if not cd:
                continue
            o = out.setdefault(norm_sku(cd), {"demanda": 0, "reservado": 0, "docs": []})
            d, r = m.get("product_uom_qty") or 0, m.get("quantity") or 0
            o["demanda"] += d
            o["reservado"] += r
            o["docs"].append({"doc": (m["picking_id"][1] if m.get("picking_id") else "") or m.get("reference") or "", "estado": m.get("state"), "demanda": d, "reservado": r})
    return out


async def salidas_hechas(codigos, claves, dias=15):
    """Para SOBRANTES: movimientos hechos en los ultimos dias que SALEN de las ubicaciones dadas hacia fuera de ellas."""
    cods = sorted({c for c in codigos if c})
    prods = sorted({c for c in claves if c})
    out = {}
    if not cods or not prods:
        return out
    from datetime import timedelta
    desde = datetime.utcnow() - timedelta(days=dias or 15)
    por_id, conjunto = {}, set(cods)
    for tc in _trozos(cods, 500):
        for tp in _trozos(prods, 200):
            for l in await _lineas_hechas([["location_id.barcode", "in", tc], ["product_id.default_code", "in", tp]], desde):
                por_id[l["id"]] = l
    for m in await _formatear_lineas(list(por_id.values())):
        if m["destino"] in conjunto:
            continue
        o = out.setdefault(norm_sku(m["producto"]), {"cantidad": 0, "docs": []})
        o["cantidad"] += m["cantidad"]
        o["docs"].append({"doc": m["picking"], "tipo": m["tipo"], "fecha": m["fecha"], "origen": m["origen"], "destino": m["destino"], "cantidad": m["cantidad"]})
    return out


async def almacenes_odoo():
    return [{"codigo": w.get("code") or "", "nombre": w.get("name") or ""}
            for w in await rpc("stock.warehouse", "search_read", [[]], {"fields": ["name", "code"]})]


async def catalogo_almacenes():
    """Catalogo de 'almacenes' de Odoo para elegir a cual pertenece un producto. Solo lectura. Une:
      - stock.warehouse (tambien los archivados);
      - ubicaciones raiz tipo vista (sin padre): asi aparecen los almacenes virtuales que en Odoo son una ubicacion y no un stock.warehouse.
    [{"nombre","codigo","tipo": "almacen"|"ubicacion","id","activo"}]"""
    out, vistos = [], set()
    for w in await rpc("stock.warehouse", "search_read", [[["active", "in", [True, False]]]], {"fields": ["name", "code", "active"]}):
        nom = (w.get("name") or "").strip()
        if nom: out.append({"nombre": nom, "codigo": w.get("code") or "", "tipo": "almacen", "id": w["id"], "activo": bool(w.get("active", True))}); vistos.add(nom.upper()); vistos.add((w.get("code") or "").upper())
    try:
        for l in await rpc("stock.location", "search_read", [[["location_id", "=", False], ["usage", "=", "view"], ["active", "in", [True, False]]]], {"fields": ["name", "complete_name", "active"]}):
            nom = (l.get("complete_name") or l.get("name") or "").strip()
            if nom and nom.upper() not in vistos: out.append({"nombre": nom, "codigo": "", "tipo": "ubicacion", "id": l["id"], "activo": bool(l.get("active", True))}); vistos.add(nom.upper())
    except Exception:
        pass   # el catalogo de almacenes ya sirve aunque no se puedan leer las ubicaciones raiz
    return sorted(out, key=lambda a: (not a["activo"], a["nombre"].upper()))


async def _resuelve_almacen(almacen):
    """('almacen', id) si es un stock.warehouse (por nombre o codigo) o ('ubicacion', id) si es una ubicacion raiz."""
    alm = (almacen or "").strip()
    ws = await rpc("stock.warehouse", "search_read", [[["active", "in", [True, False]], "|", ["name", "=", alm], ["code", "=", alm]]], {"fields": ["name"], "limit": 1})
    if ws: return "almacen", ws[0]["id"]
    ls = await rpc("stock.location", "search_read", [[["active", "in", [True, False]], "|", ["complete_name", "=", alm], ["name", "=", alm]]], {"fields": ["name"], "limit": 1})
    if ls: return "ubicacion", ls[0]["id"]
    raise ValueError(f"Odoo no tiene el almacen «{alm}»")


async def _dominio_almacen(almacen, prefijo="location_id."):
    """Dominio 'todo lo que hay en ese almacen' (ubicaciones internas). prefijo: 'location_id.' en stock.quant, '' en stock.location."""
    tipo, wid = await _resuelve_almacen(almacen)
    if tipo == "almacen": return [[prefijo + "usage", "=", "internal"], [prefijo + "warehouse_id", "=", wid]]
    return [[prefijo + "usage", "=", "internal"], [prefijo[:-1] if prefijo else "id", "child_of", wid]]


async def existencias_almacen(almacen, incluir_vacias=False):
    """Solo lectura. Existencias de un almacen de Odoo para armar un conteo: [{codigo, ubicacion, clave, nombre, cantidad, reservado}] y, si se pide,
    las ubicaciones internas sin existencia. El codigo de la ubicacion es su codigo de barras o, si no tiene, su nombre completo."""
    dom = await _dominio_almacen(almacen) + [["quantity", ">", 0]] + filtro_producto("product_id.")
    quants = await _leer_paginado("stock.quant", dom, ["product_id", "location_id", "quantity", "reserved_quantity"])
    loc_ids = sorted({q["location_id"][0] for q in quants if q.get("location_id")})
    prod_ids = sorted({q["product_id"][0] for q in quants if q.get("product_id")})
    locs, prods = {}, {}
    for t in _trozos(loc_ids, 500):
        for l in await rpc("stock.location", "search_read", [[["id", "in", t]]], {"fields": ["barcode", "complete_name"]}):
            locs[l["id"]] = ((l.get("barcode") or "").strip(), (l.get("complete_name") or "").strip())
    for t in _trozos(prod_ids, 500):
        for p in await rpc("product.product", "search_read", [[["id", "in", t]]], {"fields": ["default_code", "name"]}):
            prods[p["id"]] = (p.get("default_code") or "", p.get("name") or "")
    filas = []
    for q in quants:
        bc, nom = locs.get(q["location_id"][0], ("", ""))
        p = prods.get(q["product_id"][0]) or clave_nombre(q["product_id"][1])
        filas.append({"codigo": bc or nom, "ubicacion": nom, "clave": p[0] or p[1], "nombre": p[1], "cantidad": q.get("quantity") or 0, "reservado": q.get("reserved_quantity") or 0})
    vacias = []
    if incluir_vacias:
        con = {f["codigo"] for f in filas}
        for l in await _leer_paginado("stock.location", await _dominio_almacen(almacen, ""), ["barcode", "complete_name"]):
            cod = ((l.get("barcode") or "").strip() or (l.get("complete_name") or "").strip())
            if cod and cod not in con: vacias.append({"codigo": cod, "ubicacion": (l.get("complete_name") or "").strip()})
    return {"filas": filas, "vacias": vacias}


async def existencia_en_almacen(almacen, claves):
    """Solo lectura. Existencia de cada clave (default_code) en el almacen de Odoo indicado (nombre o codigo; puede ser un stock.warehouse o una ubicacion raiz),
    sumando sus ubicaciones internas. {CLAVE_MAYUS: {"existe", "cantidad", "reservado"}}; lanza error si el almacen no existe o Odoo no responde."""
    base = await _dominio_almacen(almacen)
    cl = sorted({(c or "").strip() for c in claves if (c or "").strip()})
    cand = sorted({v for c in cl for v in (c, c.upper())})
    ids = {}
    for t in _trozos(cand, 500):
        for p in await rpc("product.product", "search_read", [[["default_code", "in", t]]], {"fields": ["default_code"]}):
            ids[p["id"]] = (p.get("default_code") or "").upper()
    out = {c.upper(): {"existe": c.upper() in set(ids.values()), "cantidad": 0.0, "reservado": 0.0} for c in cl}
    for t in _trozos(sorted(ids), 500):
        for q in await rpc("stock.quant", "search_read", [base + [["product_id", "in", t]]], {"fields": ["product_id", "quantity", "reserved_quantity"]}):
            k = ids.get(q["product_id"][0])
            if k in out: out[k]["cantidad"] += q.get("quantity") or 0; out[k]["reservado"] += q.get("reserved_quantity") or 0
    return out


async def costos_odoo(claves):
    """standard_price por clave (default_code; si no, codigo de barras). {clave: costo}"""
    encontrados = {}
    for t in _trozos(list(claves), 300):
        for p in await rpc("product.product", "search_read", [[["default_code", "in", t]]], {"fields": ["default_code", "standard_price"], "context": {"active_test": False}}):
            k, c = (p.get("default_code") or "").strip(), p.get("standard_price") or 0
            if not k or (encontrados.get(k, 0) > 0):
                continue
            encontrados[k] = c
    resto = [k for k in claves if k not in encontrados]
    for t in _trozos(resto, 300):
        for p in await rpc("product.product", "search_read", [[["barcode", "in", t]]], {"fields": ["barcode", "standard_price"], "context": {"active_test": False}}):
            k = (p.get("barcode") or "").strip()
            if k and not (encontrados.get(k, 0) > 0):
                encontrados[k] = p.get("standard_price") or 0
    return encontrados


async def descripciones_odoo(claves):
    """Nombre del producto en Odoo por clave (default_code). {NORM(clave): (clave_odoo, nombre)}. Solo lectura."""
    res = {}
    claves = sorted({c for c in claves if c})
    for t in _trozos(claves, 300):
        for p in await rpc("product.product", "search_read", [[["default_code", "in", t]]], {"fields": ["default_code", "name"], "context": {"active_test": False}}):
            k = (p.get("default_code") or "").strip()
            if k and norm_sku(k) not in res:
                res[norm_sku(k)] = (k, (p.get("name") or "").strip())
    return res


def _sin_acentos(t):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", str(t or "")) if unicodedata.category(c) != "Mn").upper()


async def recibos_recientes(dias=14):
    """Recibos (entradas) hechos en los ultimos `dias`. SOLO LECTURA.
    ACOMODO_GENERICA = texto del nombre de la ubicacion generica/recibo (ej. 'GENERICA'); si esta vacio no se filtra el destino.
    [{picking, fecha, recibido_por, lineas:[{clave, nombre, cantidad}]}]"""
    from datetime import timedelta
    desde = fecha_odoo(datetime.utcnow() - timedelta(days=dias))
    pks = await rpc("stock.picking", "search_read", [[["picking_type_id.code", "=", "incoming"], ["state", "=", "done"], ["date_done", ">=", desde]]],
                    {"fields": ["name", "date_done", "create_uid", "picking_type_id"], "order": "date_done desc", "limit": 300})
    if not pks:
        return []
    tipos = {}
    try:
        for t in await rpc("stock.picking.type", "search_read", [[["id", "in", sorted({p["picking_type_id"][0] for p in pks if p.get("picking_type_id")})]]], {"fields": ["warehouse_id"]}):
            if t.get("warehouse_id"):
                tipos[t["id"]] = (t["warehouse_id"][0], t["warehouse_id"][1])
    except Exception:
        pass
    por_id = {p["id"]: p for p in pks}
    campos = ["picking_id", "product_id", "location_dest_id", "quantity"]
    try:
        movs = await rpc("stock.move.line", "search_read", [[["picking_id", "in", list(por_id)]]], {"fields": campos})
    except Exception:
        movs = await rpc("stock.move.line", "search_read", [[["picking_id", "in", list(por_id)]]], {"fields": ["picking_id", "product_id", "location_dest_id", "qty_done"]})
        for m in movs:
            m["quantity"] = m.pop("qty_done", 0)
    gen = _sin_acentos(os.getenv("ACOMODO_GENERICA", ""))
    filtro = filtro_producto()
    permitidos = None
    if filtro:
        ids = sorted({m["product_id"][0] for m in movs if m.get("product_id")})
        permitidos = set()
        for t in _trozos(ids, 500):
            for p in await rpc("product.product", "search_read", [[["id", "in", t]] + filtro], {"fields": ["id"]}):
                permitidos.add(p["id"])
    out = {}
    for m in movs:
        if not m.get("product_id") or not m.get("picking_id"):
            continue
        if permitidos is not None and m["product_id"][0] not in permitidos:
            continue
        if gen and gen not in _sin_acentos((m.get("location_dest_id") or [0, ""])[1]):
            continue
        clave, nombre = clave_nombre(m["product_id"][1])
        p = por_id.get(m["picking_id"][0])
        if not p:
            continue
        r = out.setdefault(p["id"], {"picking": p["name"], "fecha": parse_odoo(p.get("date_done")), "recibido_por": (p.get("create_uid") or [0, ""])[1], "lineas": {},
                                          "almacen_id": (tipos.get((p.get("picking_type_id") or [0])[0]) or (None, ""))[0], "almacen": (tipos.get((p.get("picking_type_id") or [0])[0]) or (None, ""))[1]})
        k = norm_sku(clave) or clave
        l = r["lineas"].setdefault(k, {"clave": clave, "nombre": nombre, "cantidad": 0})
        l["cantidad"] += m.get("quantity") or 0
    res = []
    for r in out.values():
        r["lineas"] = list(r["lineas"].values())
        res.append(r)
    return sorted(res, key=lambda r: r["fecha"] or datetime.min, reverse=True)


async def almacen_por_codigo(codigos):
    """{codigo de barras de la ubicacion: (id, nombre) del almacen de Odoo}. SOLO LECTURA."""
    out = {}
    for t in _trozos(sorted({c for c in codigos if c}), 500):
        for l in await rpc("stock.location", "search_read", [[["barcode", "in", t]]], {"fields": ["barcode", "warehouse_id"]}):
            if l.get("warehouse_id"):
                out[l["barcode"]] = (l["warehouse_id"][0], l["warehouse_id"][1])
    return out
