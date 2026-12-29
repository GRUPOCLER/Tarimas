"""Catalogo de categorias por codigo de producto. Se carga desde Excel/CSV; rechaza codigos con categorias en conflicto."""
import csv, io
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import CatProducto, Usuario
from ventas.auth import jefe_o_admin, usuario_actual, bitacora
from ventas.services.contexto import invalidar

router = APIRouter()
REQ = ["CODIGO", "DESCRIPCION", "TIPO", "MARCA", "DIVISION", "GRUPO"]
SIN_MARCA = "Sin marca"


def norm_codigo(c) -> str:
    from parsers.sap_ov_refacciones import norm_codigo as _n   # la misma llave que usa Refacciones: un solo catalogo para los dos modulos
    return _n(str(c or ""))


def leer_tabla(nombre: str, datos: bytes) -> list:
    """Devuelve filas como dict con encabezados en MAYUSCULAS. Acepta .xlsx y .csv."""
    if nombre.lower().endswith(".csv"):
        txt = datos.decode("utf-8-sig", errors="replace")
        filas = list(csv.reader(io.StringIO(txt)))
    else:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(datos), read_only=True, data_only=True)
        filas = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    if not filas:
        return []
    enc = [str(c or "").strip().upper() for c in filas[0]]
    return [{enc[i]: ("" if v is None else str(v).strip()) for i, v in enumerate(f) if i < len(enc)} for f in filas[1:] if any(f)]


@router.post("/cargar")
async def cargar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    filas = leer_tabla(archivo.filename or "", await archivo.read())
    if not filas:
        raise HTTPException(400, "El archivo está vacío.")
    faltan = [c for c in REQ if c not in filas[0]]
    if faltan:
        raise HTTPException(400, "Faltan columnas: " + ", ".join(faltan))
    por_codigo, conflictos, sin_codigo = {}, [], 0
    for f in filas:
        k = norm_codigo(f["CODIGO"])
        if not k:
            sin_codigo += 1
            continue
        marca = f["MARCA"] if f["MARCA"] and "ning" not in f["MARCA"].lower() else SIN_MARCA
        reg = {"codigo_norm": k, "codigo": " ".join(f["CODIGO"].split())[:60], "descripcion": f["DESCRIPCION"][:300], "tipo": f["TIPO"][:40],
               "marca": marca[:60], "division": f["DIVISION"][:60], "grupo": f["GRUPO"][:80]}
        ant = por_codigo.get(k)
        if ant and any(ant[c] != reg[c] for c in ("tipo", "marca", "division", "grupo")):
            conflictos.append({"codigo": reg["codigo"], "a": [ant["tipo"], ant["marca"], ant["division"], ant["grupo"]],
                               "b": [reg["tipo"], reg["marca"], reg["division"], reg["grupo"]]})
        por_codigo[k] = reg
    if conflictos:
        raise HTTPException(400, {"mensaje": f"{len(conflictos)} código(s) vienen repetidos con categorías distintas. Corrígelos y vuelve a subir.",
                                  "conflictos": conflictos[:20]})
    regs = list(por_codigo.values())
    for i in range(0, len(regs), 2000):
        st = pg_insert(CatProducto).values(regs[i:i + 2000])
        await db.execute(st.on_conflict_do_update(index_elements=["codigo_norm"], set_={c: getattr(st.excluded, c) for c in
                         ("codigo", "descripcion", "tipo", "marca", "division", "grupo")}))
    await db.commit()
    invalidar()
    await bitacora(db, u.usuario, "CATALOGO_CARGA", f"{len(regs)} códigos; {len(filas) - len(regs) - sin_codigo} duplicados idénticos")
    return {"ok": True, "codigos": len(regs), "duplicados_identicos": len(filas) - len(regs) - sin_codigo, "sin_codigo": sin_codigo}


@router.get("/resumen")
async def resumen(db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    n = (await db.execute(select(func.count()).select_from(CatProducto))).scalar() or 0
    div = (await db.execute(select(CatProducto.division, func.count()).group_by(CatProducto.division).order_by(func.count().desc()))).all()
    return {"codigos": n, "divisiones": [{"division": d, "codigos": c} for d, c in div]}
