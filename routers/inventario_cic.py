"""Conteos ciclicos: sorteo aleatorio de ubicaciones y/o productos, y conteo rapido de una sola ubicacion.
Arma el cuerpo y reutiliza crear_conteo(): el resto del flujo (captura, reconteo, reporte) es el de siempre."""
import random, secrets
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import CatalogoRefacciones, InvUbicacion, InvConteoUbic, InvConteoLinea
from services.inv_core import ahora, norm, txt
from routers.inventario import inv_user, exige_creador, crear_conteo, exist_por_codigo, es_plano, log, iso

router = APIRouter()
MAX_SKUS = 200


def _entero(v, defecto, mini, maxi):
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = defecto
    return max(mini, min(maxi, n))


def sortear(candidatos, n, semilla):
    """Muestra reproducible: con la misma semilla y los mismos candidatos sale lo mismo."""
    base = sorted(candidatos)
    return sorted(random.Random(semilla).sample(base, min(n, len(base))))


def _lista(v):
    """Acepta un texto o una lista; devuelve valores normalizados sin vacios."""
    v = v if isinstance(v, (list, tuple)) else [v]
    return [norm(x) for x in v if txt(x)]


async def claves_de_familia(db, divisiones, grupos):
    """Conjunto de codigos (normalizados de dos maneras) de los productos que pertenecen a las divisiones y/o grupos pedidos."""
    from parsers.sap_ov_refacciones import norm_codigo
    from services.inv_odoo import norm_sku
    out = set()
    for x in (await db.execute(select(CatalogoRefacciones))).scalars():
        if divisiones and norm(x.division) not in divisiones: continue
        if grupos and norm(x.grupo) not in grupos: continue
        out.add(norm_codigo(x.codigo)); out.add(norm_sku(x.codigo))
    return out


def en_familia(clave, familia):
    from parsers.sap_ov_refacciones import norm_codigo
    from services.inv_odoo import norm_sku
    return norm_codigo(clave) in familia or norm_sku(clave) in familia


