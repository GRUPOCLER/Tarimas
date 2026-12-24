"""Inventario: agregar al conteo productos que no se contaron al inicio, como incidencia (ubicacion + lista de productos).
Lo puede hacer cualquier auditor del conteo. Cada producto queda como incidencia y como renglon del conteo, con huella en el historial.
Tambien registra productos de un almacen VIRTUAL de Odoo que estan fisicamente en PT (apartados para despachar): cuentan en el conteo y quedan
identificados con el almacen de Odoo al que pertenecen. El catalogo de almacenes se lee de Odoo (solo lectura)."""
import time
import uuid
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import InvConteoLinea, InvIncidencia
from routers.inventario import inv_user, exige, exige_gestor, conteo_o_404, ubic_conteo, lineas_de, claves_conocidas, valida_captura_previa, log, costos_mapa, ser_inc, incidencias_de
from services import inv_odoo as O
from services.inv_core import ahora, norm_clave, num, txt

router = APIRouter()
MAX_ITEMS = 60
ETQ_VAL = {"ok": "Hay existencia en Odoo", "parcial": "Existencia parcial en Odoo", "sin_existencia": "Sin existencia en Odoo", "no_en_odoo": "Producto no existe en Odoo", "sin_validar": "Sin validar"}


def estado_validacion(info, cant):
    """info: {"existe", "cantidad", "reservado"} o None. Compara lo reportado contra la existencia del almacen virtual en Odoo."""
    if info is None: return "sin_validar"
    if not info["existe"]: return "no_en_odoo"
    if info["cantidad"] <= 1e-9: return "sin_existencia"
    return "ok" if info["cantidad"] + 1e-9 >= cant else "parcial"


async def valida_en_odoo(alm, items):
    """{CLAVE: info} o None si Odoo no responde (no bloquea el registro)."""
    try: return await O.existencia_en_almacen(alm, [it["producto"] for it in items])
    except Exception: return None
_alm = {"t": 0, "lista": [], "error": ""}


async def almacenes_cache(forzar=False):
    """Catalogo de almacenes de Odoo, en cache 10 min (30 s si fallo). Si Odoo no responde devuelve lo ultimo que se supo y el error."""
    espera = 30 if _alm["error"] else 600
    if forzar or time.time() - _alm["t"] > espera:
        try:
            _alm["lista"] = await O.catalogo_almacenes(); _alm["error"] = ""
        except Exception as e:
            _alm["error"] = (str(e) or e.__class__.__name__)[:200]
        _alm["t"] = time.time()
    return _alm


async def locales(db):
    """Almacenes que ya conoce el sistema por las ubicaciones sincronizadas (respaldo si Odoo no responde)."""
    from models.models import InvUbicacion
    filas = (await db.execute(select(InvUbicacion.almacen).distinct())).all()
    return [{"nombre": txt(a), "codigo": "", "tipo": "local", "id": None, "activo": True} for (a,) in filas if txt(a)]


