"""Inventario: reporte por SOCIEDAD (multisociedades en un mismo almacen). La sociedad de cada producto se marca en «Otras unidades de negocio» (los que no
estan marcados cuentan como la sociedad base). Por sociedad: resumen (inventario, faltantes, sobrantes, absoluto, variacion, confiabilidad), compensacion
(F-CLE-AUD-012), traspasos entre sociedades que explican sobrantes/faltantes (hoja Importes TT) y productos no encontrados en el sistema."""
import io
import os
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy import select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
import uuid
import unicodedata
from models.models import InvConteo, InvConteoLinea, InvConteoUbic, InvCosto, InvOtraUN, InvTraspasoSoc
from routers.inventario import inv_user, exige_gestor, conteo_o_404, ubs_de, lineas_de, cat_otras_un, costos_mapa, log
from routers.inventario_fin import UNIDADES_NEGOCIO, existencias_exis
from services.inv_core import EPS, ahora, iso, norm_clave, num, r2, txt

router = APIRouter()


PENDIENTE = "Pendiente por aclarar"   # lo importado sin sociedad: se aclara a mano


def sociedad_base():
    return txt(os.getenv("INV_SOCIEDAD_BASE")) or "ECOR"


def soc_de(cat, producto):
    u = cat.get(txt(producto).upper())
    return u if u and u != "Sin asignar" else sociedad_base()


def _ids(id_, ids):
    return [x for x in (ids or [id_]) if x]


def skus_por_sociedad(por, base, exis=None, cm=None, cob=None):
    """Un renglon por SKU con diferencia: contado / sistema por sociedad y total, para validar y ver posibles compensaciones entre sociedades."""
    socs = sorted(por, key=lambda x: (x != base, x == PENDIENTE, x))
    claves = {}
    for soc, skus in por.items():
        for k, s in skus.items():
            r = claves.setdefault(norm_clave(k), {"producto": k, "descripcion": s["descripcion"], "costo": s["costo"], "por": {}, "ubic": []})
            r["por"][soc] = {"sistema": s["sistema"], "contado": s["contado"]}
            if not r["descripcion"] and s["descripcion"]: r["descripcion"] = s["descripcion"]
            for u in s["ubicaciones"]:
                if len(r["ubic"]) < 12: r["ubic"].append(u)
    solo_exis = 0
    for kk, v in (exis or {}).items():   # lo que Odoo tiene en Exis (sin ubicacion) tambien es sistema de la base: si se conto en otra ubicacion no es sobrante, y si no se encontro es faltante
        r = claves.get(kk)
        if r is None:
            r = claves[kk] = {"producto": v["producto"], "descripcion": v["descripcion"], "costo": (cm or {}).get(v["producto"], 0.0), "por": {}, "ubic": []}; solo_exis += 1
        b = r["por"].setdefault(base, {"sistema": 0.0, "contado": 0.0}); b["sistema"] += v["cantidad"]; r["exis"] = r.get("exis", 0.0) + v["cantidad"]
    filas = []
    for r in claves.values():
        # Fuente de verdad: Odoo (la base). Lo contado en las demas sociedades se muestra como "contado en otras sociedades" y su sistema no se usa: la consideracion es de auditoria.
        for soc, v in r["por"].items():
            if soc != base: v["sistema_ignorado"] = v["sistema"]; v["sistema"] = 0.0
        difs = {soc: v["contado"] - v["sistema"] for soc, v in r["por"].items()}
        if not any(abs(d) > EPS for d in difs.values()): continue
        otras = sum(v["contado"] for soc, v in r["por"].items() if soc != base)
        sis = sum(v["sistema"] for v in r["por"].values()); con = sum(v["contado"] for v in r["por"].values()); dt = con - sis
        sob = sum(d for d in difs.values() if d > EPS); fal = -sum(d for d in difs.values() if d < -EPS)
        dbase = difs.get(base, 0.0)
        if abs(dt) <= EPS: est = "compensa"        # lo que falta en Odoo se contó en otra sociedad: el total cuadra
        elif otras > EPS and abs(dbase) <= EPS: est = "otras"   # solo contado en otras sociedades, Odoo cuadra: lo decide auditoria
        elif sob > EPS and fal > EPS: est = "parcial"   # compensa una parte; queda diferencia
        else: est = "falta" if dt < 0 else "sobra"
        filas.append({"producto": r["producto"], "descripcion": r["descripcion"], "costo": r["costo"], "por_sociedad": {soc: {"sistema": r["por"][soc]["sistema"], "contado": r["por"][soc]["contado"]} for soc in r["por"]}, "contado_otras": otras,
                      "sistema": sis, "contado": con, "diferencia": dt, "valor": r2(dt * r["costo"]), "compensable": min(sob, fal), "valor_compensable": r2(min(sob, fal) * r["costo"]), "estado": est, "ubicaciones": "; ".join(r["ubic"]), "exis": r.get("exis", 0.0)})
    filas.sort(key=lambda x: -(abs(x["valor"]) or abs(x["diferencia"]) * 0.001))
    cob = dict(cob or {}); cob.update({"skus": len(claves), "skus_solo_en_exis": solo_exis, "skus_en_exis": sum(1 for r in claves.values() if r.get("exis"))})
    return {"cobertura": cob, "sociedades": socs, "filas": filas, "con_diferencia": len(filas), "compensan": sum(1 for f in filas if f["estado"] == "compensa"), "parciales": sum(1 for f in filas if f["estado"] == "parcial")}