@router.get("/familias")
async def api_familias(db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Divisiones y grupos del maestro de categorias, para elegirlos al sortear un ciclico."""
    exige_creador(u)
    div, grp = set(), {}
    for d, g in (await db.execute(select(CatalogoRefacciones.division, CatalogoRefacciones.grupo))).all():
        if txt(d): div.add(txt(d))
        if txt(g): grp.setdefault(txt(g), set()).add(txt(d))
    return {"divisiones": sorted(div), "grupos": [{"grupo": g, "division": " / ".join(sorted(x for x in ds if x))} for g, ds in sorted(grp.items())]}


@router.get("/ubicaciones/buscar")
async def buscar_ubicacion(q: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Autocompletar para el conteo rapido. No devuelve cantidades."""
    exige_creador(u)
    qq = norm(q)
    if len(qq) < 2:
        return []
    ex = await exist_por_codigo(db)
    out = []
    for r in (await db.execute(select(InvUbicacion))).scalars():
        c = txt(r.codigo)
        if es_plano(r) or qq not in norm(c):
            continue
        out.append({"codigo": c, "bodega": txt(r.bodega), "zona": txt(r.zona), "productos": len(ex.get(c, []))})
    return sorted(out, key=lambda x: x["codigo"])[:20]


@router.post("/conteos/rapido")
async def conteo_rapido(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_creador(u)
    codigo = txt(body.get("codigo"))
    ub = await db.get(InvUbicacion, codigo)
    if not ub or es_plano(ub):
        raise HTTPException(404, f"No existe la ubicacion {codigo or '(vacia)'}")
    nombre = txt(body.get("nombre")) or f"Conteo rapido {codigo} {iso(ahora())[:10]}"
    asignar = "" if u["nivel"] >= 3 else u["email"]
    return await crear_conteo({"nombre": nombre, "codigos": [codigo], "ciego": body.get("ciego") is not False, "_alcance": f"Ubicacion {codigo}"}, db, u, asignar)


@router.post("/conteos/aleatorio")
async def conteo_aleatorio(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_creador(u)
    n_ub = _entero(body.get("n_ubicaciones"), 0, 0, 2000)
    n_sku = _entero(body.get("n_productos"), 0, 0, MAX_SKUS)
    if not n_ub and not n_sku:
        raise HTTPException(422, "Indica cuantas ubicaciones y/o cuantos productos sortear")
    dias = _entero(body.get("dias_excluir"), 30, 0, 365)
    bodega, zona, pref = txt(body.get("bodega")), txt(body.get("zona")), txt(body.get("prefijo")).upper()
    incluir_vacias = bool(body.get("incluir_vacias"))
    divs, grps = _lista(body.get("division")), _lista(body.get("grupo"))
    familia = await claves_de_familia(db, divs, grps) if (divs or grps) else None
    if familia is not None and not familia:
        raise HTTPException(422, "La division o grupo elegido no tiene productos en el maestro de categorias")
    semilla = _entero(body.get("semilla"), secrets.randbits(31), 0, 2**31 - 1) if body.get("semilla") not in (None, "") else secrets.randbits(31)
    ex = await exist_por_codigo(db)
    corte = ahora() - timedelta(days=dias) if dias else None

    # lo contado en los ultimos N dias (en cualquier conteo) no se vuelve a sortear
    ub_recientes, sku_recientes = set(), set()
    if corte:
        ub_recientes = {txt(c) for (c,) in (await db.execute(select(InvConteoUbic.codigo).where(InvConteoUbic.fecha_conteo >= corte))).all()}
        sku_recientes = {txt(p).upper() for (p,) in (await db.execute(select(InvConteoLinea.producto).where(InvConteoLinea.fecha_conteo >= corte, InvConteoLinea.contado.isnot(None)))).all()}

    en_filtro = []
    for r in (await db.execute(select(InvUbicacion))).scalars():
        c = txt(r.codigo)
        if es_plano(r): continue
        if bodega and txt(r.bodega) != bodega: continue
        if zona and txt(r.zona) != zona: continue
        if pref and not c.upper().startswith(pref): continue
        en_filtro.append(c)

    avisos, codigos, skus = [], [], []
    if n_ub:
        cand = [c for c in en_filtro if c not in ub_recientes and (incluir_vacias or c in ex)]
        if familia is not None:   # solo ubicaciones donde hay producto de la familia elegida (se cuenta la ubicacion completa)
            cand = [c for c in cand if any(en_familia(txt(e["clave"]), familia) and e["cantidad"] > 0 for e in ex.get(c, []))]
        if not cand:
            raise HTTPException(422, f"No quedan ubicaciones por sortear: todas las del filtro se contaron en los ultimos {dias} dias (o no tienen existencia). Baja los dias de exclusion o amplia el filtro.")
        if len(cand) < n_ub: avisos.append(f"solo quedaban {len(cand)} ubicaciones sin contar en {dias} dias")
        codigos = sortear(cand, n_ub, semilla)
    if n_sku:
        pool = {}
        for c in en_filtro:
            for e in ex.get(c, []):
                if e["cantidad"] > 0 and txt(e["clave"]).upper() not in sku_recientes and (familia is None or en_familia(txt(e["clave"]), familia)):
                    pool.setdefault(txt(e["clave"]), 0); pool[txt(e["clave"])] += 1
        if not pool:
            raise HTTPException(422, f"No quedan productos por sortear: todos se contaron en los ultimos {dias} dias (o no hay existencia en el filtro).")
        if len(pool) < n_sku: avisos.append(f"solo quedaban {len(pool)} productos sin contar en {dias} dias")
        skus = sortear(pool.keys(), n_sku, semilla + 1)

    partes = [f"Aleatorio #{semilla}"]
    if codigos: partes.append(f"{len(codigos)} ubicaciones")
    if skus: partes.append(f"{len(skus)} productos")
    if body.get("division"): partes.append("division " + ", ".join(txt(x) for x in (body["division"] if isinstance(body["division"], list) else [body["division"]])))
    if body.get("grupo"): partes.append("grupo " + ", ".join(txt(x) for x in (body["grupo"] if isinstance(body["grupo"], list) else [body["grupo"]])))
    if dias: partes.append(f"sin contar en {dias} d")
    hoy = iso(ahora())[:10]
    cuerpo = {"nombre": txt(body.get("nombre")) or f"Ciclico aleatorio {hoy}", "ciego": body.get("ciego") is not False, "bodega": bodega, "zona": zona,
              "codigos": codigos, "productos": skus, "mixto": bool(codigos and skus), "_alcance": " · ".join(partes), "forzar": bool(body.get("forzar")),
              "_traza": f"semilla={semilla} dias={dias} ub={len(codigos)} sku={len(skus)}"}
    if skus and not codigos: cuerpo["solo_con_existencia"] = True
    asignar = "" if u["nivel"] >= 3 else u["email"]
    r = await crear_conteo(cuerpo, db, u, asignar)
    return {**r, "semilla": semilla, "sorteo": {"ubicaciones": codigos, "productos": skus}, "avisos": avisos}
