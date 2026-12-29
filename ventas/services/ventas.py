"""Calculo de ventas por vendedor a partir de FACTURAS de Odoo (fecha de factura, subtotal sin IVA).
Reglas de negocio:
- Solo facturas de cliente publicadas (state=posted: ni borrador ni cancelado) y, por defecto, tambien se restan las notas de credito de cliente (out_refund).
- Se excluye el producto con codigo 'anticipo' (variable CODIGOS_ANTICIPO, separada por comas).
- Monto = price_subtotal de cada linea de producto. Piezas = cantidad.
- Las reglas de exclusion (por vendedor o '*') quitan lineas: efecto 'todo' (monto y piezas) o 'piezas' (cuentan monto, no piezas; p. ej. flete).
Nombres de campos de Odoo v19 a confirmar contra la base real: account.move(move_type, state, invoice_date, invoice_user_id, partner_id),
account.move.line(move_id, product_id, quantity, price_subtotal, display_type), product.product(default_code), res.partner(category_id)."""
import calendar
import contextvars
import functools
import os
from collections import defaultdict
from ventas.services import odoo

SIN_ZONA = "SIN ETIQUETA"
SIN_ASIGNAR = "SIN ASIGNAR"
# Si la peticion pide contar las ventas intercompania (?interco=1). Lo fija un middleware por peticion.
INTERCO = contextvars.ContextVar("interco", default=False)


def rango(periodo: str):
    a, m = int(periodo[:4]), int(periodo[5:7])
    return f"{a:04d}-{m:02d}-01", f"{a:04d}-{m:02d}-{calendar.monthrange(a, m)[1]:02d}"


def _n(s) -> str:
    return " ".join(str(s or "").split()).upper()


def _aplica(regla: dict, vendedor: str) -> bool:
    return regla["activa"] and regla["vendedor"] in ("*", vendedor)


def clasificar(linea: dict, catalogo: dict, reglas: list):
    """Devuelve (None | 'todo' | 'piezas', motivo). Gana 'todo' sobre 'piezas'."""
    cat = {**(linea.get("cat_origen") or {}), **{k: v for k, v in catalogo.get(_n(linea["codigo"]), {}).items() if v}}
    res, motivo = None, ""
    for r in reglas:
        if not _aplica(r, linea["vendedor"]):
            continue
        v = _n(r["valor"])
        t = r["tipo"]
        hit = ((t == "cliente" and v in _n(linea["cliente"])) or (t == "codigo" and v == _n(linea["codigo"])) or
               (t == "marca" and v == _n(cat.get("marca"))) or (t == "division" and v == _n(cat.get("division"))) or
               (t == "grupo" and v == _n(cat.get("grupo"))) or (t == "etiqueta" and v in {_n(e) for e in linea.get("etiquetas", [])}))
        if hit:
            if r["efecto"] == "todo":
                return "todo", f"{t}={r['valor']}"
            res, motivo = "piezas", f"{t}={r['valor']}"
    return res, motivo