async def sociedades_de(db, id_, ids=None, detalle=False):
    """ids: varios conteos consolidados (se calculan juntos). Sociedad de una linea: la marcada en el producto, si no la del conteo, si no la base."""
    from routers.inventario_fin import _union_conteos
    ids = _ids(id_, ids); aviso = []
    if len(ids) > 1:
        pseudo, cs, ubl, lins, _ = await _union_conteos(db, ids, aviso); nombre = txt(pseudo.nombre)
    else:
        c = await conteo_o_404(db, ids[0]); cs = [c]; ubl = await ubs_de(db, c.id); lins = await lineas_de(db, c.id); nombre = txt(c.nombre)
    ubs = {txt(x.codigo): x for x in ubl}; soc_c = {c.id: txt(c.sociedad) for c in cs}; ext_c = {c.id: txt(c.tipo) == "externo" for c in cs}; objs = {c.id: c for c in cs}
    for o in {txt(l.id_origen) for l in lins if txt(l.id_origen)} - set(soc_c):   # conteo consolidado: la sociedad la da el conteo de origen
        co = await db.get(InvConteo, o); soc_c[o] = txt(co.sociedad) if co else ""; ext_c[o] = bool(co) and txt(co.tipo) == "externo"
        if co: objs[o] = co
    origenes = [{"id": o, "nombre": txt(c.nombre), "sociedad": txt(c.sociedad), "renglones": sum(1 for l in lins if (txt(l.id_origen) or txt(l.id_conteo)) == o)} for o, c in sorted(objs.items()) if ext_c.get(o)]
    cat = await cat_otras_un(db); cm = await costos_mapa(db); base = sociedad_base()
    trs = (await db.execute(select(InvTraspasoSoc).where(InvTraspasoSoc.id_conteo.in_([c.id for c in cs])).order_by(InvTraspasoSoc.id))).scalars().all()
    def soc_linea(l):
        # Odoo = la base (ECOR). Un conteo importado trae su sociedad; si no la trae, se toma la marcada en el producto y, si tampoco, queda pendiente por aclarar.
        o = txt(l.id_origen) or txt(l.id_conteo); sc = soc_c.get(o)
        u = cat.get(txt(l.producto).upper()); u = u if u and u != "Sin asignar" else None
        if ext_c.get(o): return sc or u or PENDIENTE
        return u if u and num(l.esperado) <= EPS else (sc or base)   # de Odoo: ECOR; solo lo marcado que Odoo no tiene (mercancia de otra unidad) va a su sociedad
    por = {}   # sociedad -> {sku -> acumulados}
    for l in lins:
        cod = txt(l.codigo)
        if cod not in ubs or ubs[cod].estado != "contada" or l.contado is None: continue
        soc = soc_linea(l); k = txt(l.producto)
        s = por.setdefault(soc, {}).setdefault(k, {"producto": k, "descripcion": txt(l.producto_desc), "costo": cm.get(k, 0.0), "sistema": 0.0, "contado": 0.0, "falt": 0.0, "sobr": 0.0, "ubicaciones": []})
        esp, con = num(l.esperado), num(l.contado); d = con - esp
        s["sistema"] += esp; s["contado"] += con
        if d < 0: s["falt"] += -d
        elif d > 0: s["sobr"] += d
        if con > 0 and cod not in s["ubicaciones"]: s["ubicaciones"].append(f"{cod}({con:g})")
    for t in trs: por.setdefault(txt(t.sociedad) or base, {})
    out = []
    for soc in sorted(por, key=lambda x: (x != base, x == PENDIENTE, x)):
        skus = por[soc]; tot = {"inv": 0.0, "falt": 0.0, "sobr": 0.0, "comp": 0.0, "us": 0.0, "uc": 0.0}; sob, fal, noenc, sin_costo = [], [], [], []
        for k in sorted(skus):
            s = skus[k]; cs_ = s["costo"]; dif = s["contado"] - s["sistema"]
            if cs_ <= 0 and (abs(dif) > EPS or s["sistema"] > EPS): sin_costo.append(k)
            tot["inv"] += s["sistema"] * cs_; tot["us"] += s["sistema"]; tot["uc"] += s["contado"]
            tot["comp"] += min(s["falt"], s["sobr"]) * cs_
            if dif > EPS:
                tot["sobr"] += dif * cs_; sob.append({"codigo": k, "descripcion": s["descripcion"], "pu": cs_, "diferencia": dif, "importe": r2(dif * cs_)})
                if s["sistema"] <= EPS: noenc.append({"codigo": k, "descripcion": s["descripcion"], "cantidad": s["contado"], "ubicacion": ";".join(s["ubicaciones"])[:300]})
            elif dif < -EPS:
                tot["falt"] += -dif * cs_; fal.append({"codigo": k, "descripcion": s["descripcion"], "pu": cs_, "diferencia": dif, "importe": r2(dif * cs_)})
        mis = [t for t in trs if (txt(t.sociedad) or base) == soc]
        ent = sum(num(t.cantidad) * cm.get(txt(t.producto), 0) for t in mis if t.tipo == "entrada"); sal = sum(num(t.cantidad) * cm.get(txt(t.producto), 0) for t in mis if t.tipo == "salida")
        absol = tot["falt"] + tot["sobr"]; sa, fa = tot["sobr"] - ent, tot["falt"] - sal; absa = abs(sa) + abs(fa)
        var = (absol / tot["inv"]) if tot["inv"] > EPS else None; vara = (absa / tot["inv"]) if tot["inv"] > EPS else None
        sob.sort(key=lambda x: -x["importe"]); fal.sort(key=lambda x: x["importe"]); noenc.sort(key=lambda x: -x["cantidad"])
        out.append({"sociedad": soc, "es_base": soc == base, "skus": len(skus), "unidades_sistema": tot["us"], "unidades_contado": tot["uc"], "total_inventario": r2(tot["inv"]), "faltantes": r2(-tot["falt"]), "sobrantes": r2(tot["sobr"]),
                    "absoluto": r2(absol), "variacion": None if var is None else round(var, 4), "confiabilidad": None if var is None else round(1 - var, 4), "compensado": r2(tot["comp"]),
                    "traspaso_entrada": r2(ent), "traspaso_salida": r2(sal), "sobrante_ajustado": r2(sa), "faltante_ajustado": r2(-fa), "absoluto_ajustado": r2(absa),
                    "variacion_ajustada": None if vara is None else round(vara, 4), "confiabilidad_ajustada": None if vara is None else round(1 - vara, 4),
                    "sobrantes_det": sob, "faltantes_det": fal, "no_encontrados": noenc, "sin_costo": sin_costo})
    # compensacion ENTRE sociedades: el mismo producto sobra en una sociedad y falta en otra (la mercancia esta fisicamente en los almacenes contados)
    sob_q, fal_q, info = {}, {}, {}
    for soc, skus in por.items():
        for k, s in skus.items():
            kk = norm_clave(k); dif = s["contado"] - s["sistema"]; info.setdefault(kk, {"producto": k, "descripcion": s["descripcion"], "costo": s["costo"]})
            if dif > EPS: sob_q[(kk, soc)] = dif
            elif dif < -EPS: fal_q[(kk, soc)] = -dif
    for t in trs:   # lo ya registrado como traspaso ya no se sugiere
        kk = norm_clave(txt(t.producto)); soc = txt(t.sociedad) or base
        if t.tipo == "entrada" and (kk, soc) in sob_q: sob_q[(kk, soc)] = max(0.0, sob_q[(kk, soc)] - num(t.cantidad))
        if t.tipo == "salida" and (kk, soc) in fal_q: fal_q[(kk, soc)] = max(0.0, fal_q[(kk, soc)] - num(t.cantidad))
    entre = []
    for kk in sorted({k for k, _ in sob_q} & {k for k, _ in fal_q}):
        sobs = [[s, q] for (k, s), q in sob_q.items() if k == kk and q > EPS]; fals = [[s, q] for (k, s), q in fal_q.items() if k == kk and q > EPS]
        for fs in fals:
            for ss in sobs:
                if fs[0] == ss[0] or PENDIENTE in (fs[0], ss[0]) or fs[1] <= EPS or ss[1] <= EPS: continue   # lo pendiente por aclarar no se compensa hasta tener sociedad
                q = min(fs[1], ss[1]); fs[1] -= q; ss[1] -= q; i = info[kk]
                entre.append({"producto": i["producto"], "descripcion": i["descripcion"], "sociedad_sobrante": ss[0], "sociedad_faltante": fs[0], "cantidad": q, "costo": i["costo"], "importe": r2(q * i["costo"])})
    entre.sort(key=lambda x: -x["importe"])
    tt = [{"id": t.id, "id_conteo": t.id_conteo, "sociedad": txt(t.sociedad) or base, "tipo": txt(t.tipo), "producto": txt(t.producto), "cantidad": num(t.cantidad), "folio": txt(t.folio), "nota": txt(t.nota),
           "costo": cm.get(txt(t.producto), 0.0), "importe": r2(num(t.cantidad) * cm.get(txt(t.producto), 0.0)), "creado_por": txt(t.creado_por), "fecha": iso(t.fecha)} for t in trs]
    pp = next((x for x in out if x["sociedad"] == PENDIENTE), None)
    pend = {"skus": pp["skus"], "valor_absoluto": pp["absoluto"], "sin_costo": len(pp["sin_costo"])} if pp else None
    if pp: aviso.append(f"{pp['skus']} productos de conteos importados no traen sociedad y quedaron como «{PENDIENTE}». Ponle la sociedad al conteo o marca la de cada producto para poder compensarlos.")
    extra = {}
    if detalle:
        cont = {c_ for c_, x in ubs.items() if x.estado == "contada"}
        try: ex_ = await existencias_exis(db, cont)
        except Exception as e_: ex_ = {}; aviso.append(f"No se pudo revisar lo que Odoo tiene en Exis ({str(e_)[:100]}): el reporte no lo incluye.")
        extra = {"skus": skus_por_sociedad(por, base, ex_, cm, {"ubicaciones": len(ubs), "ubicaciones_contadas": len(cont), "ubicaciones_sin_contar": len(ubs) - len(cont), "renglones": len(lins)})}
    return {**extra, "conteo": {"id": ids[0] if len(ids) == 1 else "CONSOLIDADO", "nombre": nombre, "ids": ids}, "base": base, "sociedades": out, "traspasos": tt, "unidades": UNIDADES_NEGOCIO, "avisos": aviso,
            "entre_sociedades": {"sugeridas": entre, "total": r2(sum(x["importe"] for x in entre))},
            "pendiente": pend, "origenes": origenes, "marcados": len(cat), "aviso": "" if (len(cat) or any(soc_c.values())) else f"Ningun producto ni conteo tiene otra sociedad: todo cuenta como {base}. Marca la sociedad para ver el desglose."}


