"""Recepcion y acomodo de maquinaria: medidas de racks (editables), clase del producto (ORO/PLATA/BRONCE)
y sugerencia de ubicacion. Reutiliza el catalogo de pesos y medidas de Embarques. Odoo NUNCA se modifica."""
import csv, io
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import UsuarioAlmacen, InvUbicacion, InvExistencia, InvNivelRack, ProdClase, CatalogoItem
from routers.inventario import inv_user, exige_gestor, log
from services.inv_core import txt, num, ahora, iso

router = APIRouter()
CLASES = ("ORO", "PLATA", "BRONCE")
ALTO_BASE_TARIMA_CM = 15      # altura de la tarima de madera
PESADO_KG = 500               # desde aqui se prefiere el nivel 1
TARIMAS_POR_DEFECTO = 2


def _rack_num(r):
    d = "".join(c for c in txt(r) if c.isdigit())
    return int(d) if d else 9999


def resolver_nivel(cfg: dict, bodega, rack, nivel):
    """Medida vigente de un nivel: exacto > rack '*' > nivel '*' > bodega completa."""
    for k in ((bodega, rack, nivel), (bodega, "*", nivel), (bodega, rack, "*"), (bodega, "*", "*")):
        if k in cfg:
            return cfg[k]
    return None


def capacidad(x, v):
    """Tarimas que caben en una ubicacion: medida del nivel > capacidad de la ubicacion > valor por defecto."""
    return (v.tarimas_max if v and v.tarimas_max else None) or (int(x.capacidad) if x.capacidad else TARIMAS_POR_DEFECTO)


async def ocupadas_por_ubicacion(db, con_rehab=True):
    """{codigo: espacios usados} = lineas con existencia (Odoo, una linea = una tarima) + equipos rehabilitados ya ubicados.
    Cuenta en SQL: no trae las existencias a memoria."""
    from services.rehab_core import ocupacion_rehab
    ocupadas = defaultdict(int)
    for cod, n in (await db.execute(select(InvExistencia.codigo, func.count()).where(InvExistencia.cantidad > 0).group_by(InvExistencia.codigo))).all():
        ocupadas[txt(cod)] += n
    if con_rehab:
        for c, o in (await ocupacion_rehab(db)).items():
            ocupadas[c] += o["esp"]
    return ocupadas


async def cargar_cfg(db):
    return {(txt(r.bodega), txt(r.rack), txt(r.nivel)): r for r in (await db.execute(select(InvNivelRack))).scalars()}


def _leer_csv(archivo_bytes):
    t = archivo_bytes.decode("utf-8-sig", errors="replace")
    sep = ";" if t.split("\n", 1)[0].count(";") > t.split("\n", 1)[0].count(",") else ","
    rd = csv.DictReader(io.StringIO(t), delimiter=sep)
    return [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in rd]


def _num_o_none(v):
    v = txt(v).replace(",", ".")
    try:
        return float(v) if v != "" else None
    except ValueError:
        raise HTTPException(422, f"Valor no numerico: {v}")


# ───────────────────────── Medidas de racks ─────────────────────────
def _ser_nivel(r):
    return {"bodega": txt(r.bodega), "rack": txt(r.rack), "nivel": txt(r.nivel), "alto_libre_cm": r.alto_libre_cm,
            "carga_max_kg": r.carga_max_kg, "tarimas_max": r.tarimas_max, "por": txt(r.actualizado_por), "fecha": iso(r.actualizado_en)}


_alm = {"t": 0}


async def alcance(db, u):
    """Ids de almacen (Odoo) que el usuario puede ver. None = todos (admin, o sin almacenes asignados: misma regla que Embarques)."""
    if u.get("rol") == "admin":
        return None
    ids = {i for (i,) in (await db.execute(select(UsuarioAlmacen.odoo_warehouse_id).where(UsuarioAlmacen.usuario == u["sub"]))).all()}
    return ids or None


async def asegurar_almacenes(db):
    """Completa el almacen de cada ubicacion leyendo Odoo (solo lectura), como maximo cada 10 min."""
    import time
    from services import inv_odoo
    if time.time() - _alm["t"] < 600 or not inv_odoo.configurado():
        return
    sin = [x for x in (await db.execute(select(InvUbicacion))).scalars() if x.almacen_id is None]
    if not sin:
        return
    _alm["t"] = time.time()
    try:
        mapa = await inv_odoo.almacen_por_codigo([x.codigo for x in sin])
    except Exception:
        return
    for x in sin:
        if x.codigo in mapa:
            x.almacen_id, x.almacen = mapa[x.codigo]
    await db.commit()