def calcular(lineas: list, catalogo: dict, reglas: list) -> dict:
    """Agrega por vendedor y cliente. Devuelve totales, detalle por cliente/division y un resumen de lo excluido."""
    por_e = defaultdict(lambda: {"monto": 0.0, "piezas": 0.0, "monto_marcado": 0.0, "vendedores": {}, "divisiones": {}})
    por_v = defaultdict(lambda: {"monto": 0.0, "piezas": 0.0, "monto_marcado": 0.0, "clientes": {}, "divisiones": {}, "grupos": {}, "marcas": {}, "div_marca": {}})
    excl = defaultdict(lambda: {"lineas": 0, "monto": 0.0})
    sin_cat = set()
    for l in lineas:
        signo = -1 if l.get("nota_credito") else 1
        monto, pzs = signo * l["subtotal"], signo * l["cantidad"]
        ef, motivo = clasificar(l, catalogo, reglas)
        if ef == "todo":
            e = excl[motivo]; e["lineas"] += 1; e["monto"] += monto
            continue
        cat = catalogo.get(_n(l["codigo"]))
        if not cat:
            sin_cat.add(l["codigo"])
        if l.get("cat_origen"):   # datos del otro ERP (fabricante/grupo) cuando el catalogo no los tiene
            cat = {**l["cat_origen"], **{k: v for k, v in (cat or {}).items() if v}}
        e = por_e[l.get("equipo") or SIN_EQUIPO]
        ev = e["vendedores"].setdefault(l["vendedor"], {"monto": 0.0, "piezas": 0.0})
        e["monto"] += monto; ev["monto"] += monto
        if ef == "piezas":
            e["monto_marcado"] += monto
        else:
            e["piezas"] += pzs; ev["piezas"] += pzs
        ed = e["divisiones"].setdefault((cat or {}).get("division") or "SIN CATEGORIA", {"monto": 0.0, "piezas": 0.0})
        ed["monto"] += monto
        if ef != "piezas":
            ed["piezas"] += pzs
        v = por_v[l["vendedor"]]
        v["monto"] += monto
        if ef == "piezas":
            v["monto_marcado"] += monto
        else:
            v["piezas"] += pzs
        c = v["clientes"].setdefault(l["cliente_id"], {"cliente": l["cliente"], "etiquetas": l.get("etiquetas", []), "monto": 0.0, "piezas": 0.0})
        c["monto"] += monto
        if ef != "piezas":
            c["piezas"] += pzs
        div = (cat or {}).get("division") or "SIN CATEGORIA"
        for dic, clave in ((v["divisiones"], div), (v["grupos"], (div, (cat or {}).get("grupo") or "SIN GRUPO")),
                           (v["marcas"], (cat or {}).get("marca") or "SIN MARCA"),
                           (v["div_marca"], (div, (cat or {}).get("marca") or "SIN MARCA"))):
            d = dic.setdefault(clave, {"monto": 0.0, "piezas": 0.0})
            d["monto"] += monto
            if ef != "piezas":
                d["piezas"] += pzs
    return {"vendedores": dict(por_v), "equipos": dict(por_e), "excluido": {k: v for k, v in excl.items()}, "codigos_sin_categoria": sorted(sin_cat)[:50]}


def zona_de(etiquetas: list) -> str:
    zonas = [z.strip().upper() for z in os.getenv("ZONAS_ETIQUETAS", "").split(",") if z.strip()]
    for e in etiquetas:
        if (not zonas) or e.upper() in zonas:
            return e.upper()
    return SIN_ZONA


_CACHE: dict = {}
_LOCKS: dict = {}
SIN_EQUIPO = "SIN EQUIPO"
_TIENE_EQUIPO: dict = {}


async def _campo_equipo() -> bool:
    """account.move.team_id (Equipo de ventas). Se confirma una vez con fields_get; si no existe se agrupa todo en SIN EQUIPO."""
    if "v" not in _TIENE_EQUIPO:
        try:
            campos = await odoo.rpc("account.move", "fields_get", [[]], {"attributes": ["string"]})
            _TIENE_EQUIPO["v"] = isinstance(campos, dict) and "team_id" in campos
        except Exception:
            return False   # no se memoriza el fallo: se reintenta en la siguiente consulta
    return _TIENE_EQUIPO["v"]


def filtrar_equipo(lineas: list, equipo: str = None) -> list:
    return [l for l in lineas if l.get("equipo") == equipo] if equipo else lineas


def _ttl(periodo: str) -> int:
    """Mes en curso: 10 min. Meses cerrados: 6 h (las facturas publicadas casi no cambian)."""
    from datetime import datetime
    return 600 if periodo >= datetime.now().strftime("%Y-%m") else 21600


def limpiar_cache() -> int:
    n = len(_CACHE); _CACHE.clear()
    for c in _REF.values():
        c.clear()
    return n


