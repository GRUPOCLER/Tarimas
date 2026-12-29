import io, re
from decimal import Decimal, InvalidOperation
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import Meta, Usuario
from ventas.auth import jefe_o_admin, usuario_actual, bitacora
from ventas.routers.catalogo import leer_tabla
from ventas.services.contexto import RE_PER

router = APIRouter()


@router.get("/plantilla")
async def plantilla(u: Usuario = Depends(jefe_o_admin)):
    import openpyxl
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Metas"
    ws.append(["VENDEDOR", "PERIODO", "META"])
    ws.append(["Nombre tal como aparece en Odoo", "2026-12", 1200000])
    ws.append(["Otro vendedor", "2026-12", 900000])
    for c, w in zip("ABC", (38, 12, 16)):
        ws.column_dimensions[c].width = w
    b = io.BytesIO(); wb.save(b); b.seek(0)
    return StreamingResponse(b, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": "attachment; filename=plantilla_metas.xlsx"})


@router.post("/cargar")
async def cargar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    filas = leer_tabla(archivo.filename or "", await archivo.read())
    if not filas or not all(c in filas[0] for c in ("VENDEDOR", "PERIODO", "META")):
        raise HTTPException(400, "El archivo debe traer las columnas VENDEDOR, PERIODO (AAAA-MM) y META.")
    buenas, errores = {}, []
    for i, f in enumerate(filas, start=2):
        v, p = f["VENDEDOR"].strip(), f["PERIODO"].strip()[:7]
        try:
            m = Decimal(f["META"].replace("$", "").replace(",", "")); assert m >= 0
        except (InvalidOperation, AssertionError):
            errores.append(f"Fila {i}: la meta no es un número válido"); continue
        if not v or not RE_PER.match(p):
            errores.append(f"Fila {i}: falta vendedor o el periodo no es AAAA-MM"); continue
        buenas[(v, p)] = m
    if errores:
        raise HTTPException(400, {"mensaje": f"{len(errores)} fila(s) con errores; no se cargó nada.", "errores": errores[:30]})
    for (v, p), m in buenas.items():
        st = pg_insert(Meta).values(vendedor=v, periodo=p, monto=m, actualizado_por=u.usuario)
        await db.execute(st.on_conflict_do_update(constraint="uq_vt_meta_vendedor_periodo", set_={"monto": m, "actualizado_por": u.usuario}))
    await db.commit()
    await bitacora(db, u.usuario, "METAS_CARGA", f"{len(buenas)} metas")
    return {"ok": True, "metas": len(buenas)}


@router.get("")
async def listar(periodo: str = None, db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    q = select(Meta).order_by(Meta.periodo.desc(), Meta.vendedor)
    if periodo:
        q = q.where(Meta.periodo == periodo)
    if u.rol == "vendedor":
        q = q.where(Meta.vendedor == (u.vendedor_odoo or "\0"))
    return [{"vendedor": m.vendedor, "periodo": m.periodo, "meta": float(m.monto)} for m in (await db.execute(q)).scalars()]
