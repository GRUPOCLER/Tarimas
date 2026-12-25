"""Inventario: reporte de resultados completo en Excel (equivalente ampliado del reporte de Apps Script). Solo lectura."""
import io
from fastapi import APIRouter, Depends
from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from routers.inventario import inv_user, exige_gestor, conteo_o_404, ubs_de, lineas_de, cat_otras_un, costos_mapa, progreso, ser_conteo, pausas_de
from routers.inventario_rec import rondas_de
from routers.inventario_desemp import desempeno_de
from routers.inventario_agr import virtual_fisico_de, ETQ_VAL
from routers.inventario_fin import api_final, calcular_final
from services import inv_resumen as RS
from services import inv_dictamen as DIC
from fastapi import HTTPException
from services import inv_analisis as A
from services.inv_core import EPS, es_otra_un, num, r1, r2, txt

router = APIRouter()
HEAD = PatternFill("solid", fgColor="1F3A5F")


def _hoja(wb, titulo, cols, filas, fmt=None):
    ws = wb.create_sheet(titulo[:31]); ws.append(cols)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF"); c.fill = HEAD; c.alignment = Alignment(wrap_text=True, vertical="center")
    for f in filas: ws.append(f)
    for i, c in enumerate(cols, 1):
        ancho = max([len(str(c))] + [len(str(f[i - 1])) for f in filas[:300] if i - 1 < len(f) and f[i - 1] is not None])
        ws.column_dimensions[get_column_letter(i)].width = min(max(10, ancho + 2), 48)
    ws.freeze_panes = "A2"
    if filas: ws.auto_filter.ref = ws.dimensions
    for col in (fmt or {}):
        for row in ws.iter_rows(min_row=2, min_col=col, max_col=col):
            row[0].number_format = fmt[col]
    return ws