async def lineas_facturas(periodo: str, vendedor: str = None, incluir_notas_credito: bool = True) -> list:
    """Odoo (el mes completo, con cache) + ventas importadas de otro ERP (siempre frescas, estan en nuestra base).
    Vendedor y notas de credito se filtran aqui en memoria: una sola lectura de Odoo por mes sirve a todos los usuarios y filtros."""
    odoo_l = await _lineas_odoo_cache(periodo)
    if vendedor:
        odoo_l = [l for l in odoo_l if l["vendedor"] == vendedor]
    if not incluir_notas_credito:
        odoo_l = [l for l in odoo_l if not l["nota_credito"]]
    ext = await lineas_externas(periodo, vendedor, incluir_notas_credito, INTERCO.get())
    return odoo_l + ext if ext else odoo_l


_RE_SOC = None


@functools.lru_cache(maxsize=50000)
def norm_nombre(t) -> str:
    """Nombre de cliente comparable: sin acentos ni signos, mayusculas, sin 'S.A. DE C.V.' y similares."""
    import re, unicodedata
    global _RE_SOC
    if _RE_SOC is None:
        _RE_SOC = re.compile(r"\b(S ?A ?P ?I? DE C ?V|S DE R ?L( DE C ?V)?|S ?A DE C ?V|SA DE CV|S ?C|A ?C|SAS|SAPI DE CV)\b$")
    x = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode().upper()
    x = re.sub(r"[^A-Z0-9 ]+", " ", x.replace(".", ""))
    x = re.sub(r"\s+", " ", x).strip()
    for _ in range(2):
        x = _RE_SOC.sub("", x).strip()
    return x


async def lineas_externas(periodo: str, vendedor: str = None, notas: bool = True, interco: bool = False) -> list:
    from sqlalchemy import select
    from ventas.db import AsyncSessionLocal
    from ventas.models import VentaExterna, EquivalenciaVendedor, AsignacionCliente
    async with AsyncSessionLocal() as db:
        filas = (await db.execute(select(VentaExterna).where(VentaExterna.periodo == periodo))).scalars().all()
        if not filas:
            return []
        eqs = (await db.execute(select(EquivalenciaVendedor))).scalars().all()
        asig = {a.cliente_n: a for a in (await db.execute(select(AsignacionCliente))).scalars()}
    eq = {e.origen_n: e for e in eqs}
    equipo_de = {}
    for e in eqs:
        if e.equipo:
            equipo_de.setdefault(e.vendedor, e.equipo)
    out = []
    for f in filas:
        if f.interco and not interco:
            continue
        if not notas and float(f.total) < 0:
            continue
        a = asig.get(norm_nombre(f.cliente))      # la cartera de clientes manda sobre el vendedor que trae el archivo
        e = eq.get(_n(f.vendedor_origen))
        if a:
            vend, equipo = a.vendedor, a.equipo or equipo_de.get(a.vendedor) or SIN_EQUIPO
        else:
            vend, equipo = (e.vendedor if e else SIN_ASIGNAR), (e.equipo if e and e.equipo else SIN_EQUIPO)
        if vendedor and vend != vendedor:
            continue
        out.append({"vendedor": vend, "equipo": equipo, "cliente_id": f"ext:{f.sociedad}:{f.cliente_cod or f.cliente}",
                    "cliente": f.cliente or "", "fecha": f.fecha.isoformat() if f.fecha else None, "codigo": f.codigo or "", "cantidad": float(f.cantidad), "subtotal": float(f.total), "costo": float(f.costo) if f.costo is not None else None,
                    "nota_credito": False, "etiquetas": [], "interco": bool(f.interco), "fuente": f.sociedad,
                    "cat_origen": {"marca": f.fabricante if f.fabricante and "ning" not in f.fabricante.lower() else None, "grupo": f.grupo or None}})
    return out


async def _lineas_odoo_cache(periodo: str) -> list:
    """Lineas de facturas de Odoo del mes completo (facturas y notas de credito, todos los vendedores) con cache en memoria.
    Evita repetir lecturas a Odoo entre pestanas, usuarios y filtros. Las listas devueltas no se modifican: los filtros crean listas nuevas."""
    import asyncio, time
    clave = (periodo, os.getenv("ODOO_COMPANY_ID", ""))
    hit = _CACHE.get(clave)
    if hit and time.time() - hit[0] < _ttl(periodo):
        return hit[1]
    lock = _LOCKS.setdefault(clave, asyncio.Lock())
    async with lock:   # si dos pantallas piden lo mismo a la vez, solo una consulta va a Odoo
        hit = _CACHE.get(clave)
        if hit and time.time() - hit[0] < _ttl(periodo):
            return hit[1]
        datos = await _lineas_facturas_odoo(periodo)
        _CACHE[clave] = (time.time(), datos)
        return datos


