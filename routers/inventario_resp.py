"""Respaldos de un conteo dentro de la herramienta: foto completa, descarga, verificacion contra el estado actual y restauracion.
No escribe en Odoo. Las existencias de Odoo y los costos se guardan como foto de referencia (no se restauran)."""
import io, json, gzip, hashlib, uuid, datetime as dt
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from openpyxl import Workbook
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
import models.models as M
from routers.inventario import inv_user, exige_gestor, conteo_o_404, log
from routers.inventario_xlsx import _hoja
from services.inv_core import txt, ahora

router = APIRouter()

# tablas del conteo (se restauran) y de referencia (solo foto)
TABLAS = {"ubicaciones": (M.InvConteoUbic, "id_conteo"), "lineas": (M.InvConteoLinea, "id_conteo"), "rondas": (M.InvConteoRonda, "id_conteo"),
          "pausas": (M.InvConteoPausa, "id_conteo"), "incidencias": (M.InvIncidencia, "id_conteo"), "reconteo_sku": (M.InvRecontoSKU, "id_conteo"),
          "comprometido": (M.InvComprometido, "id_conteo")}


def _cols(model): return [c.name for c in model.__table__.columns]


def _val(v):
    return v.isoformat() if isinstance(v, (dt.datetime, dt.date)) else v


def _fila(model, o): return {c: _val(getattr(o, c)) for c in _cols(model)}


def _parse(model, d):
    out = {}
    for c in model.__table__.columns:
        v = d.get(c.name)
        if v is not None and isinstance(c.type, M.DateTime): v = dt.datetime.fromisoformat(v)
        out[c.name] = v
    return out


async def _filas(db, model, campo, id_):
    return (await db.execute(select(model).where(getattr(model, campo) == id_))).scalars().all()


async def tomar_foto(db, id_) -> dict:
    c = await conteo_o_404(db, id_)
    d = {"version": 1, "conteo": _fila(M.InvConteo, c), "tablas": {}, "referencia": {}}
    for nom, (model, campo) in TABLAS.items():
        d["tablas"][nom] = [_fila(model, o) for o in await _filas(db, model, campo, id_)]
    d["referencia"]["costos"] = [_fila(M.InvCosto, o) for o in (await db.execute(select(M.InvCosto))).scalars().all()]
    d["referencia"]["existencias_odoo"] = [_fila(M.InvExistencia, o) for o in (await db.execute(select(M.InvExistencia))).scalars().all()]
    return d


