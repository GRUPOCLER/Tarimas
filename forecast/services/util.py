"""Utilidades comunes: periodos AAAA-MM, fechas en hora de Mexico, lectura de Excel/CSV, numeros."""
import csv, io
from datetime import date, datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/Mexico_City")


def hoy() -> date:
    return datetime.now(TZ).date()


def periodo(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def sumar_meses(p: str, n: int) -> str:
    a, m = int(p[:4]), int(p[5:7])
    t = a * 12 + (m - 1) + n
    return f"{t // 12:04d}-{t % 12 + 1:02d}"


def rango_periodos(desde: str, hasta: str) -> list:
    out, p = [], desde
    while p <= hasta:
        out.append(p)
        p = sumar_meses(p, 1)
    return out


def ultimo_mes_cerrado() -> str:
    return sumar_meses(periodo(hoy()), -1)


def semana_iso(d: date) -> str:
    a, s, _ = d.isocalendar()
    return f"{a:04d}-W{s:02d}"


def norm(t) -> str:
    return " ".join(str(t or "").split()).upper()


def num(v):
    """Numero tolerante: '1,234.5', '$100', vacio -> None. Lanza ValueError si no es numero."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    t = str(v).strip().replace(",", "").replace("$", "")
    if t in ("", "-"):
        return None
    return float(t)


def fecha(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    t = str(v).strip()[:10]
    try:
        if "-" in t:
            return date.fromisoformat(t)
        d, m, a = t.split("/")
        return date(int(a), int(m), int(d))
    except Exception:
        return None


def leer_hojas(nombre: str, datos: bytes) -> dict:
    """Devuelve {NOMBRE_HOJA: [filas como dict con encabezados en MAYUSCULAS]}. Un CSV es una sola hoja 'CSV'."""
    if nombre.lower().endswith(".csv"):
        txt = datos.decode("utf-8-sig", errors="replace")
        return {"CSV": _a_dicts(list(csv.reader(io.StringIO(txt))))}
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(datos), read_only=True, data_only=True)
    return {norm(ws.title): _a_dicts([list(r) for r in ws.iter_rows(values_only=True)]) for ws in wb.worksheets}


def _a_dicts(filas: list) -> list:
    if not filas:
        return []
    enc = [norm(c).replace(" ", "_") for c in filas[0]]
    out = []
    for f in filas[1:]:
        if not any(x not in (None, "") for x in f):
            continue
        out.append({enc[i]: v for i, v in enumerate(f) if i < len(enc) and enc[i]})
    return out


def excel(hojas: dict) -> bytes:
    """hojas: {nombre: (encabezados, filas_ejemplo)} -> bytes de un .xlsx."""
    import openpyxl
    from openpyxl.styles import Font
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for nombre, (enc, filas) in hojas.items():
        ws = wb.create_sheet(nombre)
        ws.append(enc)
        for c in ws[1]:
            c.font = Font(bold=True)
        for f in filas:
            ws.append(f)
        for i, e in enumerate(enc, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = max(14, len(e) + 4)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
