"""Historial del conteo: bitacora filtrable, fusion/correccion de claves mal escritas en todo el conteo y cortes guardados del reporte final."""
import io, json, gzip, hashlib, uuid, datetime as dt
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from openpyxl import Workbook
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
import models.models as M
from routers.inventario import inv_user, exige_gestor, conteo_o_404, log, claves_conocidas, lineas_de, costos_mapa, cat_otras_un
from routers.inventario_fin import api_final
from routers.inventario_resp import guardar_respaldo
from routers.inventario_xlsx import _hoja
from services.inv_core import txt, num, ahora, norm_clave, sugerencia_clave, r2, es_otra_un

router = APIRouter()
GENERALES = ("SYNC_ODOO", "UBICACIONES_IMPORTADAS")


# ───────────────────────── bitacora ─────────────────────────
async def _log_filas(db, id_, accion="", usuario="", q="", desde="", hasta="", general=True, limite=3000):
    cond = [M.InvLog.detalle.ilike(f"%{id_}%")]
    if general: cond.append(M.InvLog.accion.in_(GENERALES))
    g = select(M.InvLog).where(or_(*cond))
    if accion: g = g.where(M.InvLog.accion == accion)
    if usuario: g = g.where(M.InvLog.usuario.ilike(f"%{usuario}%"))
    if q: g = g.where(M.InvLog.detalle.ilike(f"%{q}%"))
    if desde: g = g.where(M.InvLog.fecha >= dt.datetime.fromisoformat(desde))
    if hasta: g = g.where(M.InvLog.fecha < dt.datetime.fromisoformat(hasta) + dt.timedelta(days=1))
    rows = (await db.execute(g.order_by(M.InvLog.fecha.desc(), M.InvLog.id.desc()).limit(limite))).scalars().all()
    return [{"fecha": r.fecha.isoformat() if r.fecha else None, "usuario": r.usuario, "accion": r.accion, "detalle": r.detalle} for r in rows]


@router.get("/conteos/{id_}/historial")
async def api_historial(id_: str, accion: str = "", usuario: str = "", q: str = "", desde: str = "", hasta: str = "", general: bool = True, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); await conteo_o_404(db, id_)
    f = await _log_filas(db, id_, accion, usuario, q, desde, hasta, general, 1500)
    acc = sorted({x for (x,) in (await db.execute(select(M.InvLog.accion).where(or_(M.InvLog.detalle.ilike(f"%{id_}%"), M.InvLog.accion.in_(GENERALES))).distinct())).all()})
    return {"filas": f, "acciones": acc, "tope": len(f) >= 1500}


@router.get("/conteos/{id_}/historial.xlsx")
async def api_historial_xlsx(id_: str, accion: str = "", usuario: str = "", q: str = "", desde: str = "", hasta: str = "", general: bool = True, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); await conteo_o_404(db, id_)
    f = await _log_filas(db, id_, accion, usuario, q, desde, hasta, general, 20000)
    wb = Workbook(); wb.remove(wb.active)
    _hoja(wb, "Historial", ["Fecha", "Usuario", "Accion", "Detalle"], [[x["fecha"], x["usuario"], x["accion"], x["detalle"]] for x in f])
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="{id_}_historial.xlsx"'})


