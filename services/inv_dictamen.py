"""Inventario: dictamen de revision de auditoria (formato F-CLE-AUD-12) en Word.
Llena con cifras del reporte final los apartados que dependen del conteo; lo demas queda para el auditor. Solo lectura."""
import io
from datetime import datetime

from services import inv_resumen as RS

RIESGOS = (("estratégico", "derivados de la toma de decisiones incorrectas"),
           ("operativo", "serie de errores humanos cometidos por el personal a cargo en la unidad de negocio que pueden provocar pérdidas financieras importantes para la empresa"),
           ("de control", "las entidades deben de establecer actividades de control que les permitan prevenir, detectar y corregir las desviaciones o vicios que se presentan en sus procedimientos y actividades cotidianas"))
LINEA = "_" * 70


def _m(x): return f"-${abs(x):,.2f}" if x < -0.004 else f"${abs(x):,.2f}"


def _fecha(f): return f.strftime("%d/%m/%Y %H:%M") + " horas." if f else "________"


def aplicado_por_traslados(mv):
    """Faltante y sobrante (valor) que quedan explicados por movimientos internos de traslado de stock."""
    f = s = 0.0
    for d in (mv or {}).get("diferencias", []):
        t, cs = d.get("traslado") or 0, d.get("costo") or 0
        if d["diferencia"] < 0: f += max(0.0, -t * cs)
        elif d["diferencia"] > 0: s += max(0.0, t * cs)
    return round(f, 2), round(s, 2)


