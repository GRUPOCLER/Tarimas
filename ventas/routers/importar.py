"""Importacion de ventas de otro ERP (Excel/CSV a nivel linea de factura) y tabla de equivalencias de vendedor.
Reglas: el archivo reemplaza lo ya cargado de la misma sociedad y mes (se puede resubir sin duplicar).
Las ventas intercompania se guardan marcadas y solo cuentan en los reportes si se pide (?interco=1)."""
import io
import json
from datetime import date
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import VentaExterna, LoteImportacion, EquivalenciaVendedor, AsignacionCliente, Usuario
from ventas.auth import jefe_o_admin, bitacora
from ventas.routers.catalogo import leer_tabla
from ventas.services.ventas import _n, norm_nombre
from ventas.services import odoo

router = APIRouter()
REQ = ["SOCIEDAD", "COD_FACT", "COD_CLIENTE", "NOMBRE DE CLIENTE", "FECHA DE FACTURA", "COD_ARTICULO", "CANTIDAD", "PRECIO TOTAL DE ARTICULO", "NOM_EMPLEADO"]


def _num(v):
    t = str(v or "").strip().replace(",", "").replace("$", "")
    if t in ("", "-"):
        return None
    return float(t)


def _fecha(v):
    t = str(v or "").strip()[:10]
    try:
        if "-" in t:
            return date.fromisoformat(t)
        d, m, a = t.split("/")
        return date(int(a), int(m), int(d))
    except Exception:
        return None


@router.post("/ventas")
async def cargar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    filas = leer_tabla(archivo.filename or "", await archivo.read())
    if not filas:
        raise HTTPException(400, "El archivo está vacío.")
    faltan = [c for c in REQ if c not in filas[0]]
    if faltan:
        raise HTTPException(400, "Faltan columnas: " + ", ".join(faltan))
    regs, errores = [], []
    for i, f in enumerate(filas, start=2):
        fe = _fecha(f["FECHA DE FACTURA"])
        try:
            total, cant = _num(f["PRECIO TOTAL DE ARTICULO"]), _num(f["CANTIDAD"])
            costo = _num(f.get("TOTAL COSTO"))
        except ValueError:
            total = cant = costo = None
        if fe is None or total is None or cant is None or not f["SOCIEDAD"]:
            errores.append(f"Fila {i}: fecha, sociedad, cantidad o total inválidos.")
            continue
        interco = "INTERCOMPA" in _n(f.get("TIPO CLIENTE")) or "INTERCOMPA" in _n(f["NOM_EMPLEADO"])
        regs.append({"sociedad": f["SOCIEDAD"].strip().lower()[:40], "periodo": fe.strftime("%Y-%m"), "fecha": fe, "factura": f["COD_FACT"][:40], "cliente_cod": f["COD_CLIENTE"][:40],
                     "cliente": f["NOMBRE DE CLIENTE"][:200], "codigo": f["COD_ARTICULO"][:80], "descripcion": f.get("DESCRIPCION", "")[:300], "cantidad": cant, "total": total, "costo": costo,
                     "vendedor_origen": f["NOM_EMPLEADO"][:150], "fabricante": f.get("FABRICANTE", "")[:80], "grupo": f.get("GRUPO", "")[:80], "tipo_cliente": f.get("TIPO CLIENTE", "")[:40],
                     "estado": f.get("ESTADO", "")[:20], "ciudad": f.get("CIUDAD", "")[:80], "interco": interco})
    if errores:
        raise HTTPException(400, {"mensaje": f"{len(errores)} fila(s) con datos inválidos. No se cargó nada.", "conflictos": errores[:20]})
    detalle, claves = {}, set()
    for r in regs:
        k = (r["sociedad"], r["periodo"]); claves.add(k)
        d = detalle.setdefault(f"{r['sociedad']} {r['periodo']}", {"lineas": 0, "monto": 0.0, "interco": 0.0})
        d["lineas"] += 1; d["monto"] += r["total"]
        if r["interco"]:
            d["interco"] += r["total"]
    reemplazadas = 0
    for soc, per in claves:
        res = await db.execute(delete(VentaExterna).where(VentaExterna.sociedad == soc, VentaExterna.periodo == per))
        reemplazadas += res.rowcount or 0
    lote = LoteImportacion(archivo=(archivo.filename or "")[:200], detalle=json.dumps(detalle), lineas=len(regs), monto=round(sum(r["total"] for r in regs), 2), usuario=u.usuario)
    db.add(lote); await db.flush()
    for i in range(0, len(regs), 1000):
        db.add_all([VentaExterna(**r, lote_id=lote.id) for r in regs[i:i + 1000]])
    await db.commit()
    await bitacora(db, u.usuario, "VENTAS_EXTERNAS_CARGA", f"{len(regs)} líneas; reemplazó {reemplazadas}")
    _limpiar_listas()
    return {"ok": True, "lineas": len(regs), "monto": lote.monto, "reemplazadas": reemplazadas,
            "detalle": [{"clave": k, **{a: round(b, 2) if isinstance(b, float) else b for a, b in v.items()}} for k, v in sorted(detalle.items())],
            "pendientes": await _pendientes(db)}


