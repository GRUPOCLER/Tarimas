"""Servicio y Garantia para Compras (modulo de pruebas): sube la base de ORs en Excel y reporta incidencias por producto, refacciones usadas,
80/20 y errores de captura contra los catalogos del sistema. Solo lee lo cargado; no escribe en Odoo ni SAP."""
import csv, io, json
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Response
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import SygCarga, SygOR, SygLinea, SygTicket, SygTicketCarga, CatalogoItem, CatalogoRefacciones
from services import syg_compras as S, syg_tickets as T
from services.permisos import acceso_modulo

router = APIRouter()
get_user = acceso_modulo("compras_syg")
MAX_BYTES = 25 * 1024 * 1024
_mem = {"id": None, "ors": {}, "ln": []}


async def _cargar_mem(db):
    c = (await db.execute(select(SygCarga).order_by(SygCarga.id.desc()).limit(1))).scalar_one_or_none()
    if not c:
        return None, {}, []
    if _mem["id"] != c.id:
        ors = {o.id: {"id": o.id, "equipo": o.equipo, "equipo_nombre": o.equipo_nombre or "", "estatus": o.estatus, "grupo": o.grupo, "creada": o.creada, "cierre": o.cierre,
                      "dias_cierre": o.dias_cierre, "problema": o.problema, "area": o.area, "cliente_tipo": o.cliente_tipo or "",
                      "cliente": o.cliente or "", "estado_origen": o.estado_origen or "", "resolucion": o.resolucion or "", "ticket": o.ticket or "", "origen": o.origen or ""}
               for o in (await db.execute(select(SygOR))).scalars()}
        ln = [{"or_id": l.or_id, "tipo": l.tipo, "item": l.item, "descripcion": l.descripcion or "", "cantidad": l.cantidad or 0, "importe": l.importe or 0, "alerta": [a for a in (l.alerta or "").split(",") if a]}
              for l in (await db.execute(select(SygLinea))).scalars()]
        _mem.update(id=c.id, ors=ors, ln=ln)
    return c, _mem["ors"], _mem["ln"]


async def _catalogos(db):
    """Catalogos precargados: (equipos, refacciones) por codigo normalizado."""
    equipos, refs = {}, {}
    for it in (await db.execute(select(CatalogoItem))).scalars():
        (refs if it.linea == "refaccion" else equipos)[S.norm(it.sku)] = it.descripcion or ""
    for r in (await db.execute(select(CatalogoRefacciones))).scalars():
        refs.setdefault(r.codigo_norm or S.norm(r.codigo), r.descripcion or "")
    return equipos, refs


async def _refs_cat(db):
    """Catalogo de refacciones para marcar alertas; si esta casi vacio no se usa (marcaria todo como fuera de catalogo)."""
    refs = (await _catalogos(db))[1]
    return refs if len(refs) >= 20 else None