def generar(r, datos):
    """r: respuesta de /final (ajustado y con movimientos, si se pudo). datos: unidad, ubicacion, ciudad, auditores, notas."""
    from docx import Document   # import diferido: si la libreria no esta instalada, el resto de la API sigue funcionando
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt
    a = RS.analizar(r); c = r["conteo"]; v = r["valor"]; cl = r.get("clasificacion") or {}
    doc = Document(); st = doc.styles["Normal"]; st.font.name = "Arial"; st.font.size = Pt(9.5)
    p = doc.add_paragraph(); p.alignment = WD_ALIGN_PARAGRAPH.CENTER; rr = p.add_run("GRUPO CLER"); rr.bold = True; rr.font.size = Pt(14)
    t = doc.add_table(rows=0, cols=2); t.style = "Table Grid"
    for k, val in (("Dictamen de Revisión de Auditoría", "Clave: F-CLE-AUD-12 · Versión 01"), ("Unidad de negocio:", datos.get("unidad") or "________"),
                   ("Fecha y hora de inicio de auditoría:", _fecha(datetime.fromisoformat(c["fecha"]) if c.get("fecha") else None)),
                   ("Fecha y hora de término de auditoría:", _fecha(datetime.fromisoformat(c["fecha_cierre"]) if c.get("fecha_cierre") else None)),
                   ("Tipo de revisión:", f"Inventario físico — {c.get('nombre') or c['id']} ({c.get('alcance') or 'sin alcance'})")):
        cel = t.add_row().cells; cel[0].text = k; cel[1].text = val
        for run in cel[0].paragraphs[0].runs: run.bold = True
    doc.add_paragraph()
    doc.add_paragraph("Auditor interno: Auditoría CLER").runs[0].bold = True
    doc.add_paragraph("Alcance: La evidencia documental revisada de la unidad de negocio es suficiente a la Alta Dirección, para la toma de decisiones con referencia a las NIA 210, 230, 315, 320, 330, 402, 500, 530, 580 aplicadas, "
                      "con la finalidad de identificar los riesgos propios de la operación diaria y a futuro.")
    doc.add_paragraph("Base de revisión: Inventario cargado en sistema, documentación soporte de entrada, salida y transitorios, e información general en diversos medios.")
    doc.add_paragraph("Ubicación: " + (datos.get("ubicacion") or LINEA))
    doc.add_paragraph("Personal auditado: " + (datos.get("auditado") or LINEA))

    def riesgos(marcar):
        for (nom, expl), m in zip(RIESGOS, marcar):
            doc.add_paragraph(f"{'☒' if m else '☐'} Se encontró riesgo {nom} ({expl}).")
        doc.add_paragraph("Admoniciones por reincidencias: " + (datos.get("reincidencias") or "N/A"))

    def apartado(titulo, notas, recs, marcar):
        h = doc.add_paragraph(); h.add_run(titulo).bold = True
        doc.add_paragraph("Notas de revisión: " + (notas or LINEA)); doc.add_paragraph("Recomendaciones de acuerdo a lo observado: " + (recs or LINEA)); riesgos(marcar)

    apartado("A. Revisión física general de la unidad de trabajo; barrido de los códigos en conjunto con el personal.", datos.get("notas_fisica"), None, (False, False, False))
    apartado("B. Corroboración y/o efugio de movimientos pendientes y/o tránsito con el personal y áreas que intervienen.",
             "; ".join(h["texto"] for h in a["hallazgos"] if h["titulo"] in ("De donde viene la diferencia", "Que tanto esta explicado")) or None,
             None, (False, any(h["nivel"] == "alto" for h in a["hallazgos"]), False))
    apartado("C. Revisión de manejo de recursos financieros y administrativos (fondo de caja, reposición de gastos).", "No aplica." if datos.get("sin_financiero", True) else None, None, (False, False, False))
    apartado("D. Observaciones en venta y atención al cliente / manejo de OS (órdenes de servicio de taller).", "No aplica." if datos.get("sin_ventas", True) else None, None, (False, False, False))

    # E. resultados del conteo (lo que sale del sistema)
    faltrasl, sobtrasl = aplicado_por_traslados(r.get("movimientos"))
    comp_div = sum(g["compensado"] for g in cl.get("por_division", [])); comp_grp = sum(g["compensado"] for g in cl.get("por_grupo", []))
    real = r.get("real") or {}
    h = doc.add_paragraph(); h.add_run("E. Anotaciones de resultados de conteo.").bold = True
    doc.add_paragraph(f"Inventario general: se efectúa conteo de {len(r['inventario'])} códigos con un importe de {_m(v['valor_contado'])} (a costo, antes de impuestos); valor en sistema {_m(v['valor_sistema'])}. "
                      f"{r['avance']['contadas']} de {r['avance']['ubicaciones']} ubicaciones contadas.")
    doc.add_paragraph(f"Diferencia neta: {_m(v['diferencia'])}" + (f" (diferencia real después de ajustes: {_m(real['diferencia'])})." if real else "."))
    doc.add_paragraph(f"Faltante F-AUD-010: {_m(v['faltante'])}, del cual se aplicó por movimientos internos de traslado de stock {_m(faltrasl)}.")
    doc.add_paragraph(f"Sobrante F-AUD-011: {_m(v['sobrante'])}, del cual se aplicó por movimientos internos de traslado de stock {_m(sobtrasl)}.")
    doc.add_paragraph(f"Efecto de compensación de productos por familia (F-CLE-AUD-09), a costo: por grupo {_m(comp_grp)}; por división {_m(comp_div)}.")
    if cl.get("por_grupo"):
        tb = doc.add_table(rows=1, cols=5); tb.style = "Table Grid"
        for i, x in enumerate(("Grupo", "Faltante", "Sobrante", "Compensado", "Diferencia")): tb.rows[0].cells[i].text = x
        for g in cl["por_grupo"][:25]:
            cel = tb.add_row().cells
            for i, x in enumerate((g["nombre"], _m(g["faltante"]), _m(g["sobrante"]), _m(g["compensado"]), _m(g["diferencia"]))): cel[i].text = x
    for txt in ("☐ Documentación firmada por el responsable auditado (conteo, sobrante, faltante, compensación).", "☐ Documentación de reconocimiento de diferencias (hoja para RRHH).", "☐ Dictamen firmado y reconocido."):
        doc.add_paragraph(txt)
    doc.add_paragraph("Notas de revisión: " + " ".join(h_["texto"] for h_ in a["hallazgos"][:4]))
    doc.add_paragraph("Recomendaciones de acuerdo a lo observado: " + " ".join(f"({i}) {x['accion']}." for i, x in enumerate(a["recomendaciones"][:6], 1)))
    riesgos((False, abs(real.get("diferencia", v["diferencia"])) > 0.005, bool(r["incidencias"]["abiertas"]) or bool(r["sin_costo"])))
    doc.add_paragraph("Los riesgos marcados en este apartado son una sugerencia del sistema a partir de las cifras; el auditor los confirma o corrige antes de firmar.").runs[0].italic = True

    doc.add_paragraph("Mediante la presente se deja constancia formal de que se llevó a cabo la validación de las existencias físicas contra los registros en sistema de los códigos relacionados en este documento, conforme a los procedimientos internos vigentes. "
                      "De igual forma, se informó de manera expresa, oportuna y suficiente al auditor, en calidad de testigo del proceso, sobre la existencia de movimientos en tránsito, mismos que fueron considerados para su análisis y cotejo correspondiente. "
                      "Derivado de dicha validación, las diferencias determinadas, ya sean a favor o en contra, se consideran identificadas y sustentadas respecto a su origen, siendo aplicadas en el sistema conforme a los controles establecidos.")
    doc.add_paragraph("Cualquier omisión, distorsión, retención de información, falta de comunicación o incumplimiento en la gestión del cotejo que afecte los resultados aquí consignados será responsabilidad del encargado de la unidad de trabajo auditada, "
                      "quedando sujeta a las acciones administrativas, correctivas o disciplinarias que determine la Dirección General, conforme a la normativa interna aplicable.")
    hoy = datetime.now()
    doc.add_paragraph(f"No habiendo otro asunto que tratar, se da por finalizada la revisión, firmando al calce las personas que intervinieron, en {datos.get('ciudad') or '____________'}, el {hoy.strftime('%d/%m/%Y')}.")
    tf = doc.add_table(rows=1, cols=3); tf.style = "Table Grid"
    for i, x in enumerate(("Nombre", "Cargo", "Firma")): tf.rows[0].cells[i].text = x
    firmas = r.get("firmas") or []
    filas = [(f["nombre"], f.get("cargo") or "") for f in firmas] or [("", "Responsable de Unidad de Negocio"), ("", "Auxiliar y/o vendedor testigo"), ("", "Auditor Grupo CLER"), ("", "Auditor interno")]
    for n, cg in filas:
        cel = tf.add_row().cells; cel[0].text, cel[1].text = n, cg
    buf = io.BytesIO(); doc.save(buf)
    return buf.getvalue()