_REF: dict = {"prod": {}, "cli": {}, "tag": {}}
_REF_TTL = 1800


async def _referencias(clase: str, ids: list, leer) -> dict:
    """Datos de referencia (codigo de producto, etiquetas de cliente, nombre de etiqueta) con cache de 30 min: los mismos productos y clientes
    aparecen mes tras mes, asi que un reporte de varios meses los lee de Odoo una sola vez. `leer(ids)` trae solo los que faltan."""
    import time
    ahora, cache = time.time(), _REF[clase]
    faltan = [i for i in ids if i not in cache or ahora - cache[i][0] >= _REF_TTL]
    for i in range(0, len(faltan), 400):
        for k, v in (await leer(faltan[i:i + 400])).items():
            cache[k] = (ahora, v)
    return {i: cache[i][1] for i in ids if i in cache}


async def _lineas_facturas_odoo(periodo: str) -> list:
    d, h = rango(periodo)
    tipos = ["out_invoice", "out_refund"]
    dom = [["move_type", "in", tipos], ["state", "=", "posted"], ["invoice_date", ">=", d], ["invoice_date", "<=", h]]
    cia = os.getenv("ODOO_COMPANY_ID")
    if cia:
        dom.append(["company_id", "=", int(cia)])
    con_equipo = await _campo_equipo()
    moves = await odoo.search_read("account.move", dom, ["id", "invoice_user_id", "partner_id", "move_type", "invoice_date"] + (["team_id"] if con_equipo else []))
    if not moves:
        return []
    mv = {m["id"]: m for m in moves}
    import asyncio
    ids = list(mv)
    sem = asyncio.Semaphore(3)   # hasta 3 lecturas en paralelo para no saturar a Odoo

    async def _trozo(chunk):
        async with sem:
            return await odoo.search_read("account.move.line", [["move_id", "in", chunk], ["display_type", "=", "product"], ["product_id", "!=", False]],
                                          ["move_id", "product_id", "quantity", "price_subtotal"])
    lineas_raw = [l for parte in await asyncio.gather(*[_trozo(ids[i:i + 400]) for i in range(0, len(ids), 400)]) for l in parte]
    ctx = {"context": {"active_test": False}}

    async def _prods(ids):
        return {p["id"]: p.get("default_code") or "" for p in await odoo.rpc("product.product", "read", [ids, ["default_code"]], ctx)}

    async def _clis(ids):
        return {p["id"]: p.get("category_id") or [] for p in await odoo.rpc("res.partner", "read", [ids, ["category_id"]], ctx)}

    async def _tags(ids):
        return {t["id"]: t["name"] for t in await odoo.rpc("res.partner.category", "read", [ids, ["name"]])}
    cod = await _referencias("prod", sorted({l["product_id"][0] for l in lineas_raw}), _prods)
    tags = await _referencias("cli", sorted({m["partner_id"][0] for m in moves if m.get("partner_id")}), _clis)
    tag_nombre = await _referencias("tag", sorted({t for v in tags.values() for t in v}), _tags)
    out = []
    anticipos = {c.strip().lower() for c in os.getenv("CODIGOS_ANTICIPO", "anticipo").split(",") if c.strip()}
    for l in lineas_raw:
        if cod.get(l["product_id"][0], "").strip().lower() in anticipos:
            continue  # producto [anticipo] Anticipo del bien o servicio: no es venta
        m = mv[l["move_id"][0]]
        pid, pnom = (m["partner_id"] or [0, ""])[0], (m["partner_id"] or [0, ""])[1]
        out.append({"vendedor": (m["invoice_user_id"] or [0, "SIN VENDEDOR"])[1], "equipo": (m.get("team_id") or [0, SIN_EQUIPO])[1] or SIN_EQUIPO, "cliente_id": pid, "cliente": pnom,
                    "fecha": m.get("invoice_date") or None, "codigo": cod.get(l["product_id"][0], ""), "cantidad": l["quantity"], "subtotal": l["price_subtotal"],
                    "nota_credito": m["move_type"] == "out_refund", "etiquetas": [tag_nombre[t] for t in tags.get(pid, []) if t in tag_nombre]})
    return out


