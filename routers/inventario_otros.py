"""Inventario: conteo de los almacenes que NO son PT. Las existencias y las ubicaciones se leen directo de Odoo (solo lectura) para el almacen elegido;
no dependen del plano de PT ni de la sincronizacion general. El conteo que resulta es un conteo normal (captura, reconteo, reportes, firmas)."""
import os
import re
import uuid
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import InvConteo, InvConteoLinea, InvConteoUbic, InvSync
from routers.inventario import inv_user, exige_gestor, log, ser_conteo, progreso
from routers.inventario_agr import almacenes_cache
from services import inv_odoo as O
from services.inv_core import MAX_UBICACIONES_CONTEO, ahora, grupo_de, txt

router = APIRouter()


def nombres_pt():
    """Nombres o codigos que identifican a PT (se excluye de este menu). INV_ALMACEN_PT=ALM-PT,ALMACEN PASO DEL TORO (separados por coma)."""
    return {x.strip().upper() for x in re.split(r"[;,|]", os.getenv("INV_ALMACEN_PT", "ALM-PT")) if x.strip()}


def es_pt(a):
    n, c = txt(a.get("nombre")).upper(), txt(a.get("codigo")).upper()
    return n in nombres_pt() or c in nombres_pt() or "PASO DEL TORO" in n


@router.get("/otros-almacenes")
async def api_otros_almacenes(refrescar: bool = False, u: dict = Depends(inv_user)):
    exige_gestor(u)
    a = await almacenes_cache(refrescar)
    lista = [x for x in a["lista"] if x["tipo"] == "almacen" and x.get("activo", True) and not es_pt(x)]
    return {"almacenes": lista, "excluidos": sorted(nombres_pt()), "aviso": "" if a["lista"] else "No se pudo leer el catalogo de almacenes de Odoo" + (f" ({a['error']})" if a["error"] else "") + "."}


def lotes_de(body):
    try: return max(1, min(20, int(body.get("lotes") or 1)))
    except (TypeError, ValueError): return 1


def _codigo_unico(cod, usados):
    c = cod[-40:] if len(cod) > 40 else cod
    base, n = c, 1
    while c in usados:
        n += 1; suf = f"~{n}"; c = base[:40 - len(suf)] + suf
    usados.add(c)
    return c


async def _armar(almacen, incluir_vacias, prefijo, generica=False, nombre_gen="", lotes=1):
    """Lee Odoo y arma {codigo: {ubicacion, lineas:[...]}} ya con codigos de a lo mucho 40 caracteres y sin repetir."""
    lista = (await almacenes_cache())["lista"]
    if lista and almacen.upper() not in {x["nombre"].upper() for x in lista} | {x["codigo"].upper() for x in lista if x["codigo"]}:
        raise HTTPException(422, f"«{almacen}» no esta en el catalogo de almacenes de Odoo")
    cand = next((x for x in lista if almacen.upper() in (x["nombre"].upper(), x["codigo"].upper())), {"nombre": almacen, "codigo": ""})
    if es_pt(cand): raise HTTPException(422, "Ese es PT: los conteos de PT se crean desde «Nuevo conteo»")
    try:
        d = await O.existencias_almacen(almacen, incluir_vacias)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except Exception as e:
        raise HTTPException(502, f"Odoo no respondio ({e.__class__.__name__}: {str(e)[:120]})")
    if generica:   # almacen sin ubicaciones propias: toda la existencia se cuenta en UNA ubicacion generica (Exis / Stock o su variante)
        filas = [f for f in d["filas"] if f["codigo"]]
        if not filas: return {}, cand["nombre"]
        gen = nombre_gen
        if not gen:
            veces = {}
            for f in filas: veces[f["ubicacion"] or f["codigo"]] = veces.get(f["ubicacion"] or f["codigo"], 0) + 1
            gen = max(veces, key=veces.get)   # la ubicacion con mas renglones (normalmente la Exis/Stock del almacen)
        gen = gen[-40:]
        ubs = {gen: {"ubicacion": gen, "lineas": {}}}
        for f in filas:
            ln = ubs[gen]["lineas"].setdefault(f["clave"][:60], {"producto": f["clave"][:60], "descripcion": f["nombre"][:250], "cantidad": 0.0})
            ln["cantidad"] += f["cantidad"]
        if lotes > 1:   # varios auditores en la misma ubicacion generica: se reparte por producto (orden de clave) en lotes parejos, cada lote es una "ubicacion" asignable
            claves = sorted(ubs[gen]["lineas"]); lotes = min(lotes, len(claves)); base, extra = divmod(len(claves), lotes); ini, nuevo = 0, {}
            for n in range(lotes):
                fin = ini + base + (1 if n < extra else 0); trozo = claves[ini:fin]; ini = fin
                cod = f"{gen[:32]} · L{n + 1}"
                nuevo[cod] = {"ubicacion": gen, "lineas": {k: ubs[gen]["lineas"][k] for k in trozo}, "rango": f"{trozo[0]} a {trozo[-1]}"}
            return nuevo, cand["nombre"]
        return ubs, cand["nombre"]
    ubs, usados, por_ubic = {}, set(), {}
    for f in d["filas"]:
        if not f["codigo"] or (prefijo and not f["codigo"].upper().startswith(prefijo)): continue
        k = por_ubic.get(f["codigo"])
        if k is None:
            k = por_ubic[f["codigo"]] = _codigo_unico(f["codigo"], usados); ubs[k] = {"ubicacion": f["ubicacion"] or f["codigo"], "lineas": {}}
        ln = ubs[k]["lineas"].setdefault(f["clave"][:60], {"producto": f["clave"][:60], "descripcion": f["nombre"][:250], "cantidad": 0.0})
        ln["cantidad"] += f["cantidad"]
    for v in d["vacias"]:
        if not v["codigo"] or (prefijo and not v["codigo"].upper().startswith(prefijo)): continue
        if v["codigo"] in por_ubic: continue
        por_ubic[v["codigo"]] = _codigo_unico(v["codigo"], usados); ubs[por_ubic[v["codigo"]]] = {"ubicacion": v["ubicacion"] or v["codigo"], "lineas": {}}
    return ubs, cand["nombre"]


