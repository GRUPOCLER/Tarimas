"""Plataforma de gastos: logica de clasificacion, impuestos y lectura de Odoo (solo lectura: search_read, read, fields_get).
Todo viene de Odoo; aqui no se capturan ni se reclasifican gastos."""
import json, re
from collections import defaultdict
from datetime import date, datetime

TIPOS_GASTO = ("expense", "expense_depreciation", "asset_fixed")
BLOQUES = ("recurrente", "extraordinario", "capex", "depreciacion")
NOMBRE_BLOQUE = {"recurrente": "Gasto recurrente", "extraordinario": "Gasto extraordinario", "capex": "CAPEX", "depreciacion": "Depreciación"}
ENFOQUES = {"flujo": ("recurrente", "extraordinario", "capex"), "resultado": ("recurrente", "extraordinario", "depreciacion"),
            "todo": BLOQUES}
MONTOS = ("sin_iva", "desglosar", "fiscal")

CONFIG_BASE = {
    "excluir_codigos": ["899", "501"],            # Taxable Cash Flow Tax Basis y costo de ventas
    "no_deducibles": ["602.83", "603.81"],        # cuentas no deducibles: su IVA es no acreditable (art. 5 fr. I LIVA)
    "recurrente_min_meses": 3,
    "recurrente_ventana_meses": 6,
    "plan_lugar": "Lugar",
    "plan_departamento": "Departamento",
}


def mes_de(d: date) -> int:
    return d.year * 12 + d.month - 1


def clasificar(movs: list, cfg: dict) -> dict:
    """{id: (bloque, motivo)}. Recurrente = mismo proveedor en la misma cuenta con movimientos en >= N meses distintos
    dentro de +-V meses del movimiento (usa todo el historial sincronizado). El resto del gasto de operacion es extraordinario."""
    minm, vent = int(cfg.get("recurrente_min_meses", 3)), int(cfg.get("recurrente_ventana_meses", 6))
    meses = defaultdict(set)
    for m in movs:
        if m["tipo_cuenta"] == "expense" and m.get("proveedor"):
            meses[(m["proveedor"], m["cuenta_codigo"])].add(mes_de(m["fecha"]))
    out = {}
    for m in movs:
        t = m["tipo_cuenta"]
        if t == "asset_fixed":
            out[m["id"]] = ("capex", "Cuenta de activo fijo")
        elif t == "expense_depreciation":
            out[m["id"]] = ("depreciacion", "Cuenta de depreciación")
        else:
            k = (m.get("proveedor"), m["cuenta_codigo"])
            if m.get("proveedor"):
                cerca = {x for x in meses[k] if abs(x - mes_de(m["fecha"])) <= vent}
                if len(cerca) >= minm:
                    out[m["id"]] = ("recurrente", f"{m['proveedor']} tiene movimientos en {len(cerca)} meses distintos en esta cuenta")
                    continue
                out[m["id"]] = ("extraordinario", f"{m['proveedor']} solo aparece en {len(cerca)} mes(es) de esta cuenta (se pide {minm})")
            else:
                out[m["id"]] = ("extraordinario", "Sin proveedor: no se puede medir recurrencia")
    return out


def clase_impuesto(nombre: str, pct: float) -> str:
    n = (nombre or "").upper()
    if "ISR" in n:
        return "isr_retenido"
    if "IEPS" in n:
        return "ieps"
    if "IVA" in n:
        return "iva" if pct > 0 else "iva_retenido"
    return "otros_imp"


def impuestos_de_linea(ml: dict, impuestos: dict, monto_analitico: float) -> dict:
    """Impuestos reales de la linea contable (tax_ids), prorrateados a la parte que cae en la analitica."""
    base = abs(ml.get("price_subtotal") or ml.get("balance") or 0)
    total = abs(ml.get("balance") or 0)
    prorrata = min(1.0, abs(monto_analitico) / total) if total else 1.0
    res = defaultdict(float)
    for tid in ml.get("tax_ids") or []:
        t = impuestos.get(tid)
        if not t or t.get("amount_type") not in (None, "percent"):
            continue
        pct = float(t.get("amount") or 0)
        res[clase_impuesto(t.get("name"), pct)] += abs(base * pct / 100.0 * prorrata)
    return dict(res)


def es_no_deducible(codigo: str, cfg: dict) -> bool:
    return any((codigo or "").startswith(p) for p in cfg.get("no_deducibles", []))


def valor(m, montos: str) -> float:
    """Monto que se muestra: sin IVA, o costo fiscal (sin IVA + IVA no acreditable). 'desglosar' usa el monto sin IVA y muestra el IVA aparte."""
    return (m.monto or 0) + ((m.iva_no_acreditable or 0) if montos == "fiscal" else 0)