# ───────────────────────── claves mal escritas / mayusculas ─────────────────────────
async def _propuestas(db, id_):
    conocidas = await claves_conocidas(db)                  # {normalizada: clave oficial}
    oficiales = set(conocidas.values())
    cat, cm = await cat_otras_un(db), await costos_mapa(db)
    por = {}
    for l in await lineas_de(db, id_):
        p = txt(l.producto)
        if not p or p in oficiales or l.contado is None or txt(l.origen).startswith("fusion"): continue
        if es_otra_un(bool(l.inesperado), l.origen, p, cat): continue
        d = por.setdefault(p, {"de": p, "piezas": 0.0, "ubicaciones": []})
        d["piezas"] += num(l.contado); d["ubicaciones"].append(txt(l.codigo))
    out = []
    for p, d in por.items():
        k = norm_clave(p)
        if k in conocidas: a, tipo = conocidas[k], "formato"        # solo cambia mayusculas, espacios o guiones
        else:
            a = sugerencia_clave(p, conocidas); tipo = "parecida"    # error de escritura probable
        if not a: continue
        out.append({"de": p, "a": a, "tipo": tipo, "piezas": d["piezas"], "n_ubicaciones": len(d["ubicaciones"]), "ubicaciones": sorted(d["ubicaciones"])[:8],
                    "costo": cm.get(a, 0), "valor": r2(d["piezas"] * cm.get(a, 0)), "costo_actual": cm.get(p, 0)})
    out.sort(key=lambda x: (x["tipo"] != "formato", -abs(x["valor"]), -x["piezas"]))
    return out


@router.get("/conteos/{id_}/claves/propuestas")
async def api_claves(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); await conteo_o_404(db, id_)
    r = await _propuestas(db, id_)
    return {"propuestas": r, "formato": sum(1 for x in r if x["tipo"] == "formato"), "parecidas": sum(1 for x in r if x["tipo"] == "parecida"),
            "nota": "«Formato» = misma clave con otras mayusculas, espacios o guiones. «Parecida» = posible error de escritura: revisala antes de fusionar. Antes de fusionar se guarda un respaldo automatico."}