@router.post("/otros-almacenes/resumen")
async def api_resumen_otro(body: dict, u: dict = Depends(inv_user)):
    exige_gestor(u)
    alm = txt(body.get("almacen"))
    if not alm: raise HTTPException(422, "Elige el almacen")
    ubs, nombre = await _armar(alm, bool(body.get("incluir_vacias")), txt(body.get("prefijo")).upper(), bool(body.get("generica")), txt(body.get("ubicacion_generica")), lotes_de(body))
    prods = {k for v in ubs.values() for k in v["lineas"]}
    return {"almacen": nombre, "ubicaciones": len(ubs), "con_existencia": sum(1 for v in ubs.values() if v["lineas"]), "productos": len(prods),
            "piezas": round(sum(l["cantidad"] for v in ubs.values() for l in v["lineas"].values()), 2), "maximo": MAX_UBICACIONES_CONTEO,
            "ejemplos": [{"codigo": k, "ubicacion": v["ubicacion"], "productos": len(v["lineas"])} for k, v in list(ubs.items())[:8]]}


@router.post("/otros-almacenes/conteo")
async def api_conteo_otro(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """body: {almacen, nombre?, ciego?, incluir_vacias?, prefijo?}"""
    exige_gestor(u)
    alm = txt(body.get("almacen"))
    if not alm: raise HTTPException(422, "Elige el almacen")
    ubs, nombre_alm = await _armar(alm, bool(body.get("incluir_vacias")), txt(body.get("prefijo")).upper(), bool(body.get("generica")), txt(body.get("ubicacion_generica")), lotes_de(body))
    if not ubs: raise HTTPException(422, "Ese almacen no tiene ubicaciones con existencia" + (" para ese filtro" if body.get("prefijo") else "") + ". Prueba con «incluir ubicaciones vacias».")
    if len(ubs) > MAX_UBICACIONES_CONTEO:
        raise HTTPException(422, f"{nombre_alm} trae {len(ubs)} ubicaciones; el maximo por conteo es {MAX_UBICACIONES_CONTEO}. Afina con un prefijo de ubicacion.")
    nombre = txt(body.get("nombre")) or f"Conteo {nombre_alm} {ahora().strftime('%d/%m/%Y')}"
    bodega = nombre_alm[:40]
    id_ = "CNT-" + uuid.uuid4().hex[:8].upper()
    alcance = f"Almacen {nombre_alm} (otro almacen)" + (f", prefijo {txt(body.get('prefijo')).upper()}" if txt(body.get("prefijo")) else "") + (", incluye ubicaciones vacias" if body.get("incluir_vacias") else "") + (", ubicacion generica" if body.get("generica") else "") + (f" en {lotes_de(body)} lotes" if body.get("generica") and lotes_de(body) > 1 else "")
    sync = (await db.execute(select(InvSync.fecha).order_by(InvSync.id.desc()).limit(1))).scalar_one_or_none()
    db.add(InvConteo(id=id_, nombre=nombre[:120], alcance=alcance[:250], ciego=body.get("ciego") is not False, estatus="abierto", creado_por=u["email"], fecha=ahora(), sync_base=sync, tipo="ubicacion", sociedad=txt(body.get("sociedad"))[:60] or None))
    for cod, v in sorted(ubs.items()):
        g = grupo_de(cod, bodega)
        if not re.match(r"^[A-Z]+\d?R\d+", cod.upper()) and "/" in v["ubicacion"]:   # sin rack en el codigo: se agrupa por la ruta de la ubicacion en Odoo
            g = (v["ubicacion"].rsplit("/", 1)[0][:60] + " · " + bodega)[:80]
        if v.get("rango"): g = f"{v['ubicacion'][:40]} · Lote {cod[-1] if cod[-2:-1] == 'L' else cod.rsplit('L', 1)[-1]} ({v['rango'][:30]})"
        db.add(InvConteoUbic(id_conteo=id_, codigo=cod, bodega=bodega, zona="", estado="pendiente", grupo=g[:80], ronda=1))
        for l in v["lineas"].values():
            db.add(InvConteoLinea(id_conteo=id_, codigo=cod, producto=l["producto"], producto_desc=l["descripcion"], esperado=l["cantidad"], contado=None, inesperado=False, veces=0))
    await log(db, u["email"], "CONTEO_CREADO", f"{id_} {nombre} ({len(ubs)} ubicaciones) · almacen {nombre_alm} leido de Odoo")
    await db.commit()
    return ser_conteo((await db.get(InvConteo, id_)), await progreso(db, id_))