async def guardar_respaldo(db, id_, usuario, tipo="manual", nota="") -> M.InvRespaldo:
    d = await tomar_foto(db, id_)
    raw = json.dumps(d, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    gz = gzip.compress(raw, 6)
    filas = {k: len(v) for k, v in d["tablas"].items()}
    filas.update({"costos": len(d["referencia"]["costos"]), "existencias_odoo": len(d["referencia"]["existencias_odoo"])})
    r = M.InvRespaldo(id="RSP-" + uuid.uuid4().hex[:8].upper(), id_conteo=id_, fecha=ahora(), usuario=usuario, tipo=tipo, nota=txt(nota)[:500],
                      sha256=hashlib.sha256(raw).hexdigest(), bytes=len(gz), filas=json.dumps(filas), datos=gz)
    db.add(r)
    await log(db, usuario, "RESPALDO_" + tipo.upper(), f"{id_} {r.id}")
    return r


def _ser(r):
    return {"id": r.id, "id_conteo": r.id_conteo, "fecha": r.fecha.isoformat() if r.fecha else None, "usuario": r.usuario, "tipo": r.tipo, "nota": r.nota,
            "sha256": r.sha256, "kb": round((r.bytes or 0) / 1024, 1), "filas": json.loads(r.filas or "{}")}


async def _resp(db, rid):
    r = await db.get(M.InvRespaldo, txt(rid))
    if not r: raise HTTPException(404, "Respaldo no encontrado")
    return r


def _datos(r):
    raw = gzip.decompress(r.datos)
    if hashlib.sha256(raw).hexdigest() != r.sha256: raise HTTPException(500, "El respaldo esta danado (no coincide su huella)")
    return json.loads(raw)


@router.post("/conteos/{id_}/respaldos")
async def api_crear(id_: str, body: dict = None, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await guardar_respaldo(db, id_, u["email"], "manual", (body or {}).get("nota", ""))
    await db.commit()
    return _ser(r)


@router.get("/conteos/{id_}/respaldos")
async def api_lista(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    rs = (await db.execute(select(M.InvRespaldo).where(M.InvRespaldo.id_conteo == id_).order_by(M.InvRespaldo.fecha.desc()))).scalars().all()
    return [_ser(r) for r in rs]


@router.get("/respaldos/{rid}/descargar")
async def api_descargar(rid: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await _resp(db, rid); _datos(r)
    return Response(r.datos, media_type="application/gzip", headers={"Content-Disposition": f'attachment; filename="{r.id_conteo}_{r.id}.json.gz"'})


@router.get("/respaldos/{rid}/xlsx")
async def api_xlsx(rid: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await _resp(db, rid); d = _datos(r)
    wb = Workbook(); wb.remove(wb.active)
    c = d["conteo"]
    _hoja(wb, "Respaldo", ["Dato", "Valor"], [["Respaldo", r.id], ["Conteo", f'{c["id"]} - {c.get("nombre") or ""}'], ["Estatus al respaldar", c.get("estatus")], ["Fecha", r.fecha.isoformat() if r.fecha else ""],
          ["Hecho por", r.usuario], ["Tipo", r.tipo], ["Nota", r.nota], ["Huella SHA-256", r.sha256]] + [[f"Filas {k}", v] for k, v in json.loads(r.filas).items()])
    for nom in ("ubicaciones", "lineas", "rondas", "incidencias", "reconteo_sku", "comprometido", "pausas"):
        filas = d["tablas"].get(nom, [])
        if not filas: continue
        cols = list(filas[0].keys())
        _hoja(wb, nom, cols, [[f.get(k) for k in cols] for f in filas])
    ex = d["referencia"]["existencias_odoo"]
    if ex: _hoja(wb, "existencias_odoo", ["codigo", "producto", "producto_desc", "cantidad", "reservado"], [[e["codigo"], e["producto"], e["producto_desc"], e["cantidad"], e["reservado"]] for e in ex])
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="{r.id_conteo}_{r.id}.xlsx"'})


def _clave_l(f): return (f["codigo"], f["producto"])


def comparar(d, act) -> dict:
    """Diferencias entre el respaldo (d) y el estado actual (act, misma forma)."""
    out = {"tablas": {}, "lineas_cambiadas": [], "ubicaciones_cambiadas": []}
    for nom in TABLAS:
        out["tablas"][nom] = {"respaldo": len(d["tablas"].get(nom, [])), "actual": len(act["tablas"].get(nom, []))}
    a = {_clave_l(f): f for f in d["tablas"]["lineas"]}; b = {_clave_l(f): f for f in act["tablas"]["lineas"]}
    for k in sorted(set(a) | set(b)):
        x, y = a.get(k), b.get(k)
        if x is None: out["lineas_cambiadas"].append({"codigo": k[0], "producto": k[1], "cambio": "nueva", "esperado": y["esperado"], "contado_antes": None, "contado_ahora": y["contado"]})
        elif y is None: out["lineas_cambiadas"].append({"codigo": k[0], "producto": k[1], "cambio": "eliminada", "esperado": x["esperado"], "contado_antes": x["contado"], "contado_ahora": None})
        elif x["contado"] != y["contado"] or x["esperado"] != y["esperado"]:
            out["lineas_cambiadas"].append({"codigo": k[0], "producto": k[1], "cambio": "modificada", "esperado": f'{x["esperado"]} -> {y["esperado"]}', "contado_antes": x["contado"], "contado_ahora": y["contado"]})
    ua = {f["codigo"]: f for f in d["tablas"]["ubicaciones"]}; ub = {f["codigo"]: f for f in act["tablas"]["ubicaciones"]}
    for k in sorted(set(ua) | set(ub)):
        x, y = ua.get(k), ub.get(k)
        if (x or {}).get("estado") != (y or {}).get("estado") or (x or {}).get("ronda") != (y or {}).get("ronda"):
            out["ubicaciones_cambiadas"].append({"codigo": k, "antes": f'{x["estado"]} r{x["ronda"]}' if x else "no existia", "ahora": f'{y["estado"]} r{y["ronda"]}' if y else "ya no existe"})
    out["sin_cambios"] = not out["lineas_cambiadas"] and not out["ubicaciones_cambiadas"] and all(v["respaldo"] == v["actual"] for v in out["tablas"].values())
    return out


@router.get("/respaldos/{rid}/verificar")
async def api_verificar(rid: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await _resp(db, rid); d = _datos(r)
    act = await tomar_foto(db, r.id_conteo)
    cmp = comparar(d, act)
    cmp["integro"] = True; cmp["respaldo"] = _ser(r)
    cmp["lineas_cambiadas"] = cmp["lineas_cambiadas"][:500]; cmp["ubicaciones_cambiadas"] = cmp["ubicaciones_cambiadas"][:500]
    return cmp


@router.post("/respaldos/{rid}/restaurar")
async def api_restaurar(rid: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Devuelve el conteo al estado del respaldo. Antes guarda un respaldo 'previo' del estado actual, para poder volver atras."""
    exige_gestor(u)
    r = await _resp(db, rid); d = _datos(r)
    if txt(body.get("confirmar")) != r.id_conteo:
        raise HTTPException(422, f"Para restaurar escribe el codigo del conteo ({r.id_conteo}) en 'confirmar'")
    c = await conteo_o_404(db, r.id_conteo)
    previo = await guardar_respaldo(db, r.id_conteo, u["email"], "previo", f"Antes de restaurar {r.id}")
    for nom, (model, campo) in TABLAS.items():
        await db.execute(delete(model).where(getattr(model, campo) == r.id_conteo))
    await db.flush()
    for nom, (model, campo) in TABLAS.items():
        for f in d["tablas"].get(nom, []):
            f = _parse(model, f)
            if nom != "incidencias": f.pop("id", None)
            db.add(model(**f))
    for k, v in _parse(M.InvConteo, d["conteo"]).items():
        if k != "id": setattr(c, k, v)
    await log(db, u["email"], "RESPALDO_RESTAURADO", f"{r.id_conteo} desde {r.id}; previo {previo.id}")
    await db.commit()
    return {"ok": True, "respaldo_previo": previo.id}