# ---------------- lectura de Odoo ----------------
def _nombre(v):
    return v[1] if isinstance(v, (list, tuple)) and len(v) > 1 else (v or "")


async def _paginado(rpc, modelo, dominio, campos, lote=2000):
    out, off = [], 0
    while True:
        pag = await rpc(modelo, "search_read", [dominio], {"fields": campos, "limit": lote, "offset": off, "order": "id"})
        out += pag
        off += lote
        if len(pag) < lote:
            return out


async def leer_odoo(rpc, desde: date, hasta: date, cfg: dict) -> list:
    """Movimientos de gasto de la contabilidad analitica entre dos fechas, ya normalizados. rpc(modelo, metodo, args, kwargs)."""
    campos_l = await rpc("account.analytic.line", "fields_get", [], {"attributes": ["type", "string", "relation"]})
    planes = {k: v.get("string") or k for k, v in (campos_l or {}).items()
              if v.get("type") == "many2one" and v.get("relation") == "account.analytic.account"}
    if "account_id" not in planes:
        planes["account_id"] = "Projects"
    base = ["date", "name", "ref", "amount", "company_id", "partner_id", "general_account_id", "move_line_id"]
    lineas = await _paginado(rpc, "account.analytic.line",
                             [["date", ">=", desde.isoformat()], ["date", "<=", hasta.isoformat()],
                              ["general_account_id.account_type", "in", list(TIPOS_GASTO)]], base + list(planes))
    cuentas_ids = sorted({l["general_account_id"][0] for l in lineas if l.get("general_account_id")})
    cuentas = {}
    for i in range(0, len(cuentas_ids), 500):
        for c in await rpc("account.account", "read", [cuentas_ids[i:i + 500]], {"fields": ["code", "name", "account_type", "group_id"]}):
            cuentas[c["id"]] = c
    ml_ids = sorted({l["move_line_id"][0] for l in lineas if l.get("move_line_id")})
    mls = {}
    for i in range(0, len(ml_ids), 500):
        for r in await rpc("account.move.line", "read", [ml_ids[i:i + 500]], {"fields": ["tax_ids", "price_subtotal", "balance", "move_id", "partner_id"]}):
            mls[r["id"]] = r
    tax_ids = sorted({t for r in mls.values() for t in (r.get("tax_ids") or [])})
    impuestos = {}
    for i in range(0, len(tax_ids), 500):
        for t in await rpc("account.tax", "read", [tax_ids[i:i + 500]], {"fields": ["name", "amount", "amount_type"]}):
            impuestos[t["id"]] = t
    plan_lugar = (cfg.get("plan_lugar") or "Lugar").lower()
    plan_dep = (cfg.get("plan_departamento") or "Departamento").lower()
    excl = tuple(cfg.get("excluir_codigos", []))
    out = []
    for l in lineas:
        cta = cuentas.get((l.get("general_account_id") or [None])[0]) or {}
        codigo = str(cta.get("code") or "")
        if excl and codigo.startswith(excl):
            continue
        ml = mls.get((l.get("move_line_id") or [None])[0]) or {}
        imp = impuestos_de_linea(ml, impuestos, l.get("amount") or 0) if ml else {}
        pl = {planes[k]: _nombre(l.get(k)) for k in planes if l.get(k)}
        grupo = _nombre(cta.get("group_id"))
        no_ded = es_no_deducible(codigo, cfg)
        out.append({
            "id": l["id"], "fecha": datetime.strptime(l["date"][:10], "%Y-%m-%d").date(),
            "sociedad": _nombre(l.get("company_id")), "cuenta_codigo": codigo, "cuenta_nombre": cta.get("name") or "",
            "grupo_cuenta": grupo, "tipo_cuenta": cta.get("account_type") or "expense",
            "proveedor": _nombre(l.get("partner_id")) or _nombre(ml.get("partner_id")) or "",
            "descripcion": (l.get("name") or "")[:400], "ref": (l.get("ref") or "")[:200], "poliza": _nombre(ml.get("move_id")),
            "monto": -(l.get("amount") or 0), "iva": imp.get("iva", 0.0), "iva_retenido": imp.get("iva_retenido", 0.0),
            "isr_retenido": imp.get("isr_retenido", 0.0), "ieps": imp.get("ieps", 0.0), "otros_imp": imp.get("otros_imp", 0.0),
            "iva_no_acreditable": imp.get("iva", 0.0) if no_ded else 0.0, "deducible": not no_ded,
            "lugar": next((v for k, v in pl.items() if k.lower() == plan_lugar), ""),
            "departamento": next((v for k, v in pl.items() if k.lower() == plan_dep), ""),
            "planes": json.dumps(pl, ensure_ascii=False),
        })
    return out
