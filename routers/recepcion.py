"""Recepcion y acomodo (operacion): recibos de Odoo por acomodar -> armado de tarimas -> ubicacion sugerida ->
confirmacion con escaneo -> traspaso del supervisor. Odoo es SOLO LECTURA: el traspaso lo ejecuta el supervisor con Warehouse Transfer;
aqui solo se registra el acomodo y se detecta cuando la existencia ya aparece en la ubicacion."""
import math, re, time
from collections import defaultdict
from datetime import timedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import InvUbicacion, InvExistencia, ProdClase, CatalogoItem, AcomodoRegistro
from routers.inventario import inv_user, exige_gestor, log
from routers.acomodo import sugerir, resumen, cargar_cfg, resolver_nivel, alcance, ubs_visibles, ALTO_BASE_TARIMA_CM, TARIMAS_POR_DEFECTO, _rack_num
from services import inv_odoo
from services.inv_core import txt, num, ahora, iso

router = APIRouter()

TARIMA_LARGO_CM, TARIMA_ANCHO_CM = 120, 100     # tarima estandar
ALTO_MAX_ARMADO_CM = 150                         # altura maxima de un armado
PESO_MAX_TARIMA_KG = 1000
DIAS_GENERICA = 3                                # regla del almacen
_cache = {"t": 0, "datos": None, "error": ""}


def _n(s):
    return re.sub(r"[^A-Z0-9]", "", txt(s).upper())


def _catalogo_por_norm(items):
    return {_n(i.sku): i for i in items}