@router.get("/conteos/{id_}/resultados.xlsx")
async def api_resultados_xlsx(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    c = await conteo_o_404(db, id_)
    ubs, lineas, cm, cat = await ubs_de(db, id_), await lineas_de(db, id_), await costos_mapa(db), await cat_otras_un(db)
    r = A.calcular_reporte(ubs, lineas, cm, cat); todas = r["_todas"]; s = r["resumen"]
    rondas = await rondas_de(db, id_); pausas = await pausas_de(db, id_)
    prog = ser_conteo(c, await progreso(db, id_))
    ubd = {txt(x.codigo): x for x in ubs}
    MON = '#,##0.00'
    wb = Workbook(); ws = wb.active; ws.title = "Resumen"
    ws.append(["Resultados de inventario", c.nombre or id_]); ws["A1"].font = Font(bold=True, size=14)
    filas = [("Conteo", id_), ("Alcance", txt(c.alcance)), ("Estatus", txt(c.estatus)), ("Modo", "A ciegas" if c.ciego else "Con existencias visibles"),
             ("Creado por", txt(c.creado_por)), ("Fecha", c.fecha.strftime("%Y-%m-%d %H:%M") if c.fecha else ""),
             ("Cerrado por", txt(c.cerrado_por)), ("Fecha cierre", c.fecha_cierre.strftime("%Y-%m-%d %H:%M") if c.fecha_cierre else ""), ("", ""),
             ("Ubicaciones del conteo", s["ubicaciones"]), ("Contadas", s["contadas"]), ("Pendientes", s["pendientes"]), ("En reconteo", s["en_reconteo"]),
             ("Avance %", s["avance_pct"]), ("Ubicaciones con diferencia", s["ubicaciones_con_diferencia"]), ("Exactitud por ubicacion %", s["exactitud_ubicacion_pct"]),
             ("Existencia en sistema (uds)", s["esperado_total"]), ("Contado (uds)", s["contado_total"]), ("Faltante (uds)", s["faltante_unidades"]),
             ("Sobrante (uds)", s["sobrante_unidades"]), ("Exactitud por pieza %", s["exactitud_pieza_pct"]), ("Lineas con diferencia", s["lineas_con_diferencia"]),
             ("Productos no esperados", s["productos_inesperados"]), ("Valor faltante", s["valor_faltante"] if s["con_costos"] else "sin costos"),
             ("Valor sobrante", s["valor_sobrante"] if s["con_costos"] else "sin costos"),
             ("Valor neto", r2(s["valor_sobrante"] - s["valor_faltante"]) if s["con_costos"] else "sin costos"),
             ("Reconteos (ubicaciones con mas de 1 ronda)", sum(1 for x in ubs if (x.ronda or 1) > 1)),
             ("Minutos en pausa", sum(p["minutos"] for p in pausas))]
    for k, v in filas: ws.append([k, v])
    ws.column_dimensions["A"].width = 44; ws.column_dimensions["B"].width = 34
    for row in ws.iter_rows(min_row=2, max_col=1):
        if row[0].value: row[0].font = Font(bold=True)

    clas = {x["producto"]: (x.get("division", ""), x.get("grupo", "")) for x in (r.get("inventario") or [])}
    cols = ["Ubicacion", "Bodega", "Zona", "Clave", "Descripcion", "Sistema", "Contado", "Diferencia", "% dif.", "Costo unit.", "Valor dif.", "No esperado", "Contado por", "Veces capturado", "Division", "Grupo"]
    fila = lambda d: [d["codigo"], d["bodega"], d["zona"], d["producto"], d["descripcion"], d["esperado"], d["contado"], d["diferencia"], d["pct"], d["costo"] or None, d["valor"],
                      "SI" if d["inesperado"] else "", d["contado_por"], d["veces"], *clas.get(d["producto"], ("", ""))]
    fm = {10: MON, 11: MON}
    _hoja(wb, "Diferencias", cols, [fila(d) for d in todas], fm)
    _hoja(wb, "Faltantes", cols, [fila(d) for d in sorted(todas, key=lambda d: d["valor"]) if d["diferencia"] < 0], fm)
    _hoja(wb, "Sobrantes", cols, [fila(d) for d in sorted(todas, key=lambda d: -d["valor"]) if d["diferencia"] > 0], fm)

    contadas = {k for k, x in ubd.items() if x.estado == "contada"}
    por_ub = {}
    for l in lineas:
        k = txt(l.codigo)
        if k not in contadas or l.contado is None or es_otra_un(bool(l.inesperado), l.origen, l.producto, cat): continue
        g = por_ub.setdefault(k, {"lin": 0, "dif": 0, "esp": 0.0, "con": 0.0, "abs": 0.0, "val": 0.0})
        e, co = num(l.esperado), num(l.contado); d = co - e
        g["lin"] += 1; g["esp"] += e; g["con"] += co; g["abs"] += abs(d); g["val"] += d * cm.get(txt(l.producto), 0)
        if abs(d) > EPS: g["dif"] += 1
    nron = {}
    for rr in rondas:
        if txt(rr.ronda).isdigit(): nron.setdefault(txt(rr.codigo), set()).add(txt(rr.ronda))
    filas = []
    for k in sorted(contadas):
        x = ubd[k]; g = por_ub.get(k, {"lin": 0, "dif": 0, "esp": 0, "con": 0, "abs": 0, "val": 0})
        filas.append([k, txt(x.bodega), txt(x.zona), txt(x.grupo), txt(x.asignado_a), txt(x.contada_por), x.fecha_conteo, x.ronda or 1, g["lin"], g["dif"], g["esp"], g["con"], g["abs"],
                      "CUADRA" if not g["dif"] else "CON DIFERENCIA", r2(g["val"]) if cm else None, txt(x.nota)])
    _hoja(wb, "Por ubicacion", ["Ubicacion", "Bodega", "Zona", "Grupo", "Asignada a", "Contada por", "Fecha conteo", "Ronda", "Lineas", "Lineas con dif.", "Sistema", "Contado",
                                "Unidades dif. (abs)", "Resultado", "Valor neto dif.", "Nota"], filas, {7: "yyyy-mm-dd hh:mm", 15: MON})
    _hoja(wb, "Por SKU", ["Clave", "Descripcion", "Ubicaciones", "Con diferencia", "Sistema", "Contado", "Diferencia", "Costo unit.", "Valor dif.", "Division", "Grupo"],
          [[v["producto"], v["descripcion"], v["ubicaciones"], v["con_diferencia"], v["esperado"], v["contado"], v["diferencia"], cm.get(v["producto"]) or None, r2(v["diferencia"] * cm.get(v["producto"], 0)), *clas.get(v["producto"], ("", ""))]
           for v in r["por_sku"]], {8: MON, 9: MON})
    _hoja(wb, "Top productos", ["Clave", "Descripcion", "Unidades dif. (abs)", "Neto", "Lineas"], [[t["producto"], t["descripcion"], t["abs"], t["neto"], t["lineas"]] for t in r["top_productos"]])
    for nom, k in (("Por bodega", "por_bodega"), ("Por zona", "por_zona")):
        _hoja(wb, nom, ["Nombre", "Contadas", "Con diferencia", "Exactitud %"], [[g["nombre"], g["contadas"], g["con_diferencia"], g["exactitud"]] for g in r[k]])
    _hoja(wb, "Por auditor", ["Auditor", "Asignadas", "Contadas", "Con diferencia"], [[a["usuario"], a["asignadas"], a["contadas"], a["con_diferencia"]] for a in r["por_asignado"]])
    _hoja(wb, "Productividad", ["Contada por", "Ubicaciones"], [[a["usuario"], a["ubicaciones"]] for a in r["por_contador"]])

    por_ron = {}
    for rr in rondas:
        por_ron.setdefault((txt(rr.codigo), txt(rr.producto)), []).append(rr)
    vig = {(txt(l.codigo), txt(l.producto)): l for l in lineas}
    filas = []
    for (cod, prod), rs in sorted(por_ron.items()):
        l = vig.get((cod, prod)); nums = sorted((x for x in rs if txt(x.ronda).isdigit()), key=lambda x: int(x.ronda))
        fin = [x for x in rs if txt(x.ronda) == "final"]
        fila_ = [cod, prod, txt(l.producto_desc) if l else "", num(l.esperado) if l else None]
        for i in range(3): fila_.append(num(nums[i].contado) if i < len(nums) and nums[i].contado is not None else None)
        fila_.append(num(l.contado) if l and l.contado is not None else None); fila_.append(num(fin[-1].contado) if fin and fin[-1].contado is not None else None)
        filas.append(fila_)
    _hoja(wb, "Reconteos", ["Ubicacion", "Clave", "Descripcion", "Sistema", "Ronda 1", "Ronda 2", "Ronda 3", "Conteo vigente", "Decision final"], filas)

    filas = [[k, txt(x.bodega), txt(x.zona), txt(x.grupo), txt(x.asignado_a), "En reconteo" if x.estado == "reconteo" else "Pendiente"] for k, x in sorted(ubd.items()) if x.estado != "contada"]
    try:
        fin = await calcular_final(db, c, False, False); cl = fin["clasificacion"]; pa = fin["por_acomodar"]
        _hoja(wb, "Por acomodar (Exis)", ["Producto", "Descripcion", "En Exis (Odoo)", "Sobrante fisico", "Por acomodar", "Sobrante real", "Costo", "Valor por acomodar"],
              [[x["producto"], x["descripcion"], x["exis"], x["sobrante_fisico"], x["por_acomodar"], x["sobrante_real"], x["costo"], x["valor"]] for x in pa["detalle"]], {7: MON, 8: MON})
        for nom, k, grupo in (("Por division", "por_division", False), ("Por grupo", "por_grupo", True)):
            _hoja(wb, nom, [nom[4:].capitalize(), "Division" if grupo else "", "Productos", "Con diferencia", "Valor sistema", "Valor contado", "Diferencia", "Faltante $", "Sobrante $",
                            "Compensado en la familia $", "Faltante neto $", "Sobrante neto $", "Faltante uds", "Sobrante uds"],
                  [[g["nombre"], g["division"], g["productos"], g["con_diferencia"], g["sistema"], g["contado"], g["diferencia"], g["faltante"], g["sobrante"], g["compensado"],
                    g["faltante_neto"], g["sobrante_neto"], g["faltante_u"], g["sobrante_u"]] for g in cl[k]], {c_: MON for c_ in range(5, 13)})
    except Exception:
        pass   # sin costos/Odoo el reporte sigue saliendo sin estas hojas
    _hoja(wb, "Sin contar", ["Ubicacion", "Bodega", "Zona", "Grupo", "Asignada a", "Estado"], filas)
    filas = [[txt(l.codigo), txt(l.producto), txt(l.producto_desc), num(l.contado), txt(l.contado_por), txt(l.origen)] for l in lineas
             if l.inesperado and l.contado is not None and txt(l.codigo) in contadas]
    _hoja(wb, "No esperados", ["Ubicacion", "Clave", "Descripcion", "Contado", "Contado por", "Origen"], filas)
    try:
        dz = await desempeno_de(db, id_)
        _hoja(wb, "Desempeno del equipo", ["Persona", "Ubicaciones", "Renglones", "Piezas", "Min. activos", "Sesiones", "Dias", "Ubic./hora", "Renglones/hora", "Capturas contrastadas", "Aciertos", "Errores",
                                           "Exactitud % (vs valor final)", "Sin contraste", "Recuentos hechos", "1a captura sin dif. vs sistema %", "Primera captura", "Ultima captura"],
              [[x["persona"], x["ubicaciones"], x["renglones"], x["piezas"], x["minutos_activos"], x["sesiones"], x["dias"], x["ubic_hora"], x["renglones_hora"], x["contrastadas"], x["aciertos"],
                x["errores"], x["exactitud_pct"], x["sin_contraste"], x["recuentos_hechos"], x["primera_sin_dif_pct"], x["primero"], x["ultimo"]] for x in dz["personas"]])
        _hoja(wb, "Errores por persona", ["Persona", "Ubicacion", "Producto", "Ronda", "Conto", "Valor final", "Origen del valor final"],
              [[x["persona"], e["ubicacion"], e["producto"], e["ronda"], e["contado"], e["final"], "decision del supervisor" if e["origen"] == "decision" else "ultimo reconteo"] for x in dz["personas"] for e in x["detalle_errores"]])
        _hoja(wb, "Avance por dia", ["Fecha", "Ubicaciones", "Contadores", "Renglones"], [[x["fecha"], x["ubicaciones"], x["contadores"], x["renglones"]] for x in dz["por_dia"]])
    except Exception:
        pass
    try:
        vf = await virtual_fisico_de(db, id_)
        if vf["filas"]:
            _hoja(wb, "Virtual en fisico", ["Almacen de Odoo (virtual)", "Ubicacion", "Producto", "Descripcion", "Piezas", "Costo unit.", "Valor", "Registro", "Reportado por", "Fecha", "Estado", "Validacion en Odoo", "Existencia en Odoo (almacen)", "Reservado en Odoo", "Validado el"],
                  [[x["almacen_virtual"], x["codigo"], x["producto"], x["descripcion"], x["cantidad"], x["costo"] or None, x["valor"], x["detalle"], x["reportado_por"], x["fecha"], x["estado"], ETQ_VAL.get(x["validacion_odoo"], "Sin validar"), x["odoo_cantidad"], x["odoo_reservado"], x["odoo_fecha"]] for x in vf["filas"]], {6: MON, 7: MON})
    except Exception:
        pass
    try:
        from routers.inventario_soc import sociedades_de, hojas_sociedades
        hojas_sociedades(wb, _hoja, await sociedades_de(db, id_))
    except Exception:
        pass
    _hoja(wb, "Pausas", ["Inicio", "Fin", "Minutos", "Motivo"], [[p.get("inicio"), p.get("fin"), p.get("minutos"), p.get("motivo")] for p in pausas])
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{id_}_resultados.xlsx"'})


async def _analisis(db, id_, u, mov):
    r = await api_final(id_, movimientos_=mov, ajustado=True, db=db, u=u)
    return r, RS.analizar(r)


@router.get("/conteos/{id_}/analisis")
async def api_analisis(id_: str, movimientos_: bool = True, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); r, a = await _analisis(db, id_, u, movimientos_)
    return {**a, "claude_disponible": RS.hay_llave()}


@router.post("/conteos/{id_}/analisis/claude")
async def api_analisis_claude(id_: str, body: dict = None, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    if not RS.hay_llave(): raise HTTPException(503, "Claude no esta configurado: falta la variable ANTHROPIC_API_KEY en el servidor")
    r, a = await _analisis(db, id_, u, bool((body or {}).get("movimientos", True)))
    real = r.get("real") or {}
    cifras = {"valor_sistema": real.get("valor_sistema", r["valor"]["valor_sistema"]), "valor_contado": real.get("valor_contado", r["valor"]["valor_contado"]),
              "diferencia_real": real.get("diferencia", r["valor"]["diferencia"]), "puente": real.get("puente"), "top": (real.get("top") or [])[:8],
              "causas": [{"causa": c["nombre"], "valor": c["valor"]} for c in ((r.get("movimientos") or {}).get("causas") or {}).get("categorias", [])]}
    try: texto, modelo = await RS.pulir_con_claude(r["conteo"]["nombre"], a, cifras)
    except Exception as e: raise HTTPException(502, f"No se pudo obtener el analisis de Claude: {str(e)[:120]}")
    return {"texto": texto, "modelo": modelo}


@router.get("/conteos/{id_}/dictamen.docx")
async def api_dictamen(id_: str, unidad: str = "", ubicacion: str = "", ciudad: str = "", auditado: str = "", movimientos_: bool = True, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Dictamen F-CLE-AUD-12 en Word, prellenado con las cifras del conteo. Solo lectura."""
    exige_gestor(u)
    r = await api_final(id_, movimientos_=movimientos_, ajustado=True, db=db, u=u)
    datos = {"unidad": unidad, "ubicacion": ubicacion, "ciudad": ciudad, "auditado": auditado}
    return Response(DIC.generar(r, datos), media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f'attachment; filename="{id_}_dictamen.docx"'})
