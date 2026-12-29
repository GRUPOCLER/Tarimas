"""Conector por archivo para SAP y Retail ONE (R1): un Excel semanal con hasta 4 hojas.
Cada hoja es opcional; la que venga reemplaza lo anterior de ese ERP (ventas: solo las fechas que trae el archivo)."""
from forecast.conectores.base import ERPS_ARCHIVO
from forecast.services.util import leer_hojas, num, fecha, norm

HOJAS = {
    "VENTAS": ["FECHA", "SKU", "CANAL", "ALMACEN", "CLIENTE", "DOCUMENTO", "CANTIDAD", "MONTO", "VENDEDOR"],
    "STOCK": ["SKU", "ALMACEN", "CANTIDAD"],
    "OC": ["REFERENCIA", "SKU", "ALMACEN", "CANTIDAD_PENDIENTE", "FECHA_ESPERADA", "PROVEEDOR"],
    "SEGURIDAD": ["SKU", "ALMACEN", "MINIMO", "MAXIMO"],
}
OBLIGATORIAS = {"VENTAS": ["FECHA", "SKU", "CANTIDAD"], "STOCK": ["SKU", "CANTIDAD"],
                "OC": ["SKU", "CANTIDAD_PENDIENTE"], "SEGURIDAD": ["SKU", "MINIMO"]}
MAX_ERRORES = 50


def ejemplo() -> dict:
    return {
        "VENTAS": (HOJAS["VENTAS"], [["2026-12-01", "ABC-123", "Raiker tiendas", "TIENDA 01", "Publico en general", "FAC-1001", 2, 3500, "Juan Perez"]]),
        "STOCK": (HOJAS["STOCK"], [["ABC-123", "TIENDA 01", 15]]),
        "OC": (HOJAS["OC"], [["OC-5531", "ABC-123", "TIENDA 01", 40, "2027-03-15", "Proveedor SA"]]),
        "SEGURIDAD": (HOJAS["SEGURIDAD"], [["ABC-123", "TIENDA 01", 10, 30]]),
    }


def leer(erp: str, nombre: str, datos: bytes, canal_defecto: str = "") -> dict:
    """Devuelve {'ventas': [...], 'stock': [...], 'oc': [...], 'seguridad': [...], 'errores': [...], 'hojas': [...]}.
    Si hay errores, no se debe guardar nada (la carga se rechaza completa)."""
    if erp not in ERPS_ARCHIVO:
        raise ValueError(f"Origen no valido: {erp}. Usa SAP o R1.")
    hojas = leer_hojas(nombre, datos)
    if "CSV" in hojas:
        raise ValueError("Usa la plantilla de Excel (.xlsx) con las hojas VENTAS, STOCK, OC y SEGURIDAD.")
    out = {"ventas": [], "stock": [], "oc": [], "seguridad": [], "errores": [], "hojas": []}
    err = out["errores"]

    def e(hoja, fila, msg):
        if len(err) < MAX_ERRORES:
            err.append(f"{hoja} fila {fila}: {msg}")

    for hoja, filas in hojas.items():
        if hoja not in HOJAS:
            continue
        if not filas:
            continue
        faltan = [c for c in OBLIGATORIAS[hoja] if c not in filas[0]]
        if faltan:
            err.append(f"{hoja}: faltan columnas {', '.join(faltan)}.")
            continue
        out["hojas"].append(hoja)
        for i, f in enumerate(filas, start=2):
            sku = norm(f.get("SKU"))
            if not sku:
                e(hoja, i, "SKU vacío.")
                continue
            try:
                if hoja == "VENTAS":
                    fe, cant, monto = fecha(f.get("FECHA")), num(f.get("CANTIDAD")), num(f.get("MONTO")) or 0.0
                    canal = str(f.get("CANAL") or "").strip() or canal_defecto
                    if fe is None or cant is None:
                        e(hoja, i, "fecha o cantidad inválida.")
                        continue
                    if not canal:
                        e(hoja, i, "sin canal (llena CANAL o elige un canal por defecto).")
                        continue
                    doc = str(f.get("DOCUMENTO") or "").strip()
                    out["ventas"].append({"ref": f"{doc or 'SIN-DOC'}-{i}-{fe.isoformat()}-{sku}", "fecha": fe, "sku_origen": sku, "canal": canal,
                                          "equipo": "", "etiquetas": [], "almacen": str(f.get("ALMACEN") or "").strip(),
                                          "cliente": str(f.get("CLIENTE") or "").strip(), "documento": doc, "cantidad": cant, "monto": monto,
                                          "vendedor": str(f.get("VENDEDOR") or "").strip()})
                elif hoja == "STOCK":
                    c = num(f.get("CANTIDAD"))
                    if c is None:
                        e(hoja, i, "cantidad inválida.")
                        continue
                    out["stock"].append({"sku_origen": sku, "almacen": str(f.get("ALMACEN") or "").strip(), "cantidad": c, "reservado": 0.0})
                elif hoja == "OC":
                    c = num(f.get("CANTIDAD_PENDIENTE"))
                    if c is None or c < 0:
                        e(hoja, i, "cantidad pendiente inválida.")
                        continue
                    fe = fecha(f.get("FECHA_ESPERADA"))
                    if f.get("FECHA_ESPERADA") not in (None, "") and fe is None:
                        e(hoja, i, "fecha esperada inválida (usa AAAA-MM-DD o DD/MM/AAAA).")
                        continue
                    out["oc"].append({"referencia": str(f.get("REFERENCIA") or "").strip(), "sku_origen": sku, "almacen": str(f.get("ALMACEN") or "").strip(),
                                      "cantidad_pendiente": c, "fecha_esperada": fe, "proveedor": str(f.get("PROVEEDOR") or "").strip()})
                elif hoja == "SEGURIDAD":
                    mi, ma = num(f.get("MINIMO")), num(f.get("MAXIMO"))
                    if mi is None or mi < 0:
                        e(hoja, i, "mínimo inválido.")
                        continue
                    out["seguridad"].append({"sku_origen": sku, "almacen": str(f.get("ALMACEN") or "").strip(), "minimo": mi, "maximo": ma or 0.0, "disparador": "archivo"})
            except ValueError:
                e(hoja, i, "hay un número con formato inválido.")
    if not out["hojas"] and not err:
        err.append("El archivo no trae ninguna de las hojas VENTAS, STOCK, OC o SEGURIDAD.")
    return out