def plan_tarimas(item, cantidad, piezas_max=None):
    """Reparte `cantidad` piezas en tarimas. Si el producto tiene piezas_tarima se usa; si no, se calcula con pesos y medidas."""
    lr, an, al, pe = num(item.lr_unit), num(item.an_unit), num(item.al_unit), num(item.peso_unit)
    origen = "capturado"
    if not piezas_max:
        origen = "calculado"
        if lr and an:
            por_capa = max((TARIMA_LARGO_CM // lr) * (TARIMA_ANCHO_CM // an), (TARIMA_LARGO_CM // an) * (TARIMA_ANCHO_CM // lr), 1)
        else:
            por_capa = 1
        capas = max(1, int((ALTO_MAX_ARMADO_CM - ALTO_BASE_TARIMA_CM) // al)) if al else 1
        piezas_max = int(por_capa * capas)
        if pe:
            piezas_max = min(piezas_max, max(1, int(PESO_MAX_TARIMA_KG // pe)))
        piezas_max = max(1, piezas_max)
    else:
        por_capa = None
    if not por_capa:
        por_capa = max(1, (max((TARIMA_LARGO_CM // lr) * (TARIMA_ANCHO_CM // an), (TARIMA_LARGO_CM // an) * (TARIMA_ANCHO_CM // lr)) if lr and an else 1))
    cantidad = int(cantidad)
    n = max(1, math.ceil(cantidad / piezas_max))
    res, resto = [], cantidad
    for i in range(1, n + 1):
        p = min(piezas_max, resto); resto -= p
        capas = max(1, math.ceil(p / por_capa))
        res.append({"n": i, "total": n, "piezas": p, "capas": capas,
                    "peso_kg": round(p * pe, 1) if pe else None,
                    "alto_m": round((capas * al + ALTO_BASE_TARIMA_CM) / 100, 2) if al else None})
    return res, piezas_max, origen


async def _conciliar(db):
    """Un acomodo pendiente pasa a completado cuando Odoo (ya sincronizado) muestra el producto en la ubicacion."""
    pend = (await db.execute(select(AcomodoRegistro).where(AcomodoRegistro.estado == "pendiente"))).scalars().all()
    if not pend:
        return
    ex = defaultdict(float)
    for e in (await db.execute(select(InvExistencia).where(InvExistencia.cantidad > 0))).scalars():
        ex[(_n(e.codigo), _n(e.producto))] += num(e.cantidad)
    for r in pend:
        if ex.get((_n(r.real), _n(r.sku)), 0) > 0:
            r.estado, r.completado_en = "completado", ahora()
    await db.commit()


async def _recibos(forzar=False):
    if not forzar and _cache["datos"] is not None and time.time() - _cache["t"] < 60:
        return _cache["datos"], _cache["error"]
    if not inv_odoo.configurado():
        return [], "Odoo no esta configurado en este servidor"
    try:
        _cache["datos"], _cache["error"] = await inv_odoo.recibos_recientes(), ""
    except Exception as e:
        _cache["datos"], _cache["error"] = _cache["datos"] or [], f"No se pudieron leer los recibos de Odoo: {e}"[:300]
    _cache["t"] = time.time()
    return _cache["datos"], _cache["error"]


async def _recibos_u(db, u, forzar=False):
    """Recibos que este usuario puede ver (por sus almacenes asignados)."""
    recibos, error = await _recibos(forzar)
    esc = await alcance(db, u)
    if esc is not None:
        recibos = [r for r in recibos if r.get("almacen_id") in esc]
    return recibos, error


def _ser_reg(r):
    return {"id": r.id, "picking": r.picking, "sku": r.sku, "descripcion": r.descripcion, "clase": r.clase, "tarima_no": r.tarima_no, "tarimas_total": r.tarimas_total,
            "piezas": r.piezas, "peso_kg": r.peso_kg, "sugerida": r.sugerida, "real": r.real, "motivo": r.motivo, "estado": r.estado, "aviso": bool(r.aviso),
            "usuario": r.usuario, "creado_en": iso(r.creado_en), "completado_en": iso(r.completado_en)}


async def _contexto(db):
    items = (await db.execute(select(CatalogoItem))).scalars().all()
    clases = {r.sku: r for r in (await db.execute(select(ProdClase))).scalars()}
    regs = (await db.execute(select(AcomodoRegistro).where(AcomodoRegistro.estado != "cancelado"))).scalars().all()
    hechas = defaultdict(int)
    for r in regs:
        hechas[(r.picking, _n(r.sku))] += r.piezas or 0
    return _catalogo_por_norm(items), {_n(k): v for k, v in clases.items()}, hechas


@router.get("/recibos")
async def lista_recibos(refrescar: bool = False, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    recibos, error = await _recibos_u(db, u, refrescar)
    cat, clases, hechas = await _contexto(db)
    inicio_hoy = ahora().replace(hour=0, minute=0, second=0, microsecond=0)
    hoy = (await db.execute(select(func.count()).select_from(AcomodoRegistro).where(AcomodoRegistro.creado_en >= inicio_hoy, AcomodoRegistro.estado != "cancelado"))).scalar() or 0
    out = []
    for r in recibos:
        faltan = [l for l in r["lineas"] if hechas.get((r["picking"], _n(l["clave"])), 0) < l["cantidad"]]
        if not faltan:
            continue
        por_clase = defaultdict(int)
        for l in faltan:
            c = clases.get(_n(l["clave"]))
            por_clase[c.clase if c else "SIN CLASE"] += 1
        dias = (ahora() - r["fecha"]).days if r["fecha"] else 0
        out.append({"picking": r["picking"], "fecha": iso(r["fecha"]), "recibido_por": r["recibido_por"], "dias": dias,
                    "equipos": len(faltan), "piezas": int(sum(l["cantidad"] for l in faltan)), "clases": dict(por_clase)})
    return {"recibos": out, "acomodadas_hoy": hoy, "error": error, "dias_max": DIAS_GENERICA}


@router.get("/recibo")
async def detalle_recibo(picking: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    recibos, _ = await _recibos_u(db, u)
    r = next((x for x in recibos if x["picking"] == picking), None)
    if not r:
        raise HTTPException(404, "No encuentro ese recibo (puede que ya tenga mas de 14 dias o no tenga equipos en genérica)")
    cat, clases, hechas = await _contexto(db)
    regs = {(x.picking, _n(x.sku), x.tarima_no): x for x in (await db.execute(select(AcomodoRegistro).where(AcomodoRegistro.picking == picking, AcomodoRegistro.estado != "cancelado"))).scalars()}
    lineas = []
    for l in r["lineas"]:
        k = _n(l["clave"])
        item, c = cat.get(k), clases.get(k)
        info = {"clave": l["clave"], "nombre": l["nombre"], "cantidad": int(l["cantidad"]), "clase": c.clase if c else None,
                "en_catalogo": bool(item), "tarimas": []}
        if item:
            plan, pmax, origen = plan_tarimas(item, l["cantidad"], c.piezas_tarima if c else None)
            info["piezas_max"], info["piezas_max_origen"] = pmax, origen
            for t in plan:
                g = regs.get((picking, k, t["n"]))
                info["tarimas"].append({**t, "registro": _ser_reg(g) if g else None})
        lineas.append(info)
    return {"picking": picking, "fecha": iso(r["fecha"]), "recibido_por": r["recibido_por"], "dias": (ahora() - r["fecha"]).days if r["fecha"] else 0, "lineas": lineas}


@router.get("/tarima")
async def tarima(picking: str, sku: str, n: int = 1, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Armado de una tarima + ubicacion sugerida + mini mapa del rack."""
    det = await detalle_recibo(picking, db, u)
    l = next((x for x in det["lineas"] if _n(x["clave"]) == _n(sku)), None)
    if not l:
        raise HTTPException(404, "Ese equipo no esta en el recibo")
    if not l["en_catalogo"]:
        raise HTTPException(409, "Este equipo no esta en el catalogo de pesos y medidas; pidele al supervisor que lo cargue")
    t = next((x for x in l["tarimas"] if x["n"] == n), None)
    if not t:
        raise HTTPException(404, "Esa tarima no existe")
    cat, _, _ = await _contexto(db)
    sug = await sugerir(sku=cat[_n(sku)].sku, piezas=t["piezas"], capas=t["capas"], maximo=6, db=db, u=u)
    mapa = []
    if sug["opciones"]:
        o = sug["opciones"][0]
        alt = {x["codigo"] for x in sug["opciones"][1:]}
        cfg = await cargar_cfg(db)
        visibles = {x.codigo: x for x in await ubs_visibles(db, u)}
        visibles = set(visibles.values())
        usadas = defaultdict(int)
        for e in (await db.execute(select(InvExistencia).where(InvExistencia.cantidad > 0))).scalars():
            usadas[txt(e.codigo)] += 1
        from services.rehab_core import ocupacion_rehab
        for c_, o_ in (await ocupacion_rehab(db)).items():
            usadas[c_] += o_["esp"]
        for x in (await db.execute(select(InvUbicacion).where(InvUbicacion.bodega == o["bodega"], InvUbicacion.rack == o["rack"], InvUbicacion.lado == o["lado"]))).scalars():
            if x not in visibles:
                continue
            v = resolver_nivel(cfg, txt(x.bodega), txt(x.rack), txt(x.nivel))
            cap = (v.tarimas_max if v and v.tarimas_max else None) or (int(x.capacidad) if x.capacidad else TARIMAS_POR_DEFECTO)
            c = txt(x.codigo)
            mapa.append({"codigo": c, "tramo": txt(x.tramo), "nivel": txt(x.nivel),
                         "estado": "sugerida" if c == o["codigo"] else "alternativa" if c in alt else "ocupada" if usadas.get(c, 0) >= cap else "libre"})
        mapa.sort(key=lambda m: (m["nivel"], m["tramo"]))
    return {"recibo": det["picking"], "equipo": l["clave"], "nombre": l["nombre"], "clase": l["clase"], "cantidad": l["cantidad"], "tarima": t, "sugerencia": sug, "mapa": mapa}


@router.post("/registrar")
async def registrar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    picking, sku, n = txt(body.get("picking")), txt(body.get("sku")), int(body.get("tarima_no") or 1)
    esc = _n(body.get("escaneada"))
    if not (picking and sku and esc):
        raise HTTPException(422, "Faltan recibo, equipo o la ubicacion escaneada")
    t = await tarima(picking, sku, n, db, u)
    ub = next((x for x in await ubs_visibles(db, u) if _n(x.codigo) == esc), None)
    if not ub:
        raise HTTPException(404, "No reconozco esa ubicacion en tus almacenes. Escanea la etiqueta del piso o pidele ayuda al supervisor")
    sugerida = t["sugerencia"]["opciones"][0]["codigo"] if t["sugerencia"]["opciones"] else ""
    motivo = txt(body.get("motivo"))
    if txt(ub.codigo) != sugerida and len(motivo) < 3:
        raise HTTPException(409, "Es otra ubicacion distinta a la sugerida: indica el motivo (ocupada, dañada, indicacion del jefe de almacen)")
    if (await db.execute(select(AcomodoRegistro).where(AcomodoRegistro.picking == picking, func.upper(AcomodoRegistro.sku) == txt(t["equipo"]).upper(),
                                                       AcomodoRegistro.tarima_no == n, AcomodoRegistro.estado != "cancelado"))).first():
        raise HTTPException(409, "Esa tarima ya esta registrada")
    recibos, _ = await _recibos_u(db, u)
    rec = next((x for x in recibos if x["picking"] == picking), None)
    r = AcomodoRegistro(picking=picking, recibido_en=rec["fecha"] if rec else None, sku=txt(t["equipo"]), descripcion=txt(t["nombre"])[:200], clase=t["clase"],
                        tarima_no=n, tarimas_total=t["tarima"]["total"], piezas=t["tarima"]["piezas"], peso_kg=t["tarima"]["peso_kg"],
                        sugerida=sugerida, real=txt(ub.codigo), motivo=motivo if txt(ub.codigo) != sugerida else "", estado="pendiente",
                        usuario=u["email"], creado_en=ahora())
    db.add(r)
    await log(db, u["email"], "ACOMODO_REGISTRA", f"{picking} {r.sku} t{n} -> {r.real} (sugerida {sugerida}) {motivo}")
    await db.commit()
    return {**_ser_reg(r), "coincide": txt(ub.codigo) == sugerida}


@router.post("/registros/{rid}/avisar")
async def avisar(rid: int, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    r = await db.get(AcomodoRegistro, rid)
    if not r:
        raise HTTPException(404, "No existe ese acomodo")
    r.aviso = True
    await log(db, u["email"], "ACOMODO_AVISO", f"{r.picking} {r.sku} t{r.tarima_no}")
    await db.commit()
    return _ser_reg(r)


@router.post("/registros/{rid}/cancelar")
async def cancelar(rid: int, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    r = await db.get(AcomodoRegistro, rid)
    if not r:
        raise HTTPException(404, "No existe ese acomodo")
    if len(txt(body.get("motivo"))) < 3:
        raise HTTPException(422, "Indica el motivo")
    r.estado = "cancelado"
    await log(db, u["email"], "ACOMODO_CANCELA", f"{r.picking} {r.sku} t{r.tarima_no}: {txt(body.get('motivo'))}")
    await db.commit()
    return _ser_reg(r)


@router.get("/tablero")
async def tablero(db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    await _conciliar(db)
    recibos, error = await _recibos_u(db, u)
    vis = await ubs_visibles(db, u)
    todas_ub = (await db.execute(select(InvUbicacion))).scalars().all()
    cods_vis = {txt(x.codigo) for x in vis}
    restringido = await alcance(db, u) is not None
    cat, clases, hechas = await _contexto(db)
    pend, viejos = 0, 0
    for r in recibos:
        if any(hechas.get((r["picking"], _n(l["clave"])), 0) < l["cantidad"] for l in r["lineas"]):
            pend += 1
            if r["fecha"] and (ahora() - r["fecha"]).days > DIAS_GENERICA:
                viejos += 1
    sem = ahora() - timedelta(days=7)
    reg7 = [r for r in (await db.execute(select(AcomodoRegistro).where(AcomodoRegistro.creado_en >= sem, AcomodoRegistro.estado != "cancelado"))).scalars() if not restringido or txt(r.real) in cods_vis]
    sigue = round(100 * sum(1 for r in reg7 if r.real == r.sugerida) / len(reg7)) if reg7 else None
    horas = [(r.completado_en - r.recibido_en).total_seconds() / 3600 for r in reg7 if r.estado == "completado" and r.completado_en and r.recibido_en]
    cfg = await cargar_cfg(db)
    usadas = defaultdict(int)
    for e in (await db.execute(select(InvExistencia).where(InvExistencia.cantidad > 0))).scalars():
        usadas[txt(e.codigo)] += 1
    from services.rehab_core import ocupacion_rehab
    for c_, o_ in (await ocupacion_rehab(db)).items():
        usadas[c_] += o_["esp"]
    zonas, plano = defaultdict(lambda: [0, 0]), set()
    for x in vis:
        plano.add(txt(x.codigo))
        if not txt(x.bodega) or (txt(x.tipo) and txt(x.tipo) != "rack"):
            continue
        v = resolver_nivel(cfg, txt(x.bodega), txt(x.rack), txt(x.nivel))
        cap = (v.tarimas_max if v and v.tarimas_max else None) or (int(x.capacidad) if x.capacidad else TARIMAS_POR_DEFECTO)
        z = txt(x.zona).upper() or "SIN ZONA"
        zonas[z][0] += cap
        zonas[z][1] += min(cap, usadas.get(txt(x.codigo), 0))
    zl = [{"zona": z, "posiciones": t, "ocupadas": o, "libres": t - o, "pct": round(100 * o / t) if t else 0} for z, (t, o) in sorted(zonas.items())]
    res = await resumen(db, u)
    sin_pt = len([k for k, i in cat.items() if not (clases.get(k) and clases[k].piezas_tarima)])
    fuera = len({txt(e) for (e,) in (await db.execute(select(InvExistencia.codigo).distinct())).all() if txt(e) and txt(e) not in {txt(x.codigo) for x in todas_ub}})
    rec = [r for r in (await db.execute(select(AcomodoRegistro).where(AcomodoRegistro.estado != "cancelado").order_by(AcomodoRegistro.creado_en.desc()).limit(200))).scalars() if not restringido or txt(r.real) in cods_vis][:25]
    return {"odoo_error": error, "generica_configurada": bool(__import__("os").getenv("ACOMODO_GENERICA")),
            "kpi": {"por_acomodar": pend, "mas_de_3_dias": viejos, "siguieron_sugerencia_pct": sigue, "horas_a_ubicado": round(sum(horas) / len(horas), 1) if horas else None, "acomodos_semana": len(reg7)},
            "zonas": zl,
            "faltan": {"sin_clase": res["sin_clase"], "sin_medidas": res["sin_medidas"], "sin_piezas_tarima": sin_pt, "ubicaciones_fuera_del_plano": fuera, "niveles_sin_altura": res["niveles_sin_altura"]},
            "recientes": [_ser_reg(r) for r in rec]}