@router.get("/almacenes-odoo")
async def api_almacenes(refrescar: bool = False, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige(u, 2)
    a = await almacenes_cache(refrescar)
    lista = a["lista"] or await locales(db)
    fuente = "odoo" if a["lista"] else ("local" if lista else "sin_datos")
    aviso = ""
    if not a["lista"]: aviso = ("No se pudo leer el catalogo de almacenes de Odoo" + (f" ({a['error']})" if a["error"] else "") + ". " + ("Se muestran los almacenes conocidos por las ubicaciones sincronizadas." if lista else "Escribe el nombre del almacen."))
    return {"almacenes": lista, "fuente": fuente, "aviso": aviso}


@router.post("/conteos/{id_}/incidencias/agregar-productos")
async def api_agregar_productos(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """body: {codigo, productos: [{producto, cantidad, descripcion?}], detalle?, confirmar?}"""
    exige(u, 2)
    c = await conteo_o_404(db, id_)
    if c.estatus == "cerrado": raise HTTPException(409, "El conteo esta cerrado")
    if c.estatus == "pausado": raise HTTPException(409, "El conteo esta en PAUSA. Un gestor debe reanudarlo para agregar productos.")
    tipo = txt(body.get("tipo")) or "productos_agregados"
    if tipo not in ("productos_agregados", "virtual_fisico"): raise HTTPException(422, "Tipo no valido")
    virtual = tipo == "virtual_fisico"; alm = txt(body.get("almacen_virtual"))[:120]
    if virtual:
        if not alm: raise HTTPException(422, "Elige el almacen de Odoo al que pertenece el producto")
        lista = (await almacenes_cache())["lista"]
        if lista and alm.upper() not in {x["nombre"].upper() for x in lista} | {x["codigo"].upper() for x in lista if x["codigo"]}:
            raise HTTPException(422, f"«{alm}» no esta en el catalogo de almacenes de Odoo")
    cod = txt(body.get("codigo")).upper()
    if not cod: raise HTTPException(422, "Indica la ubicacion")
    ub = await ubic_conteo(db, id_, cod)
    if ub.estado == "pendiente":
        raise HTTPException(409, f"La ubicacion {cod} aun no se cuenta: incluye esos productos en su captura normal.")
    if ub.estado == "reconteo":
        raise HTTPException(409, f"La ubicacion {cod} esta en reconteo: incluye esos productos al capturar el reconteo.")
    crudo = body.get("productos") or []
    if not isinstance(crudo, list) or not crudo: raise HTTPException(422, "Agrega al menos un producto")
    if len(crudo) > MAX_ITEMS: raise HTTPException(422, f"Maximo {MAX_ITEMS} productos por vez")
    items = {}   # clave en mayusculas -> {producto, cantidad, descripcion}
    for x in crudo:
        prod = txt(x.get("producto") if isinstance(x, dict) else "")[:60]
        try: cant = float(x.get("cantidad"))
        except (TypeError, ValueError, AttributeError): cant = 0
        if not prod: raise HTTPException(422, "Falta la clave o numero de parte de un producto")
        if not cant > 0: raise HTTPException(422, f"La cantidad de «{prod}» debe ser un numero mayor a 0")
        k = prod.upper()
        ya = bool(virtual and x.get("ya_contado"))
        if k in items: items[k]["cantidad"] += cant; items[k]["ya_contado"] = items[k]["ya_contado"] and ya
        else: items[k] = {"producto": prod, "cantidad": cant, "descripcion": txt(x.get("descripcion"))[:250], "ya_contado": ya}
    cache = await claves_conocidas(db)
    items = {txt(cache.get(norm_clave(it["producto"]), it["producto"])).upper(): {**it, "producto": txt(cache.get(norm_clave(it["producto"]), it["producto"]))} for it in items.values()}
    lineas = {txt(l.producto).upper(): l for l in await lineas_de(db, id_) if l.codigo == ub.codigo}
    for k, it in items.items():   # "ya estaba contado": solo se marca, no se suma; debe existir y alcanzar
        if it["ya_contado"]:
            ln = lineas.get(k)
            if ln is None or ln.contado is None: raise HTTPException(422, f"«{it['producto']}» no tiene cuenta en {cod}: quita «ya estaba contado» para agregarlo")
            if it["cantidad"] > ln.contado + 1e-9: raise HTTPException(422, f"«{it['producto']}»: marcas {it['cantidad']:g} pero en {cod} se contaron {num(ln.contado):g}")
    if not body.get("confirmar"):
        ya = [f"«{it['producto']}» ya tiene {num(lineas[k].contado):g} contadas en {cod}; se sumarian {it['cantidad']:g} mas" for k, it in items.items() if k in lineas and lineas[k].contado is not None and not it["ya_contado"]]
        if ya: raise HTTPException(409, "CONFIRMAR:" + "\n".join(ya) + "\n\n¿Guardar tal cual?")
        nuevos = {it["producto"]: {"contado": it["cantidad"]} for k, it in items.items() if k not in lineas and not it["ya_contado"]}
        if nuevos:
            valida_captura_previa(body, nuevos, {}, lambda: cache)
    val = await valida_en_odoo(alm, items.values()) if virtual else None
    if virtual and val is not None and not body.get("confirmar"):
        mal = []
        for k, it in items.items():
            e = estado_validacion(val.get(k), it["cantidad"]); inf = val.get(k) or {}
            if e == "no_en_odoo": mal.append(f"«{it['producto']}» no existe en Odoo (revisa la clave)")
            elif e == "sin_existencia": mal.append(f"«{it['producto']}»: Odoo no tiene existencia en {alm}")
            elif e == "parcial": mal.append(f"«{it['producto']}»: Odoo tiene {inf['cantidad']:g} en {alm} y estas registrando {it['cantidad']:g}")
        if mal: raise HTTPException(409, "CONFIRMAR:" + "\n".join(mal) + "\n\n¿Registrar tal cual?")
    t = ahora(); inc_ids, resumen = [], []
    nota = txt(body.get("detalle"))[:600]
    for k, it in items.items():
        l = lineas.get(k)
        if it["ya_contado"]:
            texto = f"Ya estaba contado en {cod} ({num(l.contado):g} pzs): se identifican {it['cantidad']:g} como del almacen {alm}"
        elif l is not None:
            antes = num(l.contado)
            l.contado = (l.contado or 0) + it["cantidad"]; l.veces = (l.veces or 0) + 1; l.contado_por = u["email"]; l.fecha_conteo = t
            texto = f"Se sumaron {it['cantidad']:g} a lo ya contado ({antes:g}); ahora {l.contado:g}" + (f" (almacen {alm})" if virtual else "")
        else:
            db.add(InvConteoLinea(id_conteo=id_, codigo=ub.codigo, producto=it["producto"], producto_desc=it["descripcion"], esperado=0, contado=it["cantidad"], inesperado=True,
                                  veces=1, contado_por=u["email"], fecha_conteo=t, origen="agregado"))
            texto = f"Producto agregado al conteo: {it['cantidad']:g} pzs" + (f" (almacen {alm})" if virtual else "")
        iid = "INC-" + uuid.uuid4().hex[:8].upper(); inc_ids.append(iid)
        db.add(InvIncidencia(id=iid, id_conteo=id_, fecha=t, reportado_por=u["email"], auditor=u["email"], codigo=ub.codigo, producto=it["producto"], producto_desc=it["descripcion"],
                             tipo=tipo, cantidad=it["cantidad"], impacto="No aplica", accion="Se dejó en sitio", almacen_virtual=alm if virtual else None,
                             validacion_odoo=(estado_validacion((val or {}).get(k) if val is not None else None, it["cantidad"]) if virtual else None),
                             odoo_cantidad=((val.get(k) or {}).get("cantidad") if virtual and val is not None else None), odoo_reservado=((val.get(k) or {}).get("reservado") if virtual and val is not None else None),
                             odoo_fecha=t if virtual and val is not None else None, detalle=(texto + ("" if not nota else ". " + nota))[:1000], estado="abierta"))
        resumen.append(f"{it['producto']}={it['cantidad']:g}")
    await log(db, u["email"], "VIRTUAL_EN_FISICO" if virtual else "AGREGA_PRODUCTOS", f"{id_} {ub.codigo}: " + ", ".join(resumen) + (f" · almacen {alm}" if virtual else "") + f" ({', '.join(inc_ids)})")
    await db.commit()
    return {"ok": True, "agregados": len(items), "incidencias": inc_ids}


@router.post("/incidencias/{iid}/pasar-al-conteo")
async def api_pasar_sobrante(iid: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Suma al conteo las piezas de una incidencia de tipo «sobrante» (producto que estaba ahi y no se habia contado). Solo gestor. La incidencia queda resuelta
    y conserva el motivo; no se puede pasar dos veces."""
    exige_gestor(u)
    r = await db.get(InvIncidencia, txt(iid))
    if not r: raise HTTPException(404, "No existe esa incidencia")
    if txt(r.tipo) != "sobrante": raise HTTPException(422, "Solo las incidencias de tipo «Sobrante en ubicación» se pasan al conteo")
    if r.pasada_fecha: raise HTTPException(409, f"Ya se paso al conteo el {r.pasada_fecha:%d/%m/%Y %H:%M} ({txt(r.pasada_por)})")
    if not txt(r.id_conteo): raise HTTPException(422, "La incidencia no esta ligada a un conteo")
    c = await conteo_o_404(db, r.id_conteo)
    if c.estatus == "cerrado": raise HTTPException(409, "El conteo esta cerrado")
    if c.estatus == "pausado": raise HTTPException(409, "El conteo esta en PAUSA: reanudalo para pasar el sobrante")
    cant = num(r.cantidad)
    if not cant > 0: raise HTTPException(422, "La incidencia no tiene cantidad")
    ub = await ubic_conteo(db, c.id, txt(r.codigo).upper())
    if ub.estado == "pendiente": raise HTTPException(409, f"La ubicacion {ub.codigo} aun no se cuenta: el auditor debe incluir ese producto en su captura.")
    if ub.estado == "reconteo": raise HTTPException(409, f"La ubicacion {ub.codigo} esta en reconteo: incluye ese producto al capturar el reconteo.")
    cache = await claves_conocidas(db)
    prod = txt(cache.get(norm_clave(txt(r.producto)), txt(r.producto)))
    l = next((x for x in await lineas_de(db, c.id) if x.codigo == ub.codigo and txt(x.producto).upper() == prod.upper()), None)
    t = ahora()
    if l is not None:
        antes = num(l.contado) if l.contado is not None else 0
        l.contado = antes + cant; l.veces = (l.veces or 0) + 1; l.contado_por = u["email"]; l.fecha_conteo = t
        res = f"Se sumaron {cant:g} a lo contado ({antes:g}); ahora {l.contado:g}"
    else:
        db.add(InvConteoLinea(id_conteo=c.id, codigo=ub.codigo, producto=prod, producto_desc=txt(r.producto_desc)[:250], esperado=0, contado=cant, inesperado=True, veces=1,
                              contado_por=u["email"], fecha_conteo=t, origen="agregado"))
        res = f"Producto agregado al conteo con {cant:g} pzs"
    r.pasada_fecha = t; r.pasada_por = u["email"]; r.estado = "resuelta"; r.resuelta_por = u["email"]; r.fecha_resolucion = t
    r.nota_resolucion = (f"Pasada al conteo en {ub.codigo}: {res}. " + (txt(body.get("nota")) or ""))[:500]
    await log(db, u["email"], "SOBRANTE_AL_CONTEO", f"{c.id} {ub.codigo} {prod}={cant:g} ({r.id}) · {res}")
    await db.commit()
    return ser_inc(r)


async def virtual_fisico_de(db, id_):
    """Productos de almacenes virtuales de Odoo que estan fisicamente en PT, segun las incidencias del conteo."""
    cm = await costos_mapa(db); filas = []
    for r in await incidencias_de(db, id_):
        if txt(r.tipo) != "virtual_fisico" or txt(r.id_conteo) != id_: continue
        cs = cm.get(txt(r.producto), 0)
        filas.append({**ser_inc(r), "costo": cs, "valor": round((r.cantidad or 0) * cs, 2)})
    filas.sort(key=lambda f: (f["almacen_virtual"], f["codigo"], f["producto"]))
    por = {}
    for f in filas:
        g = por.setdefault(f["almacen_virtual"], {"almacen": f["almacen_virtual"], "productos": set(), "piezas": 0.0, "valor": 0.0})
        g["productos"].add(f["producto"]); g["piezas"] += f["cantidad"]; g["valor"] += f["valor"]
    return {"filas": filas, "por_almacen": [{**g, "productos": len(g["productos"]), "piezas": round(g["piezas"], 2), "valor": round(g["valor"], 2)} for g in por.values()],
            "piezas": round(sum(f["cantidad"] for f in filas), 2), "valor": round(sum(f["valor"] for f in filas), 2)}


@router.get("/conteos/{id_}/virtual-fisico")
async def api_virtual_fisico(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    exige_gestor(u); await conteo_o_404(db, id_)
    return await virtual_fisico_de(db, id_)


@router.post("/conteos/{id_}/virtual-fisico/validar")
async def api_validar_virtual(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """Vuelve a comparar cada registro 'virtual en fisico' contra la existencia del almacen virtual en Odoo (solo lectura)."""
    exige_gestor(u); await conteo_o_404(db, id_)
    rs = [r for r in await incidencias_de(db, id_) if txt(r.tipo) == "virtual_fisico" and txt(r.id_conteo) == id_]
    por_alm = {}
    for r in rs: por_alm.setdefault(txt(r.almacen_virtual), []).append(r)
    t = ahora(); cuenta = {}; sin_odoo = 0
    for alm, lista in por_alm.items():
        val = await valida_en_odoo(alm, [{"producto": txt(r.producto)} for r in lista])
        if val is None: sin_odoo += len(lista); continue
        for r in lista:
            info = val.get(txt(r.producto).upper())
            r.validacion_odoo = estado_validacion(info, r.cantidad or 0); r.odoo_cantidad = (info or {}).get("cantidad"); r.odoo_reservado = (info or {}).get("reservado"); r.odoo_fecha = t
            cuenta[r.validacion_odoo] = cuenta.get(r.validacion_odoo, 0) + 1
    await log(db, u["email"], "VIRTUAL_VALIDADO", f"{id_} " + ", ".join(f"{k}={v}" for k, v in sorted(cuenta.items())) + (f" · sin respuesta de Odoo: {sin_odoo}" if sin_odoo else ""))
    await db.commit()
    return {"validados": sum(cuenta.values()), "sin_respuesta_odoo": sin_odoo, "resultado": cuenta, **(await virtual_fisico_de(db, id_))}