def _limpiar_listas():
    from ventas.routers import reportes
    reportes._FILTROS.clear()


async def _pendientes(db):
    eq = {e for (e,) in (await db.execute(select(EquivalenciaVendedor.origen_n))).all()}
    filas = (await db.execute(select(VentaExterna.vendedor_origen, func.count(), func.sum(VentaExterna.total)).group_by(VentaExterna.vendedor_origen))).all()
    p = [{"origen": o, "lineas": n, "monto": round(float(m or 0), 2)} for o, n, m in filas if _n(o) not in eq]
    return sorted(p, key=lambda x: -abs(x["monto"]))


@router.get("/resumen")
async def resumen(db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    cargas = (await db.execute(select(VentaExterna.sociedad, VentaExterna.periodo, func.count(), func.sum(VentaExterna.total),
                                      func.sum(func.coalesce(VentaExterna.total, 0)).filter(VentaExterna.interco.is_(True)), func.sum(VentaExterna.costo))
                               .group_by(VentaExterna.sociedad, VentaExterna.periodo).order_by(VentaExterna.periodo.desc(), VentaExterna.sociedad))).all()
    lotes = (await db.execute(select(LoteImportacion).order_by(LoteImportacion.id.desc()).limit(10))).scalars().all()
    return {"cargas": [{"sociedad": s, "periodo": p, "lineas": n, "monto": round(float(m or 0), 2), "interco": round(float(i or 0), 2), "costo": round(float(c or 0), 2)} for s, p, n, m, i, c in cargas],
            "lotes": [{"id": l.id, "archivo": l.archivo, "lineas": l.lineas, "monto": float(l.monto or 0), "usuario": l.usuario, "fecha": l.creado_en.isoformat() if l.creado_en else None} for l in lotes]}


@router.delete("/ventas")
async def borrar(sociedad: str, periodo: str, db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    r = await db.execute(delete(VentaExterna).where(VentaExterna.sociedad == sociedad.lower(), VentaExterna.periodo == periodo))
    await db.commit()
    await bitacora(db, u.usuario, "VENTAS_EXTERNAS_BORRAR", f"{sociedad} {periodo}: {r.rowcount}")
    _limpiar_listas()
    return {"ok": True, "borradas": r.rowcount}


@router.get("/vendedores")
async def vendedores(db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    eq = (await db.execute(select(EquivalenciaVendedor).order_by(EquivalenciaVendedor.origen))).scalars().all()
    return {"equivalencias": [{"origen": e.origen, "vendedor": e.vendedor, "equipo": e.equipo or ""} for e in eq], "pendientes": await _pendientes(db)}


class Equiv(BaseModel):
    origen: str
    vendedor: str = ""
    equipo: str = ""


@router.put("/vendedores")
async def guardar(b: Equiv, db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    k = _n(b.origen)
    if not k:
        raise HTTPException(400, "Falta el nombre de origen.")
    e = await db.get(EquivalenciaVendedor, k)
    if not b.vendedor.strip():
        if e:
            await db.delete(e)
    elif e:
        e.vendedor, e.equipo, e.actualizado_por = b.vendedor.strip()[:150], b.equipo.strip()[:120], u.usuario
    else:
        db.add(EquivalenciaVendedor(origen_n=k, origen=b.origen.strip()[:150], vendedor=b.vendedor.strip()[:150], equipo=b.equipo.strip()[:120], actualizado_por=u.usuario))
    await db.commit()
    await bitacora(db, u.usuario, "EQUIV_VENDEDOR", f"{b.origen} -> {b.vendedor} / {b.equipo}")
    _limpiar_listas()
    return {"ok": True}


# ---------- plantillas ----------
COLS_VENTAS = ["SOCIEDAD", "COD_FACT", "COD_CLIENTE", "NOMBRE DE CLIENTE", "FECHA DE FACTURA", "COD_ARTICULO", "DESCRIPCION", "CANTIDAD", "TOTAL COSTO",
               "PRECIO TOTAL DE ARTICULO", "NOM_EMPLEADO", "FABRICANTE", "GRUPO", "Tipo Cliente", "Estado", "Ciudad"]


def _xlsx(hojas: dict, anchos: dict = None):
    import openpyxl
    wb = openpyxl.Workbook(); wb.remove(wb.active)
    for nombre, filas in hojas.items():
        ws = wb.create_sheet(nombre)
        for f in filas:
            ws.append(f)
        for i, w in enumerate((anchos or {}).get(nombre, []), start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w
        ws.freeze_panes = "A2"
    b = io.BytesIO(); wb.save(b); b.seek(0)
    return b


def _descarga(b, nombre):
    return StreamingResponse(b, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f"attachment; filename={nombre}"})


@router.get("/ventas/plantilla")
async def plantilla_ventas(u: Usuario = Depends(jefe_o_admin)):
    ej = ["korei", "FAC-0001", "C-000123", "NOMBRE DEL CLIENTE SA DE CV", "2026-12-03", "CODIGO-ARTICULO", "Descripcion del articulo", 2, 800, 1500, "Nombre del vendedor", "MARCA", "GRUPO DE PRODUCTO", "CLIENTES NACIONALES", "JAL", "GUADALAJARA"]
    ins = [["Como llenar la plantilla de ventas"],
           ["1. Una fila por linea de factura. Las notas de credito van en negativo (cantidad y total)."],
           ["2. Obligatorias: SOCIEDAD, COD_FACT, COD_CLIENTE, NOMBRE DE CLIENTE, FECHA DE FACTURA, COD_ARTICULO, CANTIDAD, PRECIO TOTAL DE ARTICULO (sin IVA), NOM_EMPLEADO."],
           ["3. Opcionales: DESCRIPCION, TOTAL COSTO (sirve para margen), FABRICANTE, GRUPO, Tipo Cliente, Estado, Ciudad."],
           ["4. FECHA DE FACTURA como fecha de Excel o texto AAAA-MM-DD / DD/MM/AAAA."],
           ["5. Ventas intercompanias: Tipo Cliente = INTERCOMPANIAS (o vendedor 'Intercompanias'). Se guardan aparte."],
           ["6. Si subes otra vez el mismo mes de la misma sociedad, reemplaza lo anterior (no duplica)."],
           ["7. A quien se le reporta cada venta se define por cliente (hoja Clientes de la plantilla de clientes) y, si el cliente no esta asignado, por NOM_EMPLEADO."],
           ["Ejemplo de una fila (no la copies tal cual): " + " | ".join(str(x) for x in ej)]]
    return _descarga(_xlsx({"Ventas": [COLS_VENTAS], "Instrucciones": ins}, {"Ventas": [10, 12, 12, 34, 16, 18, 30, 10, 12, 16, 26, 14, 22, 22, 8, 16], "Instrucciones": [120]}), "plantilla_ventas_otro_erp.xlsx")


# ---------- cartera de clientes ----------
async def _clientes(db):
    filas = (await db.execute(select(VentaExterna.cliente, func.min(VentaExterna.cliente_cod), func.count(), func.sum(VentaExterna.total), func.bool_or(VentaExterna.interco))
                              .group_by(VentaExterna.cliente))).all()
    por_origen = {}
    for c, vo, m in (await db.execute(select(VentaExterna.cliente, VentaExterna.vendedor_origen, func.sum(VentaExterna.total)).group_by(VentaExterna.cliente, VentaExterna.vendedor_origen))).all():
        por_origen.setdefault(c, []).append((abs(float(m or 0)), vo))
    asig = {a.cliente_n: a for a in (await db.execute(select(AsignacionCliente))).scalars()}
    out = {}
    for c, cod, n, m, ic in filas:
        k = norm_nombre(c)
        d = out.setdefault(k, {"cliente": c, "cod": cod, "lineas": 0, "monto": 0.0, "interco": False, "origen": {}})
        d["lineas"] += n; d["monto"] += float(m or 0); d["interco"] = d["interco"] or bool(ic)
        for mm, vo in por_origen.get(c, []):
            d["origen"][vo] = d["origen"].get(vo, 0) + mm
    res = []
    for k, d in out.items():
        a = asig.get(k)
        orig = [v for v, _ in sorted(d["origen"].items(), key=lambda x: -x[1])]
        res.append({"cliente": d["cliente"], "cod": d["cod"], "lineas": d["lineas"], "monto": round(d["monto"], 2), "interco": d["interco"], "vendedor_archivo": orig[0] if orig else "",
                    "varios_vendedores": len(orig) > 1,
                    "asignado": {"vendedor": a.vendedor, "equipo": a.equipo or "", "origen": a.origen} if a else None})
    return sorted(res, key=lambda x: -abs(x["monto"]))


@router.get("/clientes")
async def clientes(db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    l = await _clientes(db)
    return {"clientes": l, "total": len(l), "sin_asignar": sum(1 for c in l if not c["asignado"]), "monto_sin_asignar": round(sum(c["monto"] for c in l if not c["asignado"]), 2)}


class AsigCliente(BaseModel):
    cliente: str
    vendedor: str = ""
    equipo: str = ""
    origen: str = "manual"


class Lote(BaseModel):
    items: list[AsigCliente]


async def _guardar_asig(db, items, usuario, origen=None):
    n = 0
    for b in items:
        k = norm_nombre(b.cliente)
        if not k:
            continue
        e = await db.get(AsignacionCliente, k)
        if not b.vendedor.strip():
            if e:
                await db.delete(e); n += 1
            continue
        o = origen or (b.origen if b.origen in ("manual", "odoo", "archivo") else "manual")
        if e:
            e.vendedor, e.equipo, e.origen, e.actualizado_por = b.vendedor.strip()[:150], b.equipo.strip()[:120], o, usuario
        else:
            db.add(AsignacionCliente(cliente_n=k, cliente=b.cliente.strip()[:200], vendedor=b.vendedor.strip()[:150], equipo=b.equipo.strip()[:120], origen=o, actualizado_por=usuario))
        n += 1
    await db.commit()
    _limpiar_listas()
    return n


@router.put("/clientes")
async def asignar_cliente(b: AsigCliente, db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    await _guardar_asig(db, [b], u.usuario)
    await bitacora(db, u.usuario, "ASIGNA_CLIENTE", f"{b.cliente} -> {b.vendedor}")
    return {"ok": True}


@router.put("/clientes/lote")
async def asignar_lote(b: Lote, db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    n = await _guardar_asig(db, b.items, u.usuario)
    await bitacora(db, u.usuario, "ASIGNA_CLIENTES_LOTE", f"{n} clientes")
    return {"ok": True, "guardados": n}


@router.post("/clientes/sugerir")
async def sugerir(umbral: float = 0.88, db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    """Busca cada cliente sin asignar entre los clientes de Odoo que tienen vendedor (res.partner.user_id). No guarda: devuelve coincidencias para revisar."""
    import asyncio, difflib
    if not odoo.configurado():
        raise HTTPException(400, "Odoo no está configurado: faltan " + ", ".join(odoo.faltantes()))
    pend = [c for c in await _clientes(db) if not c["asignado"]]
    if not pend:
        return {"sugerencias": [], "sin_coincidencia": 0}
    try:
        partners = await odoo.rpc("res.partner", "search_read", [[["user_id", "!=", False]]], {"fields": ["name", "user_id"], "context": {"active_test": False}})
    except Exception as e:
        raise HTTPException(502, f"No se pudo leer clientes de Odoo: {e}")
    idx = {}
    for p in partners:
        k = norm_nombre(p.get("name"))
        if k and p.get("user_id"):
            idx.setdefault(k, (p["name"], p["user_id"][1]))
    claves = list(idx)

    def buscar():
        out = []
        for c in pend:
            k = norm_nombre(c["cliente"])
            if k in idx:
                nombre, v = idx[k]; tipo, sim = "exacta", 1.0
            else:
                import re
                nums = lambda t: re.findall(r"\d+", t)
                m = [x for x in difflib.get_close_matches(k, claves, n=5, cutoff=umbral) if nums(x) == nums(k)]   # "CLIENTE 1" no es "CLIENTE 3"
                if not m:
                    out.append(None); continue
                nombre, v = idx[m[0]]; tipo, sim = "parecida", round(difflib.SequenceMatcher(None, k, m[0]).ratio(), 2)
            out.append({"cliente": c["cliente"], "monto": c["monto"], "vendedor_archivo": c["vendedor_archivo"], "cliente_odoo": nombre, "vendedor": v, "tipo": tipo, "similitud": sim})
        return out
    r = await asyncio.to_thread(buscar)
    sug = [x for x in r if x]
    return {"sugerencias": sorted(sug, key=lambda x: (x["tipo"] != "exacta", -abs(x["monto"]))), "sin_coincidencia": len(r) - len(sug), "partners_con_vendedor": len(idx)}


@router.get("/clientes/plantilla")
async def plantilla_clientes(db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    l = await _clientes(db)
    filas = [["CLIENTE", "VENDEDOR", "EQUIPO", "VENTA (informativo)", "VENDEDOR EN EL ARCHIVO (informativo)"]]
    for c in l:
        a = c["asignado"] or {}
        filas.append([c["cliente"], a.get("vendedor", ""), a.get("equipo", ""), c["monto"], c["vendedor_archivo"] + (" (y otros)" if c["varios_vendedores"] else "")])
    if len(filas) == 1:
        filas.append(["Nombre del cliente tal como viene en el otro ERP", "Vendedor con el que se reporta", "Equipo o canal", "", ""])
    ins = [["Como llenar la plantilla de clientes"], ["1. Escribe en VENDEDOR (y EQUIPO si quieres) a quien se le reportan las ventas de ese cliente."],
           ["2. Las filas con VENDEDOR vacio no cambian nada. Para quitar una asignacion hazlo desde la pantalla."],
           ["3. Las columnas informativas se ignoran al subir. Escribe el vendedor igual que en Odoo para que coincida con metas y usuarios."]]
    return _descarga(_xlsx({"Clientes": filas, "Instrucciones": ins}, {"Clientes": [44, 30, 22, 18, 36], "Instrucciones": [110]}), "plantilla_clientes_vendedor.xlsx")


@router.post("/clientes/cargar")
async def cargar_clientes(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    filas = leer_tabla(archivo.filename or "", await archivo.read())
    if not filas or not all(c in filas[0] for c in ("CLIENTE", "VENDEDOR")):
        raise HTTPException(400, "El archivo debe traer las columnas CLIENTE y VENDEDOR.")
    conocidos = {norm_nombre(c["cliente"]) for c in await _clientes(db)}
    items = [AsigCliente(cliente=f["CLIENTE"], vendedor=f["VENDEDOR"], equipo=f.get("EQUIPO", "")) for f in filas if f.get("CLIENTE") and f.get("VENDEDOR")]
    n = await _guardar_asig(db, items, u.usuario, origen="archivo")
    await bitacora(db, u.usuario, "CARTERA_CARGA", f"{n} clientes")
    return {"ok": True, "guardados": n, "no_estan_en_ventas": [i.cliente for i in items if norm_nombre(i.cliente) not in conocidos][:30]}