async def ubs_visibles(db, u):
    """Ubicaciones del plano que este usuario puede ver. Con almacenes asignados, lo que no se sabe de que almacen es NO se muestra."""
    esc = await alcance(db, u)
    if esc is not None:
        await asegurar_almacenes(db)
    todas = (await db.execute(select(InvUbicacion))).scalars().all()
    return todas if esc is None else [x for x in todas if x.almacen_id in esc]


@router.get("/alcance")
async def ver_alcance(db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    esc = await alcance(db, u)
    if esc is None:
        return {"restringido": False, "almacenes": []}
    nombres = [n or c for (n, c) in (await db.execute(select(UsuarioAlmacen.nombre, UsuarioAlmacen.codigo).where(UsuarioAlmacen.usuario == u["sub"]))).all()]
    return {"restringido": True, "almacenes": nombres}


@router.get("/niveles")
async def listar_niveles(db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Reglas capturadas + los niveles del plano con la medida que les aplica hoy (para ver cuales faltan)."""
    cfg = await cargar_cfg(db)
    vistos = {}
    for ub in await ubs_visibles(db, u):
        if not txt(ub.bodega) or (txt(ub.tipo) and txt(ub.tipo) != "rack"):
            continue
        vistos[(txt(ub.bodega), txt(ub.rack), txt(ub.nivel))] = vistos.get((txt(ub.bodega), txt(ub.rack), txt(ub.nivel)), 0) + 1
    plano = []
    for (b, r, n), cuantas in sorted(vistos.items(), key=lambda x: (x[0][0], _rack_num(x[0][1]), x[0][2])):
        v = resolver_nivel(cfg, b, r, n)
        plano.append({"bodega": b, "rack": r, "nivel": n, "ubicaciones": cuantas,
                      "alto_libre_cm": v.alto_libre_cm if v else None, "carga_max_kg": v.carga_max_kg if v else None,
                      "tarimas_max": (v.tarimas_max if v and v.tarimas_max else TARIMAS_POR_DEFECTO), "con_medida": bool(v and v.alto_libre_cm)})
    return {"reglas": [_ser_nivel(r) for r in cfg.values()], "plano": plano,
            "sin_altura": sum(1 for x in plano if not x["con_medida"])}


@router.put("/niveles")
async def guardar_nivel(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    b, r, n = txt(body.get("bodega")), txt(body.get("rack")) or "*", txt(body.get("nivel")) or "*"
    if not b:
        raise HTTPException(422, "Indica la bodega")
    alto, carga = _num_o_none(body.get("alto_libre_cm")), _num_o_none(body.get("carga_max_kg"))
    tar = _num_o_none(body.get("tarimas_max"))
    for nombre, v, tope in (("alto", alto, 1000), ("carga", carga, 20000), ("tarimas", tar, 6)):
        if v is not None and not (0 < v <= tope):
            raise HTTPException(422, f"El valor de {nombre} debe estar entre 0 y {tope}")
    fila = (await db.execute(select(InvNivelRack).where(InvNivelRack.bodega == b, InvNivelRack.rack == r, InvNivelRack.nivel == n))).scalar_one_or_none()
    antes = _ser_nivel(fila) if fila else None
    if not fila:
        fila = InvNivelRack(bodega=b, rack=r, nivel=n); db.add(fila)
    fila.alto_libre_cm, fila.carga_max_kg = alto, carga
    fila.tarimas_max = int(tar) if tar else None
    fila.actualizado_por, fila.actualizado_en = u["email"], ahora()
    await log(db, u["email"], "NIVEL_RACK", f"{b}/{r}/{n} alto={alto} carga={carga} tarimas={tar} antes={antes}")
    await db.commit()
    return _ser_nivel(fila)


@router.delete("/niveles")
async def quitar_nivel(bodega: str, rack: str = "*", nivel: str = "*", db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    fila = (await db.execute(select(InvNivelRack).where(InvNivelRack.bodega == bodega, InvNivelRack.rack == rack, InvNivelRack.nivel == nivel))).scalar_one_or_none()
    if not fila:
        raise HTTPException(404, "Esa regla no existe")
    await db.delete(fila)
    await log(db, u["email"], "NIVEL_RACK_BORRA", f"{bodega}/{rack}/{nivel}")
    await db.commit()
    return {"ok": True}


@router.post("/niveles/importar")
async def importar_niveles(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """CSV: bodega, rack, nivel, alto_libre_cm, carga_max_kg, tarimas_max (rack y nivel pueden ir vacios o *)."""
    exige_gestor(u)
    filas = _leer_csv(await archivo.read())
    if not filas or "bodega" not in filas[0]:
        raise HTTPException(422, "El archivo debe tener la columna bodega (y alto_libre_cm, carga_max_kg, tarimas_max)")
    cfg = await cargar_cfg(db)
    n = 0
    for f in filas:
        b = txt(f.get("bodega"))
        if not b:
            continue
        r, nv = txt(f.get("rack")) or "*", txt(f.get("nivel")) or "*"
        fila = cfg.get((b, r, nv)) or InvNivelRack(bodega=b, rack=r, nivel=nv)
        if (b, r, nv) not in cfg:
            db.add(fila); cfg[(b, r, nv)] = fila
        fila.alto_libre_cm = _num_o_none(f.get("alto_libre_cm"))
        fila.carga_max_kg = _num_o_none(f.get("carga_max_kg"))
        t = _num_o_none(f.get("tarimas_max"))
        fila.tarimas_max = int(t) if t else None
        fila.actualizado_por, fila.actualizado_en = u["email"], ahora()
        n += 1
    await log(db, u["email"], "NIVEL_RACK_IMPORTA", f"{n} reglas")
    await db.commit()
    return {"reglas": n}


# ───────────────────────── Clase del producto ─────────────────────────
def _norm_clase(v):
    c = txt(v).upper().replace("Á", "A")
    return c if c in CLASES else ""


@router.post("/clases/importar")
async def importar_clases(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """CSV: sku, clase (ORO|PLATA|BRONCE) y opcionales rotacion y piezas_tarima (maximo por tarima). Reemplaza la clase de los SKU que vengan."""
    exige_gestor(u)
    filas = _leer_csv(await archivo.read())
    if not filas or "sku" not in filas[0] or "clase" not in filas[0]:
        raise HTTPException(422, "El archivo debe tener las columnas sku y clase")
    previos = {r.sku: r for r in (await db.execute(select(ProdClase))).scalars()}
    ok, rechazadas = 0, []
    for i, f in enumerate(filas, start=2):
        sku, c = txt(f.get("sku")).upper(), _norm_clase(f.get("clase"))
        if not sku:
            continue
        if not c:
            rechazadas.append({"fila": i, "sku": sku, "motivo": f"Clase no valida: {txt(f.get('clase'))}"}); continue
        r = previos.get(sku) or ProdClase(sku=sku)
        if sku not in previos:
            db.add(r); previos[sku] = r
        r.clase, r.rotacion = c, _num_o_none(f.get("rotacion"))
        pt = _num_o_none(f.get("piezas_tarima"))
        if pt is not None and 0 < pt <= 500:
            r.piezas_tarima = int(pt)
        r.actualizado_por, r.actualizado_en = u["email"], ahora()
        ok += 1
    await log(db, u["email"], "CLASES_IMPORTA", f"{ok} ok, {len(rechazadas)} rechazadas")
    await db.commit()
    return {"importadas": ok, "rechazadas": rechazadas[:50], "total_rechazadas": len(rechazadas)}


@router.put("/clases/{sku}")
async def poner_clase(sku: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u)
    c = _norm_clase(body.get("clase"))
    if not c:
        raise HTTPException(422, "La clase debe ser ORO, PLATA o BRONCE")
    sku = sku.strip().upper()
    r = await db.get(ProdClase, sku) or ProdClase(sku=sku)
    db.add(r)
    r.clase, r.rotacion, r.actualizado_por, r.actualizado_en = c, _num_o_none(body.get("rotacion")), u["email"], ahora()
    await log(db, u["email"], "CLASE_PRODUCTO", f"{sku}={c}")
    await db.commit()
    return {"sku": sku, "clase": c}


@router.get("/resumen")
async def resumen(db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Que datos faltan para que la sugerencia funcione bien."""
    cat = (await db.execute(select(CatalogoItem.sku, CatalogoItem.peso_unit, CatalogoItem.al_unit, CatalogoItem.lr_unit, CatalogoItem.an_unit))).all()
    clases = {r for (r,) in (await db.execute(select(ProdClase.sku))).all()}
    existentes = {txt(p).upper() for (p,) in (await db.execute(select(InvExistencia.producto).distinct())).all()}
    cat_set = {c[0].upper() for c in cat}
    sin_medidas = [c[0] for c in cat if not (c[1] and c[2] and c[3] and c[4])]
    por_clase = {c: n for c, n in (await db.execute(select(ProdClase.clase, func.count()).group_by(ProdClase.clase))).all()}
    niv = await listar_niveles(db, u)
    return {"productos_catalogo": len(cat), "con_clase": len(clases), "por_clase": por_clase,
            "sin_clase": len([c for c in cat_set if c not in clases]),
            "existencias_sin_clase": sorted(p for p in existentes if p not in clases)[:50],
            "existencias_fuera_de_catalogo": sorted(p for p in existentes if p not in cat_set)[:50],
            "sin_medidas": len(sin_medidas), "niveles_sin_altura": niv["sin_altura"], "niveles_total": len(niv["plano"])}


# ───────────────────────── Sugerencia ─────────────────────────
@router.get("/sugerir")
async def sugerir(sku: str, piezas: int = 1, capas: int = 1, maximo: int = 5, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Mejores ubicaciones para una tarima de `piezas` del producto, apiladas en `capas`.
    Usa clase (zona), altura y carga del nivel, espacio libre y cercania con el mismo producto."""
    sku = sku.strip().upper()
    item = await db.get(CatalogoItem, sku)
    if not item:
        raise HTTPException(404, "Ese producto no esta en el catalogo de pesos y medidas")
    piezas, capas = max(1, piezas), max(1, capas)
    clase = (await db.get(ProdClase, sku))
    clase = clase.clase if clase else None
    avisos = []
    alto_req = (num(item.al_unit) * capas + ALTO_BASE_TARIMA_CM) if num(item.al_unit) else None
    peso_req = num(item.peso_unit) * piezas if num(item.peso_unit) else None
    if alto_req is None: avisos.append("El producto no tiene alto en el catalogo: no se valida la altura del nivel")
    if peso_req is None: avisos.append("El producto no tiene peso en el catalogo: no se valida la carga del nivel")
    if not clase: avisos.append("El producto no tiene clase ORO, PLATA o BRONCE: se sugiere en cualquier zona")
    cfg = await cargar_cfg(db)
    ocupadas = await ocupadas_por_ubicacion(db)
    mismo, mismo_rack = {txt(c) for (c,) in (await db.execute(select(InvExistencia.codigo).where(InvExistencia.cantidad > 0, func.upper(InvExistencia.producto) == sku).distinct())).all()}, set()
    ubs = [x for x in await ubs_visibles(db, u) if txt(x.bodega) and (not txt(x.tipo) or txt(x.tipo) == "rack")]
    for x in ubs:
        if txt(x.codigo) in mismo:
            mismo_rack.add((txt(x.bodega), txt(x.rack)))
    pesado = (peso_req or 0) >= PESADO_KG or (alto_req or 0) >= 120
    opciones, descartadas = [], defaultdict(int)
    for x in ubs:
        cod, b, r, n, z = txt(x.codigo), txt(x.bodega), txt(x.rack), txt(x.nivel), txt(x.zona).upper()
        v = resolver_nivel(cfg, b, r, n)
        cap = capacidad(x, v)
        libres = cap - ocupadas.get(cod, 0)
        if libres <= 0:
            descartadas["sin espacio"] += 1; continue
        if alto_req is not None and v and v.alto_libre_cm and alto_req > v.alto_libre_cm:
            descartadas["no cabe por altura"] += 1; continue
        if peso_req is not None and v and v.carga_max_kg and peso_req > v.carga_max_kg:
            descartadas["excede la carga"] += 1; continue
        razones, pts = [], 0
        if clase and z == clase:
            pts += 100; razones.append(f"Zona {clase}")
        elif clase:
            pts += 30; razones.append(f"Zona {z or 'sin zona'} (la clase es {clase})")
        if cod in mismo:
            pts += 20; razones.append("Ya hay este producto aqui")
        elif (b, r) in mismo_rack:
            pts += 10; razones.append("Mismo rack que este producto")
        if pesado and n == "1":
            pts += 15; razones.append("Nivel 1 por peso o volumen")
        elif not pesado and n != "1":
            pts += 3
        if libres < cap:
            pts += 4; razones.append("Completa una ubicacion usada")
        if alto_req is not None and v and v.alto_libre_cm:
            holgura = v.alto_libre_cm - alto_req
            pts -= min(15, holgura / 10)
            razones.append(f"Holgura de altura {round(holgura)} cm")
        elif alto_req is not None:
            pts -= 10; razones.append("Nivel sin altura capturada")
        opciones.append({"codigo": cod, "bodega": b, "rack": r, "lado": txt(x.lado), "tramo": txt(x.tramo), "nivel": n, "zona": z,
                         "libres": libres, "razones": razones, "puntaje": round(pts, 1), "_r": _rack_num(r)})
    opciones.sort(key=lambda o: (-o["puntaje"], o["_r"], o["codigo"]))
    for o in opciones:
        o.pop("_r")
    return {"sku": sku, "descripcion": txt(item.descripcion), "clase": clase,
            "requisitos": {"alto_cm": alto_req, "peso_kg": peso_req, "piezas": piezas, "capas": capas},
            "avisos": avisos, "opciones": opciones[:max(1, min(maximo, 20))], "candidatas": len(opciones), "descartadas": dict(descartadas)}