@router.post("/conteos/{id_}/claves/fusionar")
async def api_claves_fusionar(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    c = await conteo_o_404(db, id_)
    if c.estatus == "cerrado": raise HTTPException(409, "El conteo esta cerrado")
    items = [(txt(i.get("de")), txt(i.get("a"))) for i in (body.get("items") or []) if txt(i.get("de")) and txt(i.get("a"))]
    if not items: raise HTTPException(422, "Elige al menos una clave")
    oficiales = set((await claves_conocidas(db)).values())
    for de, a in items:
        if a not in oficiales: raise HTTPException(422, f"«{a}» no es una clave conocida del sistema")
        if de == a: raise HTTPException(422, f"«{de}» ya es la clave correcta")
    previo = await guardar_respaldo(db, id_, u["email"], "previo", "Antes de fusionar claves: " + "; ".join(f"{d}→{a}" for d, a in items)[:300])
    ls = await lineas_de(db, id_); t = ahora(); res = []
    for de, a in items:
        mov = [l for l in ls if txt(l.producto) == de and l.contado is not None]
        if not mov: continue
        n = piezas = 0
        for l in mov:
            tgt = next((x for x in ls if txt(x.codigo) == txt(l.codigo) and txt(x.producto) == a), None)
            mover = num(l.contado)
            if tgt is not None:
                tgt.contado = (0 if tgt.contado is None else num(tgt.contado)) + mover; tgt.veces = (tgt.veces or 0) + 1; tgt.fecha_conteo = t
                l.contado = 0; l.inesperado = False; l.origen = "fusion→" + a
            else:
                l.producto = a; l.origen = "fusion←" + de   # solo cambia la clave: la linea sigue siendo no esperada en esa ubicacion
            n += 1; piezas += mover
        # el historial de rondas conserva la cuenta, con la clave corregida
        for rr in (await db.execute(select(M.InvConteoRonda).where(M.InvConteoRonda.id_conteo == id_, M.InvConteoRonda.producto == de))).scalars().all():
            rr.producto = a
        await log(db, u["email"], "FUSION_CLAVES", f"{id_} {de} → {a}: {n} ubicaciones, {piezas:g} pzas (respaldo previo {previo.id})")
        res.append({"de": de, "a": a, "ubicaciones": n, "piezas": piezas})
    await db.commit()
    return {"fusionadas": res, "respaldo_previo": previo.id}


# ───────────────────────── cortes del reporte final ─────────────────────────
def _resumen(r):
    out = {}
    for k, v in r.items():
        if isinstance(v, (dict,)) and len(json.dumps(v, default=str)) < 3000: out[k] = v
        elif isinstance(v, (int, float, str, bool)) or v is None: out[k] = v
    return out


async def guardar_corte(db, id_, u, nota="", actualizar_costos=False, movimientos=False) -> M.InvCorte:
    r = await api_final(id_, actualizar_costos, movimientos, True, db, u)
    raw = json.dumps(r, ensure_ascii=False, default=str, separators=(",", ":")).encode()
    gz = gzip.compress(raw, 6)
    k = M.InvCorte(id="CRT-" + uuid.uuid4().hex[:8].upper(), id_conteo=id_, fecha=ahora(), usuario=u["email"], nota=txt(nota)[:500],
                   parametros=json.dumps({"actualizar_costos": actualizar_costos, "movimientos": movimientos}), resumen=json.dumps(_resumen(r), ensure_ascii=False, default=str),
                   sha256=hashlib.sha256(raw).hexdigest(), bytes=len(gz), datos=gz)
    db.add(k)
    await log(db, u["email"], "CORTE_GUARDADO", f"{id_} {k.id} {txt(nota)[:120]}")
    return k


def _ser_corte(k):
    return {"id": k.id, "id_conteo": k.id_conteo, "fecha": k.fecha.isoformat() if k.fecha else None, "usuario": k.usuario, "nota": k.nota, "kb": round((k.bytes or 0) / 1024, 1),
            "parametros": json.loads(k.parametros or "{}"), "resumen": json.loads(k.resumen or "{}"), "sha256": k.sha256}


@router.post("/conteos/{id_}/cortes")
async def api_corte_crear(id_: str, body: dict = None, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); await conteo_o_404(db, id_)
    b = body or {}
    k = await guardar_corte(db, id_, u, b.get("nota", ""), bool(b.get("actualizar_costos")), bool(b.get("movimientos")))
    await db.commit()
    return _ser_corte(k)


@router.get("/conteos/{id_}/cortes")
async def api_cortes(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    ks = (await db.execute(select(M.InvCorte).where(M.InvCorte.id_conteo == id_).order_by(M.InvCorte.fecha.desc()))).scalars().all()
    return [_ser_corte(k) for k in ks]


async def _corte(db, cid):
    k = await db.get(M.InvCorte, txt(cid))
    if not k: raise HTTPException(404, "Corte no encontrado")
    raw = gzip.decompress(k.datos)
    if hashlib.sha256(raw).hexdigest() != k.sha256: raise HTTPException(500, "El corte esta danado (no coincide su huella)")
    return k, json.loads(raw)


@router.get("/cortes/{cid}/descargar")
async def api_corte_desc(cid: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); k, _ = await _corte(db, cid)
    return Response(k.datos, media_type="application/gzip", headers={"Content-Disposition": f'attachment; filename="{k.id_conteo}_{k.id}.json.gz"'})


def _plano(v): return v if isinstance(v, (int, float, str, bool)) or v is None else json.dumps(v, ensure_ascii=False, default=str)[:300]


@router.get("/cortes/{cid}/xlsx")
async def api_corte_xlsx(cid: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); k, r = await _corte(db, cid)
    wb = Workbook(); wb.remove(wb.active)
    filas = [["Corte", k.id], ["Conteo", k.id_conteo], ["Fecha", k.fecha.isoformat() if k.fecha else ""], ["Hecho por", k.usuario], ["Nota", k.nota], ["Parametros", k.parametros], ["Huella SHA-256", k.sha256]]
    for nom, v in _resumen(r).items():
        if isinstance(v, dict):
            for kk, vv in v.items(): filas.append([f"{nom}.{kk}", _plano(vv)])
        else: filas.append([nom, _plano(v)])
    _hoja(wb, "Corte", ["Dato", "Valor"], filas)
    for nom, v in r.items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            cols = []
            for d in v[:2000]:
                for c in d:
                    if c not in cols: cols.append(c)
            _hoja(wb, nom, cols, [[_plano(d.get(c)) for c in cols] for d in v[:20000]])
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="{k.id_conteo}_{k.id}.xlsx"'})
