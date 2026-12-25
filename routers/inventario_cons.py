"""Consolidado de varios conteos (por ejemplo uno por nave) en un solo reporte. Solo lectura: no modifica los conteos originales."""
import io
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Font
from fastapi import File, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from routers.inventario import inv_user, exige_gestor
from routers.inventario_fin import calcular_final
from routers.inventario_xlsx import _hoja
from services import inv_resumen as RS
from services import inv_dictamen as DIC
from services.inv_core import ahora, txt

router = APIRouter()
MON = '#,##0.00'


def _ids(ids: str) -> list:
    out = []
    for x in (ids or "").split(","):
        x = x.strip()
        if x and x not in out: out.append(x)
    if len(out) < 2: raise HTTPException(422, "Elige al menos 2 conteos para consolidar")
    if len(out) > 12: raise HTTPException(422, "Maximo 12 conteos")
    return out


async def _final(db, ids):
    r = await calcular_final(db, None, False, False, ids=_ids(ids))
    r["ids"] = _ids(ids)
    return r


@router.get("/consolidado/final")
async def api_cons_final(ids: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await _final(db, ids)
    return {k: v for k, v in r.items() if not k.startswith("_")}


@router.get("/consolidado/analisis")
async def api_cons_analisis(ids: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await _final(db, ids)
    return {**RS.analizar(r), "claude_disponible": RS.hay_llave()}


@router.get("/consolidado/resultados.xlsx")
async def api_cons_xlsx(ids: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await _final(db, ids); v = r["valor"]; cn = r["compensados"]; pa = r["por_acomodar"]; cl = r.get("clasificacion") or {}
    wb = Workbook(); ws = wb.active; ws.title = "Resumen"
    ws.append(["Consolidado de inventario", r["conteo"]["nombre"]]); ws["A1"].font = Font(bold=True, size=14)
    for k, val in [("Conteos", ", ".join(r["ids"])), ("Ubicaciones", r["avance"]["ubicaciones"]), ("Contadas", r["avance"]["contadas"]), ("", ""),
                   ("Valor sistema", v["valor_sistema"]), ("Valor contado", v["valor_contado"]), ("Diferencia", v["diferencia"]), ("Faltante bruto (por ubicacion)", v["faltante"]),
                   ("Sobrante bruto (por ubicacion)", v["sobrante"]), ("Compensado entre ubicaciones y naves", cn["valor_compensado"]), ("Faltante neto", cn["faltante_neto_valor"]),
                   ("Sobrante neto", cn["sobrante_neto_valor"]), ("  de ese sobrante: por acomodar (esta en Exis en Odoo)", pa["valor"]), ("  de ese sobrante: sobrante real", pa["sobrante_real_valor"])]:
        ws.append([k, val])
    for a in r["avisos"]: ws.append(["Aviso", a])
    ws.column_dimensions["A"].width = 52; ws.column_dimensions["B"].width = 40
    _hoja(wb, "Por conteo", ["Conteo", "Nombre", "Estatus", "Valor sistema", "Valor contado", "Faltante", "Sobrante", "Lineas con dif."],
          [[x["id"], x["nombre"], x["estatus"], x["valor_sistema"], x["valor_contado"], x["faltante"], x["sobrante"], x["lineas_dif"]] for x in r["por_conteo"]], {4: MON, 5: MON, 6: MON, 7: MON})
    ids_ = r["ids"]
    filas = []
    for s in r["inventario"]:
        nv = s.get("naves") or {}
        filas.append([s["producto"], s["descripcion"], s["costo"], s["sistema"], s["contado"], s["diferencia"], s["falt"], s["sobr"], s["compensado"], s["falt_neto"], s["sobr_neto"],
                      s["exis"], s["por_acomodar"], s["sobr_real"], s["valor_dif"]] + sum([[nv.get(i, {}).get("sistema", 0), nv.get(i, {}).get("contado", 0)] for i in ids_], []))
    cols = ["Producto", "Descripcion", "Costo", "Sistema", "Contado", "Diferencia", "Faltante", "Sobrante", "Compensado", "Faltante neto", "Sobrante neto", "En Exis (Odoo)",
            "Por acomodar", "Sobrante real", "Valor dif."] + sum([[f"{i} sist.", f"{i} cont."] for i in ids_], [])
    _hoja(wb, "Por producto", cols, filas, {3: MON, 15: MON})
    _hoja(wb, "Diferencias", ["Conteo/ubicacion", "Bodega", "Zona", "Producto", "Descripcion", "Esperado", "Contado", "Diferencia", "Costo", "Valor", "Tipo", "No esperado"],
          [[d["codigo"], d["bodega"], d["zona"], d["producto"], d["descripcion"], d["esperado"], d["contado"], d["diferencia"], d["costo"], d["valor"], d["tipo"], "si" if d["inesperado"] else ""] for d in r["_dif"]], {9: MON, 10: MON})
    _hoja(wb, "Por acomodar (Exis)", ["Producto", "Descripcion", "En Exis (Odoo)", "Sobrante fisico", "Por acomodar", "Sobrante real", "Costo", "Valor por acomodar"],
          [[x["producto"], x["descripcion"], x["exis"], x["sobrante_fisico"], x["por_acomodar"], x["sobrante_real"], x["costo"], x["valor"]] for x in pa["detalle"]], {7: MON, 8: MON})
    _hoja(wb, "Exis sin cubrir", ["Producto", "Descripcion", "En Exis sin contraparte fisica", "Costo", "Valor"],
          [[x["producto"], x["descripcion"], x["exis"], x["costo"], x["valor"]] for x in pa["exis_sin_cubrir"]], {4: MON, 5: MON})
    for tit, key in (("Por division", "por_division"), ("Por grupo", "por_grupo")):
        _hoja(wb, tit, [tit.split()[1].capitalize(), "Productos", "Con diferencia", "Sistema", "Contado", "Diferencia", "Faltante", "Sobrante", "Compensado", "Faltante neto", "Sobrante neto"],
              [[x.get("nombre"), x.get("productos"), x.get("con_diferencia"), x.get("sistema"), x.get("contado"), x.get("diferencia"), x.get("faltante"), x.get("sobrante"), x.get("compensado"),
                x.get("faltante_neto"), x.get("sobrante_neto")] for x in (cl.get(key) or [])])
    try:
        from routers.inventario_soc import sociedades_de, hojas_sociedades, ids_de
        li = ids_de(ids); hojas_sociedades(wb, _hoja, await sociedades_de(db, li[0], li))
    except Exception:
        pass
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": 'attachment; filename="consolidado_inventario.xlsx"'})


@router.get("/consolidado/dictamen.docx")
async def api_cons_dictamen(ids: str, unidad: str = "", ubicacion: str = "", ciudad: str = "", auditado: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await _final(db, ids)
    return Response(DIC.generar(r, {"unidad": unidad, "ubicacion": ubicacion, "ciudad": ciudad, "auditado": auditado}),
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document", headers={"Content-Disposition": 'attachment; filename="consolidado_dictamen.docx"'})


@router.post("/consolidado/crear")
async def api_crear_consolidado(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Junta varios conteos en UN conteo consolidado real (copia de lo contado). En el se puede hacer todo lo de un conteo normal: revisar capturas, reconteos,
    comprometido, reconteo externo, movimientos de Odoo, reporte final, informes y sociedades. Los conteos originales no se tocan."""
    import uuid
    from sqlalchemy import select
    from models.models import InvConteo, InvConteoLinea, InvConteoRonda, InvConteoUbic, InvIncidencia
    from routers.inventario_fin import _union_conteos
    from routers.inventario import log, ser_conteo, progreso
    exige_gestor(u)
    ids = _ids(",".join(body.get("ids") or [])); aviso = []
    pseudo, cs, ubl, lins, incs = await _union_conteos(db, ids, aviso)
    if any(txt(c.origenes) for c in cs): raise HTTPException(422, "Un conteo consolidado no se puede volver a consolidar: elige los conteos originales")
    nuevo = "CON-" + uuid.uuid4().hex[:8].upper()
    nombre = txt(body.get("nombre"))[:120] or ("Consolidado " + " + ".join(txt(c.nombre) or c.id for c in cs))[:120]
    sb = [c.sync_base for c in cs if c.sync_base]
    db.add(InvConteo(id=nuevo, nombre=nombre, alcance=("Consolidado de " + ", ".join(c.id for c in cs))[:250], ciego=False, estatus="abierto", creado_por=u["email"], fecha=min((c.fecha for c in cs if c.fecha), default=ahora()),
                     tipo="ubicacion", sync_base=min(sb) if sb else None, origenes=",".join(c.id for c in cs)))
    dueno = {}
    for x in ubl:
        db.add(InvConteoUbic(id_conteo=nuevo, codigo=x.codigo, bodega=x.bodega, zona=x.zona, estado=x.estado, contada_por=x.contada_por, fecha_conteo=x.fecha_conteo, nota=x.nota, grupo=x.grupo,
                             asignado_a=None, ronda=x.ronda, modo_reco=x.modo_reco)); dueno[txt(x.codigo)] = txt(x.id_conteo)
    for l in lins:
        db.add(InvConteoLinea(id_conteo=nuevo, codigo=l.codigo, producto=l.producto, producto_desc=l.producto_desc, esperado=l.esperado, contado=l.contado, inesperado=l.inesperado, veces=l.veces,
                              contado_por=l.contado_por, fecha_conteo=l.fecha_conteo, origen=l.origen, id_origen=l.id_conteo))
    nr = 0
    for c in cs:   # las rondas de reconteo viajan con su ubicacion
        for r in (await db.execute(select(InvConteoRonda).where(InvConteoRonda.id_conteo == c.id))).scalars():
            if dueno.get(txt(r.codigo)) != c.id: continue
            db.add(InvConteoRonda(id_conteo=nuevo, ronda=r.ronda, codigo=r.codigo, producto=r.producto, contado=r.contado, contado_por=r.contado_por, fecha_conteo=r.fecha_conteo, nota=r.nota,
                                  anulada=r.anulada, anulada_por=r.anulada_por, fecha_anulacion=r.fecha_anulacion, motivo_anulacion=r.motivo_anulacion)); nr += 1
    ni = 0
    for r in incs:
        if not txt(r.id_conteo): continue
        db.add(InvIncidencia(id="INC-" + uuid.uuid4().hex[:8].upper(), id_conteo=nuevo, fecha=r.fecha, reportado_por=r.reportado_por, codigo=r.codigo, producto=r.producto, producto_desc=r.producto_desc, tipo=r.tipo,
                             cantidad=r.cantidad, detalle=r.detalle, evidencia=r.evidencia, estado=r.estado, resuelta_por=r.resuelta_por, fecha_resolucion=r.fecha_resolucion, nota_resolucion=r.nota_resolucion,
                             auditor=r.auditor, impacto=r.impacto, accion=r.accion, almacen_virtual=r.almacen_virtual, validacion_odoo=r.validacion_odoo, odoo_cantidad=r.odoo_cantidad,
                             odoo_reservado=r.odoo_reservado, odoo_fecha=r.odoo_fecha)); ni += 1
    await log(db, u["email"], "CONTEO_CONSOLIDADO", f"{nuevo} {nombre}: {', '.join(c.id for c in cs)} ({len(ubl)} ubicaciones, {len(lins)} renglones, {nr} rondas, {ni} incidencias)")
    await db.commit()
    c = await db.get(InvConteo, nuevo)
    return {**ser_conteo(c, await progreso(db, nuevo)), "avisos": aviso}


@router.get("/clasificacion")
async def clasificacion_estado(db: AsyncSession = Depends(get_db), user: dict = Depends(inv_user)):
    """Cuantos productos tiene el maestro de clasificacion y como se reparten por division."""
    from models.models import CatalogoRefacciones as C
    from routers.inventario_fin import clas_txt
    filas = (await db.execute(select(C.division, func.count()).group_by(C.division))).all()
    divs, sin = {}, 0
    for d, n in filas:
        v = clas_txt(d)
        if v: divs[v] = divs.get(v, 0) + n
        else: sin += n
    total = sum(divs.values()) + sin
    return {"productos": total, "sin_clasificar": sin,
            "divisiones": sorted(({"nombre": k, "productos": v} for k, v in divs.items()), key=lambda x: -x["productos"])}


@router.post("/clasificacion/importar")
async def clasificacion_importar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), user: dict = Depends(inv_user)):
    """Sube el maestro de clasificacion (DF CATEGORIAS: CODIGO, DESCRIPCION, TIPO, MARCA, DIVISION, GRUPO). Reemplaza solo las columnas que trae."""
    exige_gestor(user)
    from routers.ov import cargar_catalogo_xlsx
    try:
        r = await cargar_catalogo_xlsx(db, await archivo.read())
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "No pude leer el archivo. Sube el Excel (.xlsx) con las columnas CODIGO, DIVISION y GRUPO.")
    return {**r, **(await clasificacion_estado(db, user))}