def ids_de(txt_ids):
    return [x.strip() for x in (txt_ids or "").split(",") if x.strip()]


@router.get("/conteos/{id_}/sociedades")
async def api_sociedades(id_: str, ids: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    return await sociedades_de(db, id_, ids_de(ids))


@router.get("/conteos/{id_}/sociedades/skus")
async def api_sociedades_skus(id_: str, ids: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Reporte de SKUs con diferencia: contado / sistema por sociedad (Odoo = ECOR) y total."""
    exige_gestor(u)
    d = await sociedades_de(db, id_, ids_de(ids), detalle=True)
    return {"conteo": d["conteo"], "base": d["base"], "avisos": d["avisos"], **d["skus"]}


def tabla_skus(d):
    r = d["skus"]; socs, base = r["sociedades"], d["base"]
    ETQ = {"otras": "Contado en otra sociedad (auditoria decide)", "compensa": "Se compensa entre sociedades", "parcial": "Compensa en parte", "falta": "Falta", "sobra": "Sobra"}
    nom = lambda s_: f"{s_} (Odoo)" if s_ == base else s_
    cols = ["SKU", "Descripcion", "Costo"]
    for s_ in socs: cols += [f"{nom(s_)} contado", f"{nom(s_)} sistema"]
    cols += ["En Exis de Odoo (incluido en el sistema de la base)", "Total contado", "Total sistema", "Diferencia total", "Valor de la diferencia", "Se puede compensar (pzs)", "Estado", "Ubicaciones (contado)", "Validado por", "Resultado de la validacion"]
    filas = []
    for f in r["filas"]:
        fila = [f["producto"], f["descripcion"], f["costo"]]
        for s_ in socs:
            v = f["por_sociedad"].get(s_); fila += [v["contado"] if v else None, v["sistema"] if v else None]
        fila += [f["exis"] or None, f["contado"], f["sistema"], f["diferencia"], f["valor"], f["compensable"], ETQ[f["estado"]], f["ubicaciones"], "", ""]
        filas.append(fila)
    return socs, cols, filas


@router.get("/conteos/{id_}/sociedades/skus.csv")
async def api_sociedades_skus_csv(id_: str, ids: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Mismo reporte en CSV (UTF-8 con BOM para que Excel respete los acentos)."""
    exige_gestor(u)
    import csv
    d = await sociedades_de(db, id_, ids_de(ids), detalle=True); _, cols, filas = tabla_skus(d)
    buf = io.StringIO(); w = csv.writer(buf); w.writerow(cols)
    for f in filas: w.writerow(["" if v is None else v for v in f])
    return {"nombre": f"{id_}_skus_por_sociedad.csv", "csv": "\ufeff" + buf.getvalue()}


@router.get("/conteos/{id_}/sociedades/skus.xlsx")
async def api_sociedades_skus_xlsx(id_: str, ids: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    from openpyxl import Workbook
    from routers.inventario_xlsx import _hoja
    d = await sociedades_de(db, id_, ids_de(ids), detalle=True); socs, cols, filas = tabla_skus(d); base = d["base"]
    wb = Workbook(); wb.remove(wb.active)
    n = len(socs); money = {3: '"$"#,##0.00', 3 + 2 * n + 5: '"$"#,##0.00'}
    _hoja(wb, "SKUs con diferencia", cols, filas, money)
    ws = wb.create_sheet("Como leerlo")
    for t in ("Un renglon por SKU con diferencia entre lo contado y el sistema.", f"{base} es lo que viene de Odoo; las demas sociedades vienen de los conteos importados (sus hojas).",
              "Total = suma de todas las sociedades: si el total cuadra, lo que falta en una sociedad sobra en otra.", "Estado: Se compensa (total sin diferencia), Compensa en parte, Falta o Sobra (sin compensacion posible).",
              "Las dos ultimas columnas son para anotar la validacion en piso."): ws.append([t])
    ws.column_dimensions["A"].width = 120
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="{id_}_skus_por_sociedad.xlsx"'})


@router.get("/consolidado/sociedades")
async def api_sociedades_cons(ids: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); lista = ids_de(ids)
    if len(lista) < 2: raise HTTPException(422, "Elige al menos 2 conteos para consolidar")
    return await sociedades_de(db, lista[0], lista)


@router.post("/conteos/{id_}/sociedad")
async def api_sociedad_conteo(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Sociedad dueña de la mercancia de este conteo (sirve para los productos que no tienen otra marcada). Vacio = la base."""
    exige_gestor(u); c = await conteo_o_404(db, id_)
    c.sociedad = txt(body.get("sociedad"))[:60] or None
    await log(db, u["email"], "SOCIEDAD_CONTEO", f"{id_} {c.sociedad or 'base'}"); await db.commit()
    return {"ok": True, "sociedad": txt(c.sociedad)}


@router.post("/conteos/{id_}/sociedades/aplicar-compensacion")
async def api_aplicar_comp(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """body: {ids?, items:[{producto, sociedad_sobrante, sociedad_faltante, cantidad?}], folio?}. Cada compensacion registra una ENTRADA en la sociedad con
    sobrante y una SALIDA en la que tiene el faltante (el mismo traspaso visto de los dos lados). No puede pasar de lo que hay por compensar."""
    exige_gestor(u); ids = _ids(id_, body.get("ids")); await conteo_o_404(db, id_)
    if id_ not in ids: raise HTTPException(422, "El conteo debe estar entre los consolidados")
    sug = {(norm_clave(x["producto"]), x["sociedad_sobrante"], x["sociedad_faltante"]): x for x in (await sociedades_de(db, id_, ids))["entre_sociedades"]["sugeridas"]}
    items = body.get("items") or []
    if not items: raise HTTPException(422, "Elige al menos una compensacion")
    folio = txt(body.get("folio"))[:60]; t0 = ahora(); n = 0
    for it in items:
        x = sug.get((norm_clave(txt(it.get("producto"))), txt(it.get("sociedad_sobrante")), txt(it.get("sociedad_faltante"))))
        if not x: raise HTTPException(409, f"«{txt(it.get('producto'))}»: esa compensacion ya no esta disponible (cambio el conteo o ya se aplico). Actualiza la pantalla.")
        try: q = float(it.get("cantidad")) if it.get("cantidad") not in (None, "") else x["cantidad"]
        except (TypeError, ValueError): q = 0
        if not q > 0 or q > x["cantidad"] + 1e-9: raise HTTPException(422, f"«{x['producto']}»: la cantidad debe estar entre 0 y {x['cantidad']:g}")
        nota = f"Compensacion entre sociedades: {x['sociedad_faltante']} → {x['sociedad_sobrante']}"
        db.add(InvTraspasoSoc(id_conteo=id_, sociedad=x["sociedad_sobrante"], tipo="entrada", producto=x["producto"], cantidad=q, folio=folio, nota=nota, creado_por=u["email"], fecha=t0))
        db.add(InvTraspasoSoc(id_conteo=id_, sociedad=x["sociedad_faltante"], tipo="salida", producto=x["producto"], cantidad=q, folio=folio, nota=nota, creado_por=u["email"], fecha=t0)); n += 1
        await log(db, u["email"], "COMPENSA_SOCIEDADES", f"{id_} {x['producto']}={q:g} {x['sociedad_faltante']}→{x['sociedad_sobrante']} {folio}")
    await db.commit()
    return {"ok": True, "aplicadas": n}


def _tabla(texto):
    out = []
    for ln in (texto or "").replace("\r", "").split("\n"):
        if not ln.strip(): continue
        p = [x.strip() for x in (ln.split("\t") if "\t" in ln else (ln.split(";") if ln.count(";") else ln.split(",")))]
        out.append(p)
    return out


@router.post("/conteos/{id_}/sociedades/asignar")
async def api_asignar_sociedad(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """body: {sociedad, productos: "clave por linea"} o {texto: "clave<TAB>sociedad"} (pegado de Excel). Marca la sociedad en «Otras unidades de negocio»."""
    exige_gestor(u); await conteo_o_404(db, id_)
    pares = []
    soc = txt(body.get("sociedad"))[:60]
    if body.get("texto"):
        for p in _tabla(body["texto"]):
            if len(p) >= 2 and p[0] and p[1]: pares.append((p[0][:60], p[1][:60]))
    elif soc:
        pares = [(x[:60], soc) for x in (txt(body.get("productos")).replace(",", "\n").split("\n")) if txt(x)]
    if not pares: raise HTTPException(422, "Indica la sociedad y las claves, o pega columnas «clave, sociedad»")
    if len(pares) > 20000: raise HTTPException(422, "Maximo 20,000 productos por vez")
    cat = {r.producto.upper(): r for r in (await db.execute(select(InvOtraUN))).scalars()}
    base = sociedad_base(); n = 0
    for k, un in pares:
        if not k or k.lower() in ("clave", "codigo", "producto", "numero de articulo"): continue
        if un.upper() == base.upper():   # asignar a la sociedad base = quitar la marca
            if k.upper() in cat: await db.delete(cat.pop(k.upper())); n += 1
            continue
        if k.upper() in cat: cat[k.upper()].unidad = un
        else:
            r = InvOtraUN(producto=k, unidad=un, creado_por=u["email"], fecha=ahora()); db.add(r); cat[k.upper()] = r
        n += 1
    await log(db, u["email"], "SOCIEDAD_ASIGNADA", f"{id_} {n} productos"); await db.commit()
    return {"ok": True, "asignados": n}


@router.post("/conteos/{id_}/traspasos")
async def api_traspaso(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """body: {sociedad, tipo: entrada|salida, producto, cantidad, folio?, nota?}"""
    exige_gestor(u); await conteo_o_404(db, id_)
    tipo = txt(body.get("tipo")).lower()
    if tipo not in ("entrada", "salida"): raise HTTPException(422, "El tipo debe ser entrada o salida")
    prod = txt(body.get("producto"))[:60]
    if not prod: raise HTTPException(422, "Indica el producto")
    try: cant = float(body.get("cantidad"))
    except (TypeError, ValueError): cant = 0
    if not cant > 0: raise HTTPException(422, "La cantidad debe ser mayor a 0")
    t = InvTraspasoSoc(id_conteo=id_, sociedad=txt(body.get("sociedad"))[:60] or sociedad_base(), tipo=tipo, producto=prod, cantidad=cant, folio=txt(body.get("folio"))[:60], nota=txt(body.get("nota"))[:250], creado_por=u["email"], fecha=ahora())
    db.add(t); await log(db, u["email"], "TRASPASO_SOCIEDAD", f"{id_} {t.sociedad} {tipo} {prod}={cant:g} {t.folio}"); await db.commit()
    return {"ok": True, "id": t.id}


@router.post("/conteos/{id_}/traspasos/{tid}/quitar")
@router.delete("/conteos/{id_}/traspasos/{tid}")
async def api_borra_traspaso(id_: str, tid: int, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    t = await db.get(InvTraspasoSoc, tid)
    if not t or t.id_conteo != id_: raise HTTPException(404, "No existe ese traspaso")
    await log(db, u["email"], "TRASPASO_SOCIEDAD_QUITADO", f"{id_} {t.sociedad} {t.tipo} {t.producto}={num(t.cantidad):g}"); await db.delete(t); await db.commit()
    return {"ok": True}


def hojas_sociedades(wb, hoja, d):
    """Agrega al libro las hojas por sociedad. hoja = la funcion _hoja del modulo xlsx. No agrega nada si solo hay una sociedad sin traspasos."""
    soc = d["sociedades"]
    if len(soc) < 2 and not d["traspasos"]: return
    MON, PCT = "#,##0.00", "0.0%"
    hoja(wb, "Sociedades resumen", ["Sociedad", "Productos", "Total inventario (costo)", "Faltantes", "Sobrantes", "Absoluto", "Variacion", "Confiabilidad", "Compensado entre ubicaciones",
                                    "Traspasos entrada", "Traspasos salida", "Sobrante ajustado", "Faltante ajustado", "Absoluto ajustado", "Variacion ajustada", "Confiabilidad ajustada", "Productos sin costo"],
         [[x["sociedad"], x["skus"], x["total_inventario"], x["faltantes"], x["sobrantes"], x["absoluto"], x["variacion"], x["confiabilidad"], x["compensado"], x["traspaso_entrada"], x["traspaso_salida"],
           x["sobrante_ajustado"], x["faltante_ajustado"], x["absoluto_ajustado"], x["variacion_ajustada"], x["confiabilidad_ajustada"], len(x["sin_costo"])] for x in soc],
         {3: MON, 4: MON, 5: MON, 6: MON, 7: PCT, 8: PCT, 9: MON, 10: MON, 11: MON, 12: MON, 13: MON, 14: MON, 15: PCT, 16: PCT})
    hoja(wb, "Compensacion por sociedad", ["Sociedad", "Tipo", "Codigo", "Descripcion", "P.U.", "Diferencia", "Importe"],
         [[x["sociedad"], "Sobrante", y["codigo"], y["descripcion"], y["pu"], y["diferencia"], y["importe"]] for x in soc for y in x["sobrantes_det"]] +
         [[x["sociedad"], "Faltante", y["codigo"], y["descripcion"], y["pu"], y["diferencia"], y["importe"]] for x in soc for y in x["faltantes_det"]], {5: MON, 7: MON})
    e = d["entre_sociedades"]["sugeridas"]
    hoja(wb, "Comp entre sociedades", ["Producto", "Descripcion", "Sociedad con sobrante", "Sociedad con faltante", "Cantidad por compensar", "Costo", "Importe"],
         [[x["producto"], x["descripcion"], x["sociedad_sobrante"], x["sociedad_faltante"], x["cantidad"], x["costo"], x["importe"]] for x in e], {6: MON, 7: MON})
    hoja(wb, "Traspasos sociedades", ["Sociedad", "Tipo", "Producto", "Cantidad", "Costo", "Importe", "Folio", "Nota", "Registro", "Fecha"],
         [[t["sociedad"], t["tipo"], t["producto"], t["cantidad"], t["costo"], t["importe"], t["folio"], t["nota"], t["creado_por"], t["fecha"]] for t in d["traspasos"]], {5: MON, 6: MON})
    hoja(wb, "No encontrados", ["Sociedad", "Codigo", "Descripcion", "Cantidad", "Ubicacion(es)"],
         [[x["sociedad"], y["codigo"], y["descripcion"], y["cantidad"], y["ubicacion"]] for x in soc for y in x["no_encontrados"]])


# ───────────────────── CONTEO EXTERNO (contado fuera del sistema: Excel de otra sociedad, etc.) ─────────────────────
def _h(x):
    return " ".join("".join(c for c in unicodedata.normalize("NFD", txt(x).lower()) if unicodedata.category(c) != "Mn").split())


COSTO_COLS = ("costo unitario", "costo promedio", "costo", "precio de costo", "costo u.", "p.u.", "precio unitario", "pu")
COLS = {"clave": ("numero de articulo", "codigo", "clave", "producto", "sku", "articulo"), "desc": ("descripcion", "descripcion del articulo"),
        "sistema": ("stock actualizado", "sistema", "stock sistema", "existencia", "stock", "en stock", "esperado"), "contado": ("total fisico", "contado", "conteo", "fisico", "cantidad contada"),
        "ubic": ("ubicacion", "ubicaciones", "primera ubicacion")}


def parsea_externo(texto, filas=None):
    filas = filas if filas is not None else _tabla(texto)
    if not filas: raise HTTPException(422, "Pega la tabla (con encabezados o en orden: clave, sistema, contado, ubicacion)")
    cab = [_h(x) for x in filas[0]]; idx = {}
    for k, nombres in COLS.items():
        for n in nombres:   # coincidencia exacta primero, despues por contenido
            if n in cab: idx[k] = cab.index(n); break
        else:
            for i, c in enumerate(cab):
                if any(n in c for n in nombres) and i not in idx.values(): idx[k] = i; break
    ci = next((cab.index(n) for n in COSTO_COLS if n in cab and cab.index(n) not in idx.values()), None)
    if ci is None:   # encabezado que contiene «costo» (p. ej. «Costo promedio») pero no es un total
        ci = next((i for i, c in enumerate(cab) if "costo" in c and not any(w in c for w in ("total", "importe", "valor")) and i not in idx.values()), None)
    if ci is not None: idx["costo"] = ci
    if "clave" in idx and "contado" in idx:
        datos = filas[1:]
        # el sistema puede venir en varias columnas (p. ej. «Stock actualizado» y «stock fisico»): se usa la primera de la lista que traiga existencia
        cands = [cab.index(n) for n in ("stock actualizado", "sistema", "stock sistema", "existencia", "en stock", "stock fisico", "stock", "esperado") if n in cab]
        def _v(x):
            try: return float(txt(x).replace(",", "").replace("$", "")) if txt(x) not in ("", "-") else 0.0
            except ValueError: return 0.0
        for ci in cands:
            if any(_v(f[ci]) > 0 for f in datos if ci < len(f)): idx["sistema"] = ci; break
    else:   # sin encabezados: clave, sistema, contado, ubicacion
        idx = {"clave": 0, "sistema": 1, "contado": 2, "ubic": 3}; datos = filas
    def num_(v):
        try: return float(txt(v).replace(",", "").replace("$", "")) if txt(v) not in ("", "-") else 0.0
        except ValueError: return None
    out, malas = {}, []
    for n, f in enumerate(datos, 2):
        g = lambda k: txt(f[idx[k]]) if k in idx and idx[k] < len(f) else ""
        k = g("clave")[:60]
        if not k: continue
        con, sis = num_(g("contado")), (num_(g("sistema")) if "sistema" in idx else 0.0)
        if con is None or sis is None: malas.append(f"fila {n}: «{k}» tiene una cantidad que no es numero"); continue
        if con == 0 and sis == 0: continue   # renglones del catalogo sin existencia ni conteo: no aportan nada
        ub = g("ubic")[:40] or "SIN UBICACION"
        o = out.setdefault((ub, k), {"producto": k, "desc": g("desc")[:250], "ubic": ub, "sistema": 0.0, "contado": 0.0, "costo": 0.0}); o["sistema"] += sis; o["contado"] += con
        cc = num_(g("costo")) if "costo" in idx else 0.0
        if cc and cc > 0: o["costo"] = cc
    if malas: raise HTTPException(422, "Revisa estas filas: " + "; ".join(malas[:5]))
    if not out: raise HTTPException(422, "No encontre productos en la tabla")
    return list(out.values()), sorted(idx, key=idx.get)


def _es_encabezado(f):
    c = [_h(x) for x in f]
    return any(x in COLS["clave"] or x == "id. lento mov." for x in c) and any(x in COLS["contado"] for x in c)


def filas_de_hoja(ws, max_filas=70000):
    """Filas de una hoja de Excel desde el encabezado (se busca en las primeras 40 filas: tu Excel trae un bloque de resumen arriba). Devuelve None si no es una hoja de conteo."""
    buf, ini = [], None
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if ini is None:
            buf.append(r)
            if _es_encabezado(r): ini = len(buf) - 1; buf = buf[ini:]
            elif i >= 40: return None
            continue
        buf.append(r)
        if len(buf) > max_filas: raise HTTPException(422, f"La hoja trae mas de {max_filas:,} renglones")
    if ini is None: return None
    return [["" if v is None else v for v in r] for r in buf if any(v is not None for v in r)]


async def _libro(archivo):
    from openpyxl import load_workbook
    import io
    datos = await archivo.read()
    if len(datos) > 40_000_000: raise HTTPException(413, "El archivo pesa mas de 40 MB")
    try: return load_workbook(io.BytesIO(datos), read_only=True, data_only=True)
    except Exception: raise HTTPException(422, "No pude abrir el archivo: debe ser un Excel (.xlsx)")


@router.post("/conteos-externos/hojas")
async def api_hojas_externo(archivo: UploadFile = File(...), u: dict = Depends(inv_user)):
    """Hojas del Excel que parecen una lista de conteo (con clave y contado), con su numero de renglones."""
    exige_gestor(u); wb = await _libro(archivo); out = []
    for ws in wb.worksheets:
        try: f = filas_de_hoja(ws)
        except HTTPException: f = None
        if f and len(f) > 1:
            try: filas, cols = parsea_externo("", f); out.append({"hoja": ws.title, "renglones": len(filas), "columnas": cols})
            except HTTPException: pass
    return {"hojas": out}


@router.post("/conteos-externos/archivo")
async def api_externo_archivo(archivo: UploadFile = File(...), hoja: str = Form(...), nombre: str = Form(...), sociedad: str = Form(""), db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); wb = await _libro(archivo)
    if hoja not in wb.sheetnames: raise HTTPException(422, f"El archivo no tiene la hoja «{hoja}»")
    f = filas_de_hoja(wb[hoja])
    if not f: raise HTTPException(422, f"La hoja «{hoja}» no tiene encabezados de conteo (numero de articulo / clave y total fisico / contado)")
    filas, cols = parsea_externo("", f)
    return await _crea_externo(db, u, nombre, sociedad, filas, cols)


@router.post("/conteos-externos")
async def api_conteo_externo(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """body: {nombre, sociedad?, texto: tabla pegada de Excel (clave, descripcion, sistema, contado, ubicacion)}. Crea un conteo CERRADO e independiente con lo ya contado
    fuera del sistema; se consolida con los demas conteos y entra al calculo por sociedad."""
    exige_gestor(u)
    filas, cols = parsea_externo(body.get("texto"))
    return await _crea_externo(db, u, body.get("nombre"), body.get("sociedad"), filas, cols)


async def guarda_costos_archivo(db, filas):
    """Costos que traen las hojas importadas: solo se usan donde Odoo no tiene costo (el de Odoo manda)."""
    nuevos = {}
    for f in filas:
        c = f.get("costo") or 0
        if c > 0: nuevos[txt(f["producto"])[:60]] = c
    if not nuevos: return 0
    cache = {r.producto: r for r in (await db.execute(select(InvCosto).where(InvCosto.producto.in_(list(nuevos))))).scalars()}
    n, t = 0, ahora()
    for k, c in nuevos.items():
        r = cache.get(k)
        if r is None: db.add(InvCosto(producto=k, costo=c, fecha=t)); n += 1
        elif num(r.costo) <= 0: r.costo = c; r.fecha = t; n += 1
    return n


@router.post("/conteos-externos/costos")
async def api_externo_costos(archivo: UploadFile = File(...), hoja: str = Form(...), db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Toma solo los costos de una hoja ya importada (para conteos externos cargados antes de que se leyeran los costos)."""
    exige_gestor(u); wb = await _libro(archivo)
    if hoja not in wb.sheetnames: raise HTTPException(422, f"El archivo no tiene la hoja «{hoja}»")
    f = filas_de_hoja(wb[hoja])
    if not f: raise HTTPException(422, f"La hoja «{hoja}» no tiene encabezados de conteo")
    filas, cols = parsea_externo("", f)
    if "costo" not in cols: raise HTTPException(422, "La hoja no trae una columna de costo (costo, costo unitario, costo promedio, P.U.)")
    n = await guarda_costos_archivo(db, filas); await log(db, u["email"], "COSTOS_ARCHIVO", f"{hoja} · {n} costos nuevos"); await db.commit()
    return {"ok": True, "costos_nuevos": n, "con_costo": sum(1 for x in filas if x.get("costo"))}

@router.post("/conteos/{id_}/sistema-archivo")
async def api_externo_sistema(id_: str, archivo: UploadFile = File(...), hoja: str = Form(...), aplicar: str = Form("false"), db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Pone la existencia del sistema (la columna de stock de la hoja) a un conteo externo ya importado y a los consolidados que lo contienen. Sin aplicar solo muestra lo que cambiaria."""
    exige_gestor(u); c = await db.get(InvConteo, id_)
    if c is None or txt(c.tipo) != "externo": raise HTTPException(404, "Solo aplica a conteos importados de otras sociedades")
    wb = await _libro(archivo)
    if hoja not in wb.sheetnames: raise HTTPException(422, f"El archivo no tiene la hoja «{hoja}»")
    f = filas_de_hoja(wb[hoja])
    if not f: raise HTTPException(422, f"La hoja «{hoja}» no tiene encabezados de conteo")
    filas, cols = parsea_externo("", f)
    if "sistema" not in cols or not any(x["sistema"] > 0 for x in filas): raise HTTPException(422, "No encontre una columna de existencia del sistema con datos (stock, stock actualizado, sistema, existencia). Columnas que si reconoci: " + ", ".join(cols))
    clave = {}
    for x in filas:
        cod = (x["ubic"] if x["ubic"] != "SIN UBICACION" else "EXTERNO")[:40]
        clave[(f"{id_}|{cod}"[:40], x["producto"])] = x
    lins = (await db.execute(select(InvConteoLinea).where(or_(InvConteoLinea.id_conteo == id_, InvConteoLinea.id_origen == id_)))).scalars().all()
    destinos = sorted({txt(l.id_conteo) for l in lins})
    cm = await costos_mapa(db); cambian, agregan, t = [], [], ahora()
    por_dest = {d: {(txt(l.codigo), txt(l.producto)): l for l in lins if txt(l.id_conteo) == d} for d in destinos}
    for d in destinos:
        for k, x in clave.items():
            l = por_dest[d].get(k); cs = cm.get(x["producto"], 0) or x.get("costo") or 0
            if l is not None:
                if abs(num(l.esperado) - x["sistema"]) > EPS:
                    if d == id_: cambian.append({"producto": x["producto"], "ubicacion": k[0], "antes": num(l.esperado), "sistema": x["sistema"], "contado": num(l.contado), "valor_dif_despues": r2((num(l.contado) - x["sistema"]) * cs)})
                    if aplicar == "true": l.esperado = x["sistema"]; l.inesperado = False
            elif x["sistema"] > EPS:
                if d == id_: agregan.append({"producto": x["producto"], "ubicacion": k[0], "sistema": x["sistema"], "valor": r2(x["sistema"] * cs)})
                if aplicar == "true":
                    db.add(InvConteoLinea(id_conteo=d, codigo=k[0], producto=x["producto"][:60], producto_desc=x["desc"][:250], esperado=x["sistema"], contado=0, inesperado=False, veces=1, contado_por=u["email"], fecha_conteo=t,
                                          origen="sistema_archivo", id_origen=(id_ if d != id_ else None)))
    if aplicar == "true":
        await log(db, u["email"], "SISTEMA_ARCHIVO", f"{id_} {hoja} · {len(cambian)} renglones con sistema, {len(agregan)} agregados · {len(destinos)} conteos"); await db.commit()
    return {"aplicado": aplicar == "true", "conteos": destinos, "cambian": len(cambian), "agregan": len(agregan), "valor_agregado": r2(sum(x["valor"] for x in agregan)), "detalle": sorted(cambian, key=lambda x: -abs(x["valor_dif_despues"]))[:50], "detalle_agregados": sorted(agregan, key=lambda x: -x["valor"])[:50]}

SAP_STOCK = ("existencia", "en stock", "stock actualizado", "stock sistema", "stock", "en existencia", "instock", "disponible", "cantidad en stock", "cantidad")


def filas_sap(ws, max_filas=200000):
    """Reporte de existencias del sistema (SAP): solo hace falta una columna de clave y una de existencia. Devuelve ({clave: [descripcion, existencia]}, columnas) o None si la hoja no lo parece."""
    ic = ie = idesc = None; out = {}
    def _v(x):
        try: return float(txt(x).replace(",", "").replace("$", "")) if txt(x) not in ("", "-") else 0.0
        except ValueError: return 0.0
    for i, r in enumerate(ws.iter_rows(values_only=True)):
        if ic is None:
            if i > 40: return None
            cab = [_h(x) for x in r]
            c1 = next((cab.index(n) for n in COLS["clave"] + ("itemcode", "codigo de articulo") if n in cab), None)
            e1 = next((cab.index(n) for n in SAP_STOCK if n in cab and cab.index(n) != c1), None)
            if c1 is not None and e1 is not None:
                ic, ie = c1, e1; idesc = next((cab.index(n) for n in COLS["desc"] if n in cab), None)
            continue
        if i > max_filas: raise HTTPException(422, f"La hoja trae mas de {max_filas:,} renglones")
        k = txt(r[ic])[:60] if ic < len(r) else ""
        if not k: continue
        o = out.setdefault(k, ["", 0.0]); o[1] += _v(r[ie]) if ie < len(r) else 0.0
        if idesc is not None and idesc < len(r) and not o[0]: o[0] = txt(r[idesc])[:250]
    return (out, ["clave", "existencia"]) if ic is not None else None


@router.post("/existencias-sap/hojas")
async def api_hojas_sap(archivo: UploadFile = File(...), u: dict = Depends(inv_user)):
    exige_gestor(u); wb = await _libro(archivo); out = []
    for ws in wb.worksheets:
        try: r = filas_sap(ws)
        except HTTPException: r = None
        if r and r[0]: out.append({"hoja": ws.title, "renglones": len(r[0]), "con_existencia": sum(1 for v in r[0].values() if v[1] > 0)})
    return {"hojas": out}


@router.post("/conteos/{id_}/sistema-sap")
async def api_externo_sistema_sap(id_: str, archivo: UploadFile = File(...), hoja: str = Form(...), aplicar: str = Form("false"), agregar_no_contados: str = Form("false"), db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """El sistema de un conteo importado sale de un reporte de existencias (SAP): por producto, existencia total. Se pone en el renglon de ese producto (si esta en varias ubicaciones, en la que mas se conto).
    Los productos con existencia que no se contaron solo se agregan si se pide (un reporte puede traer todo el catalogo de la sociedad)."""
    exige_gestor(u); c = await db.get(InvConteo, id_)
    if c is None or txt(c.tipo) != "externo": raise HTTPException(404, "Solo aplica a conteos importados de otras sociedades")
    wb = await _libro(archivo)
    if hoja not in wb.sheetnames: raise HTTPException(422, f"El archivo no tiene la hoja «{hoja}»")
    r = filas_sap(wb[hoja])
    if not r or not any(v[1] > 0 for v in r[0].values()): raise HTTPException(422, "No encontre una columna de clave y otra de existencia con datos (numero de articulo / codigo y existencia / en stock / stock)")
    sap = r[0]; ap, ag = aplicar == "true", agregar_no_contados == "true"
    lins = (await db.execute(select(InvConteoLinea).where(or_(InvConteoLinea.id_conteo == id_, InvConteoLinea.id_origen == id_)))).scalars().all()
    destinos = sorted({txt(l.id_conteo) for l in lins}); cm = await costos_mapa(db); t = ahora(); cod0 = f"{id_}|EXTERNO"[:40]
    cambian, agregan, nc = [], [], []
    for d in destinos:
        por = {}
        for l in lins:
            if txt(l.id_conteo) == d: por.setdefault(txt(l.producto), []).append(l)
        for prod, ls in por.items():
            if prod not in sap: continue
            S = sap[prod][1]; mayor = max(ls, key=lambda l: num(l.contado)); cs = cm.get(prod, 0)
            for l in ls:
                nuevo = S if l is mayor else 0.0
                if abs(num(l.esperado) - nuevo) > EPS:
                    if d == id_: cambian.append({"producto": prod, "ubicacion": txt(l.codigo), "antes": num(l.esperado), "sistema": nuevo, "contado": num(l.contado), "valor_dif_despues": r2((num(l.contado) - nuevo) * cs)})
                    if ap: l.esperado = nuevo; l.inesperado = False
        for prod, (desc, S) in sap.items():
            if prod in por or S <= EPS: continue
            cs = cm.get(prod, 0)
            if d == id_: nc.append({"producto": prod, "sistema": S, "valor": r2(S * cs)})
            if ag:
                if d == id_: agregan.append({"producto": prod, "sistema": S, "valor": r2(S * cs)})
                if ap:
                    if (await db.execute(select(InvConteoUbic).where(InvConteoUbic.id_conteo == d, InvConteoUbic.codigo == cod0))).scalar_one_or_none() is None:
                        db.add(InvConteoUbic(id_conteo=d, codigo=cod0, bodega="Externo", zona="", estado="contada", grupo="Conteo externo", ronda=1))
                    db.add(InvConteoLinea(id_conteo=d, codigo=cod0, producto=prod, producto_desc=desc, esperado=S, contado=0, inesperado=False, veces=1, contado_por=u["email"], fecha_conteo=t, origen="sistema_sap", id_origen=(id_ if d != id_ else None)))
    if ap:
        await log(db, u["email"], "SISTEMA_SAP", f"{id_} {hoja} · {len(cambian)} renglones, {len(agregan)} agregados sin contar · {len(destinos)} conteos"); await db.commit()
    return {"aplicado": ap, "conteos": destinos, "en_reporte": len(sap), "cambian": len(cambian), "agregan": len(agregan), "valor_agregado": r2(sum(x["valor"] for x in agregan)),
            "no_contados": len(nc), "valor_no_contados": r2(sum(x["valor"] for x in nc)), "detalle": sorted(cambian, key=lambda x: -abs(x["valor_dif_despues"]))[:50]}



async def _crea_externo(db, u, nombre, sociedad, filas, cols):
    nombre = txt(nombre)[:120]
    if not nombre: raise HTTPException(422, "Ponle nombre al conteo externo")
    if len(filas) > 70000: raise HTTPException(422, "Maximo 70,000 renglones por conteo externo")
    soc = txt(sociedad)[:60] or None
    id_ = "EXT-" + uuid.uuid4().hex[:8].upper(); t = ahora()
    db.add(InvConteo(id=id_, nombre=nombre, alcance=f"Conteo externo ({soc or sociedad_base()})"[:250], ciego=False, estatus="cerrado", creado_por=u["email"], fecha=t, cerrado_por=u["email"], fecha_cierre=t, tipo="externo", sociedad=soc))
    codigos = {}
    for f in filas:
        cod = (f["ubic"] if f["ubic"] != "SIN UBICACION" else "EXTERNO")[:40]
        if cod not in codigos:
            codigos[cod] = f"{id_}|{cod}"[:40]
            db.add(InvConteoUbic(id_conteo=id_, codigo=codigos[cod], bodega="Externo", zona="", estado="contada", grupo="Conteo externo", ronda=1))
        db.add(InvConteoLinea(id_conteo=id_, codigo=codigos[cod], producto=f["producto"], producto_desc=f["desc"], esperado=f["sistema"], contado=f["contado"], inesperado=f["sistema"] == 0 and f["contado"] > 0, veces=1, contado_por=u["email"], fecha_conteo=t, origen="externo"))
    nc = await guarda_costos_archivo(db, filas)
    await log(db, u["email"], "CONTEO_EXTERNO", f"{id_} {nombre} · {len(filas)} renglones · {soc or 'sin sociedad'} · {nc} costos del archivo"); await db.commit()
    return {"ok": True, "id": id_, "renglones": len(filas), "ubicaciones": len(codigos), "columnas": cols, "costos_del_archivo": nc}