async def clientes_historicos(vendedor: str) -> dict:
    """Clientes a los que `vendedor` ha facturado alguna vez (facturas publicadas) y su vendedor ACTUAL en Odoo (res.partner.user_id)."""
    dom = [["move_type", "=", "out_invoice"], ["state", "=", "posted"], ["invoice_user_id.name", "=", vendedor]]
    cia = os.getenv("ODOO_COMPANY_ID")
    if cia:
        dom.append(["company_id", "=", int(cia)])
    moves = await odoo.search_read("account.move", dom, ["partner_id"])
    ids = sorted({m["partner_id"][0] for m in moves if m.get("partner_id")})
    out = {}
    for i in range(0, len(ids), 400):
        for p in await odoo.rpc("res.partner", "read", [ids[i:i + 400], ["name", "user_id", "category_id"]], {"context": {"active_test": False}}):
            out[p["id"]] = {"cliente": p.get("name") or "", "actual": (p.get("user_id") or [0, ""])[1] or "SIN VENDEDOR",
                            "tags": p.get("category_id") or []}
    todos = sorted({t for v in out.values() for t in v["tags"]})
    nombres = {}
    for i in range(0, len(todos), 400):
        for t in await odoo.rpc("res.partner.category", "read", [todos[i:i + 400], ["name"]]):
            nombres[t["id"]] = t["name"]
    for v in out.values():
        v["etiquetas"] = [nombres[t] for t in v.pop("tags") if t in nombres]
    return out


def corte_anterior(corte):
    """Mismo dia y mes un anio antes (29-feb cae en 28-feb)."""
    import datetime as dt
    try:
        return corte.replace(year=corte.year - 1)
    except ValueError:
        return dt.date(corte.year - 1, 2, 28)


def hasta_corte(lineas: list, corte_iso: str) -> list:
    """Lineas con fecha de factura <= corte. Sin fecha (no deberia pasar) se cuentan, porque el mes se esta leyendo por fecha."""
    return [l for l in lineas if not l.get("fecha") or l["fecha"] <= corte_iso]


DIMENSIONES = ("mes", "codigo", "cliente", "tipo", "marca", "division", "grupo")
_SIN = {"tipo": "SIN TIPO", "marca": "SIN MARCA", "division": "SIN CATEGORIA", "grupo": "SIN GRUPO"}


def acumular_por(acum: dict, lineas: list, catalogo: dict, reglas: list, dim: str, mes: int, cubetas: tuple):
    """Suma monto y piezas por la dimension `dim` en las `cubetas` (indices 0..3) de acum[clave] = {'v': [4], 'u': [4]}.
    Mismas reglas que `calcular`: lo marcado 'todo' no entra; lo marcado 'piezas' suma monto pero no piezas."""
    for l in lineas:
        ef, _ = clasificar(l, catalogo, reglas)
        if ef == "todo":
            continue
        signo = -1 if l.get("nota_credito") else 1
        monto, pzs = signo * l["subtotal"], (0.0 if ef == "piezas" else signo * l["cantidad"])
        if dim == "mes":
            clave = f"{mes:02d}"
        elif dim == "codigo":
            clave = l["codigo"] or "SIN CODIGO"
        elif dim == "cliente":
            clave = l["cliente"] or "SIN CLIENTE"
        else:
            cat = {**(l.get("cat_origen") or {}), **{k: v for k, v in catalogo.get(_n(l["codigo"]), {}).items() if v}}
            clave = cat.get(dim) or _SIN[dim]
        a = acum.get(clave)
        if a is None:
            a = acum[clave] = {"v": [0.0] * 4, "u": [0.0] * 4}
        for i in cubetas:
            a["v"][i] += monto; a["u"][i] += pzs
