"""Consolidado de varios conteos (por ejemplo uno por nave) en un solo reporte. Solo lectura: no modifica los conteos originales."""
import io
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Font
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from routers.inventario import inv_user, exige_gestor
from routers.inventario_fin import calcular_final
from routers.inventario_xlsx import _hoja
from services import inv_resumen as RS
from services import inv_dictamen as DIC
from services.inv_core import txt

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