@router.get("/estado")
async def estado(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c = (await db.execute(select(SygCarga).order_by(SygCarga.id.desc()).limit(1))).scalar_one_or_none()
    if not c:
        return {"cargada": False}
    return {"cargada": True, "archivo": c.archivo, "por": c.por, "en": c.en.isoformat() if c.en else None, "filas": c.filas, "ors": c.ors, "calidad": json.loads(c.calidad or "{}")}


@router.post("/cargar")
async def cargar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Reemplaza la base completa. Solo gerente o admin. Devuelve lo que se corrigio o se marco."""
    if u["rol"] not in ("admin", "gerente"):
        raise HTTPException(403, "Solo un gerente o el administrador carga la base.")
    data = await archivo.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "El archivo es demasiado grande.")
    try:
        filas = S.leer_xlsx(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "No se pudo leer el archivo. Debe ser un Excel (.xlsx) con la base de ORs.")
    ors, lineas, cal = S.limpiar(filas)
    if not ors:
        raise HTTPException(400, "El archivo no trae ORs.")
    await db.execute(delete(SygLinea)); await db.execute(delete(SygOR))
    db.add_all([SygOR(id=o["id"], equipo=o["equipo"][:60], equipo_nombre=o["equipo_nombre"], estatus=o["estatus"], grupo=o["grupo"], creada=o["creada"], cierre=o["cierre"],
                      dias_cierre=o["dias_cierre"], problema=o["problema"][:40], area=o["area"], cliente_tipo=o["cliente_tipo"],
                      cliente=o["cliente"][:160], estado_origen=o["estado_origen"][:60], resolucion=o["resolucion"], ticket=o.get("ticket") or None, origen=(o.get("origen") or None)) for o in ors.values()])
    db.add_all([SygLinea(or_id=l["or_id"], tipo=l["tipo"], item=l["item"][:60], descripcion=l["descripcion"], cantidad=l["cantidad"], importe=l["importe"], alerta=",".join(l.get("alerta") or [])) for l in lineas])
    c = SygCarga(archivo=(archivo.filename or "")[:200], por=u.get("sub"), filas=len(filas), ors=len(ors), calidad=json.dumps(cal, ensure_ascii=False))
    db.add(c)
    await db.commit()
    _mem["id"] = None
    return {"ok": True, "ors": len(ors), "lineas": len(lineas), "calidad": cal}


@router.get("/resumen")
async def resumen(desde: str = "", hasta: str = "", area: str = "", problema: str = "", fallas: bool = False, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c, ors, ln = await _cargar_mem(db)
    if not c:
        return {"vacio": True}
    return S.reporte(ors, ln, desde or None, hasta or None, area, problema, fallas=fallas, refs_cat=await _refs_cat(db))


@router.get("/buscar")
async def buscar(q: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c, ors, ln = await _cargar_mem(db)
    return S.buscar(ors, q) if c else []


@router.get("/producto")
async def producto(sku: str, desde: str = "", hasta: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Ficha completa de un producto por SKU (acepta el codigo con o sin guiones y en minusculas)."""
    c, ors, ln = await _cargar_mem(db)
    if not c:
        raise HTTPException(404, "Aun no se carga la base.")
    r = S.producto(ors, ln, sku, desde or None, hasta or None, refs_cat=await _refs_cat(db))
    if r.get("encontrado"):
        k = S.norm(sku)
        cat = [i for i in (await db.execute(select(CatalogoItem).where(CatalogoItem.sku.ilike(f"%{k[:4]}%")))).scalars() if S.norm(i.sku) == k]
        r["catalogo"] = {"en_catalogo": bool(cat), "descripcion": (cat[0].descripcion or "") if cat else ""}
    return r


@router.get("/validacion")
async def validacion(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Compara equipos y refacciones capturados contra los catalogos precargados (maquinaria, refacciones y categorias SAP) para hallar errores de captura."""
    c, ors, ln = await _cargar_mem(db)
    if not c:
        raise HTTPException(404, "Aun no se carga la base.")
    equipos, refs = await _catalogos(db)
    if not equipos and not refs:
        return {"sin_catalogos": True}
    r = S.validar_catalogos(ors, ln, equipos, refs)
    r["catalogos"] = {"equipos": len(equipos), "refacciones": len(refs)}
    return r


@router.get("/exportar")
async def exportar(que: str = "refacciones", desde: str = "", hasta: str = "", fallas: bool = False, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c, ors, ln = await _cargar_mem(db)
    if not c:
        raise HTTPException(404, "Aun no se carga la base.")
    r = S.reporte(ors, ln, desde or None, hasta or None, fallas=fallas, refs_cat=await _refs_cat(db))
    if que == "equipos":
        cols = [("equipo", "Equipo"), ("nombre", "Descripción"), ("atenciones", "Atenciones"), ("pct", "% del total"), ("acum", "% acumulado"), ("clase", "Clase 80/20"),
                ("pct_defecto", "% defecto de fábrica"), ("dias_prom", "Días promedio de cierre"), ("refacciones_unidades", "Refacciones (piezas)"), ("refaccion_principal", "Refacción principal")]
        filas = r["equipos"]
    else:
        cols = [("item", "Refacción"), ("descripcion", "Descripción"), ("unidades", "Piezas"), ("ors", "ORs"), ("equipos", "Equipos distintos"), ("importe", "Importe sin IVA"),
                ("precio_unit", "Precio unitario"), ("pct", "% del total"), ("acum", "% acumulado"), ("clase", "Clase 80/20"), ("equipo_principal", "Equipo principal"), ("revisar", "Revisar captura")]
        filas = r["refacciones"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([t for _, t in cols])
    for f in filas:
        w.writerow([" | ".join(f.get(k)) if isinstance(f.get(k), list) else f.get(k, "") for k, _ in cols])
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="syg_{que}.csv"'})


# ---- Tickets de la plataforma Korei (copia local, cargada desde el CSV del BI) ----
_mt = {"id": None, "t": {}}


async def _tickets_mem(db):
    c = (await db.execute(select(SygTicketCarga).order_by(SygTicketCarga.id.desc()).limit(1))).scalar_one_or_none()
    if c and _mt["id"] != c.id:
        _mt.update(id=c.id, t={t.ticket: {"ticket": t.ticket, "distribuidor": t.distribuidor or "", "factura": t.factura or "", "modelo": t.modelo or "", "creado": t.creado, "cierre": t.cierre,
                                          "estatus": t.estatus or "", "centro": t.centro or "", "clasificacion": t.clasificacion or ""} for t in (await db.execute(select(SygTicket))).scalars()})
    return c, _mt["t"]


@router.get("/tickets/estado")
async def tickets_estado(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c = (await db.execute(select(SygTicketCarga).order_by(SygTicketCarga.id.desc()).limit(1))).scalar_one_or_none()
    if not c:
        return {"cargada": False}
    n = len((await _tickets_mem(db))[1])
    return {"cargada": True, "archivo": c.archivo, "por": c.por, "en": c.en.isoformat() if c.en else None, "filas": c.filas, "nuevos": c.nuevos, "actualizados": c.actualizados, "total": n, "calidad": json.loads(c.calidad or "{}")}


@router.post("/tickets/cargar")
async def tickets_cargar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Suma o actualiza por folio (no borra los que no vengan): se puede cargar todo el historico o solo lo nuevo. Solo gerente o admin."""
    if u["rol"] not in ("admin", "gerente"):
        raise HTTPException(403, "Solo un gerente o el administrador carga los tickets.")
    data = await archivo.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "El archivo es demasiado grande.")
    try:
        tk, cal = T.leer(data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except Exception:
        raise HTTPException(400, "No se pudo leer el archivo. Debe ser el CSV o Excel que sale de la consulta del BI.")
    if not tk:
        raise HTTPException(400, "El archivo no trae tickets validos.")
    folios = list(tk)
    existentes = set()
    for i in range(0, len(folios), 5000):
        existentes |= set((await db.execute(select(SygTicket.ticket).where(SygTicket.ticket.in_(folios[i:i + 5000])))).scalars())
        await db.execute(delete(SygTicket).where(SygTicket.ticket.in_(folios[i:i + 5000])))
    db.add_all([SygTicket(**v) for v in tk.values()])
    db.add(SygTicketCarga(archivo=(archivo.filename or "")[:200], por=u.get("sub"), filas=len(tk), nuevos=len(tk) - len(existentes), actualizados=len(existentes), calidad=json.dumps(cal, ensure_ascii=False)))
    await db.commit()
    _mt["id"] = None
    return {"ok": True, "tickets": len(tk), "nuevos": len(tk) - len(existentes), "actualizados": len(existentes), "calidad": cal}


@router.get("/tickets/resumen")
async def tickets_resumen(desde: str = "", hasta: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c, tk = await _tickets_mem(db)
    if not c:
        return {"vacio": True}
    _, ors, _ = await _cargar_mem(db)
    return T.reporte(tk, ors or {}, desde or None, hasta or None)


@router.get("/tickets/validacion")
async def tickets_validacion(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c, tk = await _tickets_mem(db)
    if not c:
        return {"vacio": True}
    oc, ors, _ = await _cargar_mem(db)
    if not oc:
        return {"sin_ors": True, "tickets_cargados": len(tk)}
    return T.validar_cruce(tk, ors)


@router.get("/politica")
async def politica(desde: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c, ors, _ = await _cargar_mem(db)
    if not c:
        return {"vacio": True}
    return S.politica(ors, desde or None)


@router.get("/tickets/coherencia")
async def tickets_coherencia(desde: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    c, tk = await _tickets_mem(db)
    if not c:
        return {"vacio": True}
    oc, ors, _ = await _cargar_mem(db)
    if not oc:
        return {"sin_ors": True}
    return T.coherencia(tk, ors, desde or None)
