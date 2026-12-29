"""Ventas y Seguimiento, lado comercial de los rehabilitados: precios de venta, valor por tarima, ventas y su cancelacion.
Rehabilitados (routers/rehab.py) solo da el ingreso, la validacion y el inventario; aqui se asignan precios y se comercializa.
La venta deja el equipo "vendido, por entregar"; Almacen confirma la salida fisica en Rehabilitados."""
import io, os, re, unicodedata
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Response
from sqlalchemy import select, func, case
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import RehabEquipo, RehabDocumento, RehabConfig, RehabPrecio, RehabPrecioHist, RehabPrecioGrupo, RehabCosto
from routers.inventario import log
from routers.rehab import _hist, _h, _leer_doc, _libre, DOC_TIPOS, MAX_FILAS
from services.inv_core import txt, ahora, iso
from services.permisos import usuario_actual
from services.rehab_core import GRADOS, GRADO_TXT, norm_grado

router = APIRouter()

# desc_<clasificacion>: % de descuento sobre la lista "costo + 15" (costo / base_div); -1 = sin definir (esa clasificacion no tiene precio por costo)
# piso_div: si el precio con descuento queda bajo el costo se usa costo / piso_div (costo + 1 %); desc_tarima: % al llevarse la tarima completa
CFG_DEFECTO = {"desc_max": float(os.getenv("DESC_MAX_COMERCIAL", "10")), "apartado_dias": 5.0, "desc_tarima": 10.0,
               "iva_defecto": 16.0, "desc_AA": -1.0, "desc_A": 10.0, "desc_B": 15.0, "desc_C": 30.0, "base_div": 0.85, "piso_div": 0.99}
MARGENES = ("AA", "A", "B", "C")
COSTO_VIGENCIA_H = 12   # el gerente comercial los cambia en Ventas y Seguimiento


async def cfg_valor(db, clave):
    r = await db.get(RehabConfig, clave)
    return r.valor if r and r.valor is not None else CFG_DEFECTO[clave]

# Rol en Ventas y Seguimiento -> rol con el que se aplican las reglas de venta de rehabilitados
ROL_VENTA = {"comercial": "comercial", "gerente_comercial": "gerente_comercial", "garantias": "sy", "admin": "admin"}


async def com_user(user: dict = Depends(usuario_actual)):
    rol = ROL_VENTA.get(user["modulos"].get("comercial") or "")
    if not rol:
        raise HTTPException(403, "No tienes acceso a las ventas de rehabilitados")
    return {**user, "rol": rol, "email": txt(user["sub"]).lower(), "modulo": "comercial"}


def _exige(u, roles, quien):
    if u["rol"] not in roles:
        raise HTTPException(403, f"Esta accion es de {quien}")


def exige_comercial(u):
    _exige(u, ("admin", "comercial", "gerente_comercial"), "Comercial")


def exige_venta(u):
    _exige(u, ("admin", "comercial", "gerente_comercial", "sy"), "Comercial o Servicio y Garantia")


def no_sy(u):
    if u["rol"] == "sy":
        raise HTTPException(403, "Servicio y Garantia registra ventas pero no ve ni asigna la lista de precios")


def _num(v, campo):
    try:
        return float(txt(v).replace(",", "").replace("$", "").replace("%", "") or 0)
    except ValueError:
        raise HTTPException(422, f"{campo} no es un numero valido")


def _grupo(desc) -> str:
    """Clave de grupo de producto: la descripcion sin acentos ni signos, en mayusculas. Mismo producto = mismo grupo."""
    t = unicodedata.normalize("NFD", txt(desc).upper())
    return re.sub(r"[^A-Z0-9]+", " ", "".join(c for c in t if unicodedata.category(c) != "Mn")).strip()[:200]


def con_iva(precio, tasa):
    return None if precio is None else round(precio * (1 + (0.16 if tasa is None else tasa)), 2)


def redondeo_59(x: float) -> float:
    """Redondeo de la hoja de precios: el entero termina en 5 o en 9 (mod 10 = 0 -> x-1; hasta 5 -> ...5; mas de 5 -> ...9)."""
    m = x % 10
    if m == 0:
        return round(x - 1, 2)
    return float(int(x // 10) * 10 + (5 if m <= 5 else 9))


def precio_por_costo(costo: float, desc_pct: float, base_div: float = 0.85, piso_div: float = 0.99) -> float:
    """Como la hoja de precios (STOCK LIMPIO), todo sin IVA:
    lista = costo / 0.85 (lista costo + 15); K = lista - descuento de la clasificacion;
    si K queda bajo el costo se usa costo / 0.99 (costo + 1 %); el resultado termina en 5 o 9."""
    lista = costo / base_div
    k = lista * (1 - desc_pct / 100)
    if k < costo - 0.005:
        k = costo / piso_div
    return redondeo_59(k) if k >= 10 else round(k, 2)      # los centavos de piezas baratas no se redondean a 5/9


_COSTO_NO_ENCONTRADO = {}      # modelo -> momento en que Odoo no lo encontro (no se vuelve a preguntar por una hora)


async def costos_odoo(db, modelos, forzar=False):
    """Costo (standard_price) de Odoo por codigo. Se guarda una copia local y se renueva cada 12 h o al pedirlo. Solo lectura de Odoo.
    Devuelve ({modelo: costo}, {"actualizado": iso|None, "error": str|None, "sin_odoo": [modelos que Odoo no tiene]})."""
    import time
    from datetime import timedelta
    from services import inv_odoo
    modelos = sorted({txt(m) for m in modelos if txt(m)})
    guardados = {r.modelo: r for r in (await db.execute(select(RehabCosto).where(RehabCosto.modelo.in_(modelos)))).scalars()} if modelos else {}
    limite = ahora() - timedelta(hours=COSTO_VIGENCIA_H)
    ahora_t = time.time()
    faltan = [m for m in modelos if forzar or m not in guardados or not guardados[m].actualizado_en or guardados[m].actualizado_en < limite or guardados[m].iva is None]
    if not forzar:
        faltan = [m for m in faltan if ahora_t - _COSTO_NO_ENCONTRADO.get(m, 0) > 3600]
    error = None
    if faltan:
        if not inv_odoo.configurado():
            error = "Odoo no esta configurado"
        else:
            try:
                por_norm, tasas = {}, {}
                for t in inv_odoo._trozos(faltan, 300):
                    for pr in await inv_odoo.rpc("product.product", "search_read", [[["default_code", "in", t]]],
                                                 {"fields": ["default_code", "standard_price", "taxes_id"], "context": {"active_test": False}}):
                        k = inv_odoo.norm_sku(pr.get("default_code"))
                        if k and k not in por_norm:
                            por_norm[k] = (float(pr.get("standard_price") or 0), pr.get("taxes_id") or [])
                ids = sorted({i for _c, tx in por_norm.values() for i in tx})
                if ids:
                    try:
                        for tx in await inv_odoo.rpc("account.tax", "read", [ids], {"fields": ["amount", "amount_type", "type_tax_use"]}):
                            tasas[tx["id"]] = (float(tx.get("amount") or 0) / 100.0) if tx.get("amount_type") == "percent" and tx.get("type_tax_use") in ("sale", "none", None, False) else 0.0
                    except Exception:
                        tasas = None            # sin dato de IVA: se usa el IVA por omision de Reglas
                for m in faltan:
                    dato = por_norm.get(inv_odoo.norm_sku(m))
                    if dato is None:
                        _COSTO_NO_ENCONTRADO[m] = ahora_t
                        continue
                    c, txs = dato
                    r = guardados.get(m)
                    if not r:
                        r = RehabCosto(modelo=m); db.add(r); guardados[m] = r
                    r.costo, r.actualizado_en = c, ahora()
                    r.iva = None if tasas is None else round(sum(tasas.get(i, 0.0) for i in txs), 4)
                    if r.iva is None:
                        _COSTO_NO_ENCONTRADO[m] = ahora_t       # no insistir con el IVA cada vez
                await db.commit()
            except Exception as ex:
                error = f"No se pudo consultar Odoo ({str(ex)[:120]}); se usan los ultimos costos guardados"
    costos = {m: r.costo for m, r in guardados.items() if r.costo is not None}
    iva_def = await cfg_valor(db, "iva_defecto") / 100.0
    ivas = {m: (r.iva if r.iva is not None else iva_def) for m, r in guardados.items() if r.costo is not None}
    fechas = [r.actualizado_en for r in guardados.values() if r.actualizado_en]
    return costos, {"iva": ivas, "actualizado": iso(min(fechas)) if fechas else None, "error": error, "sin_odoo": [m for m in modelos if m not in costos]}


async def margenes(db):
    return {g: await cfg_valor(db, "desc_" + g) for g in MARGENES}


async def _calcular_precios(db, forzar=False):
    """Precio de lista por (modelo, clasificacion) = lista costo+15 (costo / 0.85) menos el descuento de la clasificacion; si queda bajo el costo, costo + 1 %.
    Sin descuento definido para la clasificacion (o sin costo en Odoo) se usa el precio capturado antes (propio o de su grupo), si existe."""
    manual = {(txt(m), txt(g)): pr for m, g, pr in (await db.execute(select(RehabPrecio.modelo, RehabPrecio.grado, RehabPrecio.precio))).all() if pr is not None}
    gp = {(g, gr): pr for g, gr, pr in (await db.execute(select(RehabPrecioGrupo.grupo, RehabPrecioGrupo.grado, RehabPrecioGrupo.precio))).all() if pr is not None}
    pares = (await db.execute(select(RehabEquipo.modelo, RehabEquipo.grado, RehabEquipo.descripcion).where(RehabEquipo.estado.in_(("ubicado", "por_recibir", "faltante")), RehabEquipo.modelo != ""))).all()
    costos, info = await costos_odoo(db, [m for m, _g, _d in pares], forzar=forzar)
    ivas = info["iva"]
    mg = await margenes(db)
    precios, detalle = {}, {}
    for m, g, d in pares:
        k = (txt(m), txt(g))
        if k in precios:
            continue
        c, mj = costos.get(k[0]), mg.get(k[1], -1)
        if c and c > 0 and mj is not None and mj >= 0:
            precios[k] = precio_por_costo(c, mj, await cfg_valor(db, "base_div"), await cfg_valor(db, "piso_div"))
            detalle[k] = {"costo": c, "descuento": mj, "origen": "costo"}
        elif k in manual:
            precios[k] = manual[k]; detalle[k] = {"costo": c, "descuento": None, "origen": "manual"}
        elif (_grupo(d), k[1]) in gp:
            precios[k] = gp[(_grupo(d), k[1])]; detalle[k] = {"costo": c, "descuento": None, "origen": "manual"}
        else:
            detalle[k] = {"costo": c, "descuento": mj if mj is not None and mj >= 0 else None, "origen": "sin_precio"}
    for k, d in detalle.items():
        d["iva"] = ivas.get(k[0], 0.16)
    return precios, detalle, info


async def _precios_lista(db):
    return (await _calcular_precios(db))[0]


@router.post("/costos/actualizar")
async def costos_actualizar(db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Vuelve a leer de Odoo (solo lectura) el costo de todo lo que hay en almacen."""
    no_sy(u)
    _p, detalle, info = await _calcular_precios(db, forzar=True)
    return {"ok": info["error"] is None, "error": info["error"], "actualizado": info["actualizado"],
            "con_costo": sum(1 for d in detalle.values() if d["costo"]), "sin_costo": len(info["sin_odoo"])}


@router.get("/valor-tarimas")
async def valor_tarimas(db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Valor de cada tarima a precio de lista (suma de los precios de sus equipos en almacen); el descuento se simula en pantalla."""
    no_sy(u)
    precios = await _precios_lista(db)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado", func.coalesce(RehabEquipo.validacion, "").in_(("", "validado"))))).scalars().all()
    por = {}
    for e in eqs:
        t = por.setdefault(txt(e.tarima), {"tarima": txt(e.tarima), "equipos": 0, "valor": 0.0, "sin_precio": 0, "ubicaciones": set(), "grados": set(), "unidades": set()})
        t["equipos"] += 1
        pr = precios.get((txt(e.modelo), txt(e.grado)))
        if pr is None:
            t["sin_precio"] += 1
        else:
            t["valor"] += pr
        if e.ubicacion:
            t["ubicaciones"].add(e.ubicacion)
        t["grados"].add(txt(e.grado))
        if e.unidad_negocio:
            t["unidades"].add(txt(e.unidad_negocio))
    filas = [{**t, "valor": round(t["valor"], 2), "ubicaciones": sorted(t["ubicaciones"]), "grados": sorted(g for g in t["grados"] if g), "unidades": sorted(t["unidades"])} for t in por.values()]
    filas.sort(key=lambda t: (t["tarima"] == "", t["tarima"]))
    d_tar = await cfg_valor(db, "desc_tarima")
    for t in filas:
        t["valor_con_descuento"] = round(t["valor"] * (1 - d_tar / 100), 2)
    return {"filas": filas, "total": round(sum(t["valor"] for t in filas), 2), "descuento_tarima": d_tar}


@router.get("/venta/disponibles")
async def venta_disponibles(db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Equipos que se pueden vender: en almacen y validados por auditoria, con su precio de lista."""
    exige_venta(u)
    precios = await _precios_lista(db)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado", func.coalesce(RehabEquipo.validacion, "").in_(("", "validado"))).order_by(RehabEquipo.tarima, RehabEquipo.modelo, RehabEquipo.id).limit(MAX_FILAS))).scalars().all()
    return {"equipos": [{"id": e.id, "folio": e.folio, "tarima": txt(e.tarima), "modelo": txt(e.modelo), "descripcion": txt(e.descripcion), "grado": txt(e.grado),
                         "ubicacion": txt(e.ubicacion), "unidad": txt(e.unidad_negocio), "precio_lista": precios.get((txt(e.modelo), txt(e.grado)))} for e in eqs]}


@router.post("/venta")
async def venta(ids: str = Form(...), descuento_pct: str = Form("0"), tipo_doc: str = Form(...), folio_doc: str = Form(...), cliente: str = Form(""),
                archivo: UploadFile | None = File(None), db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Vende equipos (sueltos o tarimas completas) a precio de lista o con % de descuento y los da de baja.
    El folio de la factura/nota es obligatorio; adjuntar el archivo es opcional."""
    exige_venta(u)
    try:
        idl = sorted({int(x) for x in re.split(r"[,\s]+", ids) if x})
    except ValueError:
        raise HTTPException(422, "Equipos no validos")
    if not idl or len(idl) > 500:
        raise HTTPException(422, "Elige entre 1 y 500 equipos")
    if tipo_doc not in DOC_TIPOS:
        raise HTTPException(422, "Indica si el respaldo es factura o nota de venta")
    folio_doc, cliente = txt(folio_doc), txt(cliente)[:120]
    if len(folio_doc) < 2:
        raise HTTPException(422, "Captura el folio de la factura o nota de venta")
    # El descuento ya no se captura: la tarima completa lleva el % de las reglas; los equipos sueltos, ninguno
    rep = (await db.execute(select(func.count()).select_from(RehabEquipo).where(RehabEquipo.salida_ref == folio_doc, RehabEquipo.salida_tipo == tipo_doc,
                                                                               RehabEquipo.estado.in_(("vendido", "salido")), RehabEquipo.venta_precio.is_not(None)))).scalar()
    if rep:
        raise HTTPException(409, f"Ya hay una venta activa con el folio {folio_doc}. Revisa el folio; si fue un error, cancela esa venta primero")
    datos, mime = await _leer_doc(archivo, obligatorio=False)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.id.in_(idl)).with_for_update())).scalars().all()
    if len(eqs) != len(idl):
        raise HTTPException(404, "Alguno de los equipos no existe")
    ya = [e.folio for e in eqs if e.estado in ("vendido", "salido")]
    if ya:
        raise HTTPException(409, "Ya tienen salida: " + ", ".join(ya))
    fuera = [e.folio for e in eqs if e.estado != "ubicado"]
    if fuera:
        raise HTTPException(409, "Solo se venden equipos ya recibidos y ubicados: " + ", ".join(fuera[:8]))
    ahora_ = ahora()
    apart = sorted({f"{txt(e.tarima_nombre) or e.folio} (apartada por {txt(e.apartado_por)} para {txt(e.apartado_cliente) or 'un cliente'}, hasta {e.apartado_hasta:%d/%m %H:%M})"
                    for e in eqs if e.apartado_hasta and e.apartado_hasta > ahora_ and txt(e.apartado_por) != u["email"] and u["rol"] not in ("admin", "gerente_comercial")})
    if apart:
        raise HTTPException(409, "Hay equipos apartados por otra persona: " + "; ".join(apart[:4]))
    sin_val = [e.folio for e in eqs if not _libre(e)]
    if sin_val:
        raise HTTPException(409, "Aun no los valida auditoria (no se pueden vender): " + ", ".join(sin_val[:8]))
    sin_soc = [e.folio for e in eqs if not txt(e.unidad_negocio)]
    if sin_soc:
        raise HTTPException(409, "Asigna la sociedad (unidad de negocio) antes de vender: " + ", ".join(sin_soc[:8]))
    soc = sorted({txt(e.unidad_negocio) for e in eqs if e.unidad_negocio})
    if len(soc) > 1:
        raise HTTPException(409, "Una factura o nota es de una sola sociedad; separa la venta por sociedad (" + ", ".join(soc) + ")")
    precios = await _precios_lista(db)
    sin_precio = sorted({f"{e.modelo or e.folio} ({e.grado})" for e in eqs if (txt(e.modelo), txt(e.grado)) not in precios})
    if sin_precio:
        raise HTTPException(409, "No hay precio de lista (falta el costo en Odoo o el descuento de su clasificacion) de: " + ", ".join(sin_precio[:8]))
    doc = None
    if datos:
        doc = RehabDocumento(tipo=tipo_doc, folio=folio_doc[:80], nombre=txt(archivo.filename or "documento")[:150], mime=mime, tam=len(datos), subido_por=u["email"], contenido=datos)
        db.add(doc); await db.flush()
    total = 0.0
    sel = {}
    for e in eqs:
        if e.bulto == "tarima" and txt(e.tarima):
            sel[txt(e.tarima)] = sel.get(txt(e.tarima), 0) + 1
    disp = dict((await db.execute(select(RehabEquipo.tarima, func.count()).where(RehabEquipo.tarima.in_(list(sel)), RehabEquipo.estado == "ubicado").group_by(RehabEquipo.tarima))).all()) if sel else {}
    completas = {t for t, n in sel.items() if disp.get(t, 0) == n}
    d_tar = await cfg_valor(db, "desc_tarima")
    d = d_tar if completas else 0.0
    for e in eqs:
        d_e = d_tar if txt(e.tarima) in completas else 0.0
        lista = precios[(txt(e.modelo), txt(e.grado))]
        final = round(lista * (1 - d_e / 100), 2)
        total += final
        ant = e.ubicacion
        e.estado, e.salida_motivo, e.salida_ref, e.salida_por, e.salida_en = "vendido", "Venta", folio_doc[:80], u["email"], ahora()   # vendido: Almacen confirma la salida fisica
        e.salida_doc_id, e.salida_tipo = (doc.id if doc else None), tipo_doc
        e.venta_precio_lista, e.venta_descuento, e.venta_precio, e.venta_cliente = lista, d_e, final, cliente
        e.apartado_por = e.apartado_cliente = e.apartado_hasta = e.apartado_en = None
        _hist(db, e, u, "VENTA", f"{DOC_TIPOS[tipo_doc]} {folio_doc}; ${final:,.2f} (lista ${lista:,.2f}, desc {d_e:g}%){'; ' + cliente if cliente else ''}; estaba en {ant or '-'}")
    await log(db, u["email"], "REHAB_VENTA", f"{len(eqs)} equipos; {DOC_TIPOS[tipo_doc]} {folio_doc}; total ${total:,.2f}; desc tarima completa {d:g}%")
    await db.commit()
    return {"ok": True, "vendidos": len(eqs), "total": round(total, 2), "documento": doc.id if doc else None, "descuento_tarima_completa": d}


@router.post("/venta/cancelar")
async def venta_cancelar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Cancela una venta completa (por folio de factura/nota) y regresa sus equipos al inventario. Solo administrador o gerente comercial."""
    if u["rol"] not in ("admin", "gerente_comercial"):
        raise HTTPException(403, "Solo el administrador o el gerente comercial pueden cancelar una venta")
    folio, tipo, motivo = txt(body.get("folio")), txt(body.get("tipo")), txt(body.get("motivo"))
    if len(motivo) < 5:
        raise HTTPException(422, "Escribe el motivo de la cancelacion")
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.salida_ref == folio, RehabEquipo.salida_tipo == tipo, RehabEquipo.estado == "vendido", RehabEquipo.venta_precio.is_not(None)))).scalars().all()
    if not eqs:
        ya = (await db.execute(select(func.count()).select_from(RehabEquipo).where(RehabEquipo.salida_ref == folio, RehabEquipo.salida_tipo == tipo, RehabEquipo.estado == "salido", RehabEquipo.venta_precio.is_not(None)))).scalar()
        if ya:
            raise HTTPException(409, "Esa venta ya salió físicamente de almacén; no se puede cancelar desde aquí")
        raise HTTPException(404, "No hay una venta activa con ese folio")
    mias = {txt(e.tarima) for e in eqs if e.tarima}
    for ub in {e.ubicacion for e in eqs if e.ubicacion}:
        otra = (await db.execute(select(RehabEquipo.tarima_nombre).where(RehabEquipo.estado == "ubicado", RehabEquipo.ubicacion == ub, RehabEquipo.tarima != "", RehabEquipo.tarima.notin_(mias or {""})).limit(1))).first()
        if otra:
            raise HTTPException(409, f"La ubicacion {ub} ya la ocupa la tarima {otra[0]}; reubica esa tarima antes de cancelar la venta")
    for e in eqs:
        _hist(db, e, u, "CANCELAR_VENTA", f"{DOC_TIPOS.get(tipo, tipo)} {folio} cancelada: {motivo}; regresa a {e.ubicacion or '-'}")
        e.estado, e.salida_motivo, e.salida_ref, e.salida_por, e.salida_en, e.salida_doc_id, e.salida_tipo = "ubicado", None, None, None, None, None, None
        e.venta_precio_lista = e.venta_descuento = e.venta_precio = e.venta_cliente = None
    await log(db, u["email"], "REHAB_VENTA_CANCELADA", f"{len(eqs)} equipos; {DOC_TIPOS.get(tipo, tipo)} {folio}; {motivo}")
    await db.commit()
    return {"ok": True, "regresados": len(eqs)}


@router.get("/ventas")
async def ventas(db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Ventas registradas, agrupadas por folio de factura/nota (las 100 mas recientes)."""
    exige_venta(u)
    filas = (await db.execute(select(RehabEquipo.salida_ref, RehabEquipo.salida_tipo, func.max(RehabEquipo.salida_en), func.max(RehabEquipo.salida_por), func.max(RehabEquipo.venta_cliente),
                                     func.max(RehabEquipo.venta_descuento), func.count(), func.sum(RehabEquipo.venta_precio_lista), func.sum(RehabEquipo.venta_precio), func.max(RehabEquipo.salida_doc_id),
                                     func.sum(case((RehabEquipo.estado == "vendido", 1), else_=0)))
                                .where(RehabEquipo.venta_precio.is_not(None)).group_by(RehabEquipo.salida_ref, RehabEquipo.salida_tipo)
                                .order_by(func.max(RehabEquipo.salida_en).desc()).limit(100))).all()
    return {"ventas": [{"folio": r[0], "tipo": r[1], "fecha": iso(r[2]), "usuario": r[3], "cliente": r[4] or "", "descuento": r[5] or 0, "equipos": r[6],
                        "total_lista": round(r[7] or 0, 2), "total": round(r[8] or 0, 2), "documento": r[9], "por_entregar": int(r[10] or 0)} for r in filas]}




# ───────────────────────── lista de precios (Comercial) ─────────────────────────
_ODOO_DESC = {"t": 0, "d": {}}


async def _descripciones(modelos):
    """Descripcion oficial de Odoo por codigo (cache 10 min). Sin Odoo o sin coincidencia: se usa la de la relacion de Servicio."""
    import time
    from services import inv_odoo
    if not inv_odoo.configurado():
        return {}, False
    if time.time() - _ODOO_DESC["t"] > 600 or any(inv_odoo.norm_sku(m) not in _ODOO_DESC["d"] and inv_odoo.norm_sku(m) not in _ODOO_DESC.setdefault("no", set()) for m in modelos):
        try:
            nuevo = await inv_odoo.descripciones_odoo(modelos)
        except Exception:
            return _ODOO_DESC["d"], False
        _ODOO_DESC["d"].update(nuevo); _ODOO_DESC["t"] = time.time()
        _ODOO_DESC["no"] = {inv_odoo.norm_sku(m) for m in modelos} - set(nuevo)
    return _ODOO_DESC["d"], True


async def _lista_precios(db, estado="ubicado", grado=""):
    from services import inv_odoo
    stmt = select(RehabEquipo.modelo, RehabEquipo.grado, func.count(), func.min(RehabEquipo.descripcion)).where(
        RehabEquipo.estado == (estado if estado in ("ubicado", "por_recibir", "faltante") else "ubicado"), RehabEquipo.modelo != "").group_by(RehabEquipo.modelo, RehabEquipo.grado)
    if norm_grado(grado):
        stmt = stmt.where(RehabEquipo.grado == norm_grado(grado))
    stmt = stmt.where(func.coalesce(RehabEquipo.validacion, "").in_(("", "validado")))     # lo pendiente de auditoria no se vende
    filas = (await db.execute(stmt.order_by(RehabEquipo.modelo, RehabEquipo.grado))).all()
    precios = {(txt(m), txt(g)): (pr, iso(en)) for m, g, pr, en in (await db.execute(select(RehabPrecio.modelo, RehabPrecio.grado, RehabPrecio.precio, RehabPrecio.actualizado_en))).all()}
    desc, odoo_ok = await _descripciones([txt(f[0]) for f in filas])
    efectivos, detalle, info_costo = await _calcular_precios(db)
    out = []
    for m, g, n, d_local in filas:
        o = desc.get(inv_odoo.norm_sku(m))
        out.append({"codigo": txt(m), "descripcion": o[1] if o and o[1] else txt(d_local), "en_odoo": bool(o), "cantidad": n, "clasificacion": txt(g),
                    "clasificacion_txt": GRADO_TXT.get(g, ""), "precio": precios.get((txt(m), txt(g)), (None, ""))[0],
                    "grupo": _grupo(d_local), "precio_efectivo": efectivos.get((txt(m), txt(g))),
                    "costo": detalle.get((txt(m), txt(g)), {}).get("costo"), "descuento": detalle.get((txt(m), txt(g)), {}).get("descuento"),
                    "origen": detalle.get((txt(m), txt(g)), {}).get("origen", "sin_precio"),
                    "iva": detalle.get((txt(m), txt(g)), {}).get("iva"),
                    "precio_con_iva": con_iva(efectivos.get((txt(m), txt(g))), detalle.get((txt(m), txt(g)), {}).get("iva"))})
    return out, odoo_ok


@router.get("/lista-precios")
async def lista_precios(estado: str = "ubicado", grado: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Codigo, descripcion (Odoo), cantidad y clasificacion de lo cargado, con el precio de venta capturado."""
    no_sy(u)
    filas, odoo_ok = await _lista_precios(db, estado, grado)
    ult = (await db.execute(select(func.min(RehabCosto.actualizado_en)))).scalar()
    return {"costos_actualizado": iso(ult) if ult else None, "descuentos": await margenes(db), "filas": filas, "odoo_conectado": odoo_ok, "sin_odoo": sum(1 for f in filas if not f["en_odoo"]), "sin_precio": sum(1 for f in filas if f["precio_efectivo"] is None)}


@router.put("/precios")
async def precios_guardar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    no_sy(u)
    raise HTTPException(410, "Los precios ya no se capturan: salen del costo de Odoo y el descuento de cada clasificacion (Reglas).")
    """body: {items:[{codigo, clasificacion, precio}]}. precio vacio = quitar el precio."""
    exige_comercial(u)
    n, cambios = 0, []
    for i in body.get("items") or []:
        m, g = txt(i.get("codigo"))[:80], norm_grado(i.get("clasificacion"))
        if not m or not g:
            continue
        raw = txt(i.get("precio")).replace(",", "").replace("$", "")
        try:
            pr = float(raw) if raw else None
        except ValueError:
            raise HTTPException(422, f"Precio no valido para {m} ({g}): {raw}")
        if pr is not None and pr < 0:
            raise HTTPException(422, f"El precio de {m} ({g}) no puede ser negativo")
        r = await db.get(RehabPrecio, (m, g))
        if not r:
            if pr is None:
                continue
            r = RehabPrecio(modelo=m, grado=g); db.add(r)
        if r.precio != pr:
            cambios.append(f"{m} {g}: {'-' if r.precio is None else f'{r.precio:,.2f}'} -> {'quitado' if pr is None else f'{pr:,.2f}'}")
        if r.precio != pr:
            db.add(RehabPrecioHist(modelo=m, grado=g, anterior=r.precio, nuevo=pr, usuario=u["email"], fecha=ahora()))
        r.precio, r.actualizado_por, r.actualizado_en = pr, u["email"], ahora()
        n += 1
    for c in cambios[:200]:
        await log(db, u["email"], "REHAB_PRECIOS", c)
    await db.commit()
    return {"ok": True, "guardados": n}


@router.get("/precios-grupo")
async def precios_grupo(estado: str = "ubicado", grado: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Productos agrupados por descripcion y clasificacion: un precio por grupo aplica a todos sus codigos (los que tienen precio propio lo conservan)."""
    no_sy(u)
    filas, _ = await _lista_precios(db, estado, grado)
    g = {}
    for f in filas:
        k = (f["grupo"], f["clasificacion"])
        x = g.setdefault(k, {"grupo": f["grupo"], "descripcion": f["descripcion"], "clasificacion": f["clasificacion"], "codigos": 0, "cantidad": 0, "propios": 0, "sin_precio": 0})
        x["codigos"] += 1; x["cantidad"] += f["cantidad"]
        x["propios"] += 1 if f["precio"] is not None else 0
        x["sin_precio"] += 1 if f["precio_efectivo"] is None else 0
    gp = {(a, b): pr for a, b, pr in (await db.execute(select(RehabPrecioGrupo.grupo, RehabPrecioGrupo.grado, RehabPrecioGrupo.precio))).all()}
    out = [{**x, "precio": gp.get((x["grupo"], x["clasificacion"]))} for x in g.values() if x["grupo"]]
    out.sort(key=lambda x: (-x["sin_precio"], x["descripcion"], x["clasificacion"]))
    return {"grupos": out}


@router.put("/precios-grupo")
async def precios_grupo_guardar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    no_sy(u)
    raise HTTPException(410, "Los precios ya no se capturan: salen del costo de Odoo y el descuento de cada clasificacion (Reglas).")
    """body: {items:[{grupo, clasificacion, precio}]}. precio vacio = quitar el precio del grupo."""
    exige_comercial(u)
    n = 0
    for i in body.get("items") or []:
        gr, g = _grupo(i.get("grupo")), norm_grado(i.get("clasificacion"))
        if not gr or not g:
            continue
        raw = txt(i.get("precio")).replace(",", "").replace("$", "")
        try:
            pr = float(raw) if raw else None
        except ValueError:
            raise HTTPException(422, f"Precio no valido para {gr} ({g}): {raw}")
        if pr is not None and pr < 0:
            raise HTTPException(422, "El precio no puede ser negativo")
        r = await db.get(RehabPrecioGrupo, (gr, g))
        if not r:
            if pr is None:
                continue
            r = RehabPrecioGrupo(grupo=gr, grado=g); db.add(r)
        if r.precio != pr:
            db.add(RehabPrecioHist(modelo=("[grupo] " + gr)[:80], grado=g, anterior=r.precio, nuevo=pr, usuario=u["email"], fecha=ahora()))
            await log(db, u["email"], "REHAB_PRECIOS", f"grupo {gr} {g}: {'-' if r.precio is None else f'{r.precio:,.2f}'} -> {'quitado' if pr is None else f'{pr:,.2f}'}")
        r.precio, r.actualizado_por, r.actualizado_en = pr, u["email"], ahora()
        n += 1
    await db.commit()
    return {"ok": True, "guardados": n}


@router.get("/precios/historial")
async def precios_historial(q: str = "", limite: int = 300, db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Cambios de precio con fecha y usuario (por codigo o por grupo)."""
    no_sy(u)
    stmt = select(RehabPrecioHist).order_by(RehabPrecioHist.fecha.desc()).limit(max(1, min(int(limite), 1000)))
    if txt(q):
        stmt = stmt.where(RehabPrecioHist.modelo.ilike(f"%{txt(q)}%"))
    return {"cambios": [{"fecha": iso(h.fecha), "modelo": h.modelo, "clasificacion": h.grado, "anterior": h.anterior, "nuevo": h.nuevo, "usuario": h.usuario}
                        for h in (await db.execute(stmt)).scalars()]}


@router.get("/lista-precios/exportar")
async def lista_precios_exportar(estado: str = "ubicado", grado: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Excel: Codigo, Descripcion, Cantidad, Clasificacion, Precio de venta (en amarillo; Comercial lo llena y se puede volver a cargar)."""
    no_sy(u)
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    filas, _ = await _lista_precios(db, estado, grado)
    wb = Workbook(); ws = wb.active; ws.title = "Lista de precios"
    ws.append(["Codigo", "Descripcion", "Cantidad", "Clasificacion", "Precio de venta"])
    for f in filas:
        ws.append([f["codigo"], f["descripcion"], f["cantidad"], f["clasificacion"], f["precio"]])
    for c in ws[1]:
        c.font, c.fill, c.alignment = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3A5F"), Alignment(vertical="center")
    for r in range(2, ws.max_row + 1):
        ws.cell(r, 5).fill = PatternFill("solid", fgColor="FFF2B3"); ws.cell(r, 5).number_format = '"$"#,##0.00'
    for col, w in (("A", 18), ("B", 52), ("C", 10), ("D", 15), ("E", 16)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    g = wb.create_sheet("Clasificacion")
    g.append(["Clasificacion", "Que significa"])
    for k in GRADOS:
        g.append([k, GRADO_TXT[k]])
    g.column_dimensions["B"].width = 60
    b = io.BytesIO(); wb.save(b)
    return Response(b.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="lista_precios_rehabilitados.xlsx"'})


@router.post("/precios/importar")
async def precios_importar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    no_sy(u)
    raise HTTPException(410, "Los precios ya no se capturan: salen del costo de Odoo y el descuento de cada clasificacion (Reglas).")
    """Carga los precios que Comercial lleno en el Excel exportado (columnas Codigo, Clasificacion, Precio de venta)."""
    exige_comercial(u)
    from openpyxl import load_workbook
    try:
        ws = load_workbook(io.BytesIO(await archivo.read()), data_only=True, read_only=True).worksheets[0]
    except Exception:
        raise HTTPException(422, "No pude abrir el Excel. Usa el archivo descargado de la lista de precios (.xlsx)")
    filas = list(ws.iter_rows(values_only=True))
    if not filas:
        raise HTTPException(422, "El archivo esta vacio")
    cab = [_h(c) for c in filas[0]]
    try:
        ic, ig, ip = cab.index("codigo"), cab.index("clasificacion"), next(i for i, c in enumerate(cab) if c.startswith("precio"))
    except (ValueError, StopIteration):
        raise HTTPException(422, "Faltan columnas: Codigo, Clasificacion y Precio de venta")
    items, ignoradas = [], 0
    for r in filas[1:]:
        if not txt(r[ic] if ic < len(r) else "") or r[ip] is None or txt(r[ip]) == "":
            ignoradas += 1; continue
        items.append({"codigo": r[ic], "clasificacion": r[ig], "precio": r[ip]})
    r = await precios_guardar({"items": items}, db, u)
    return {**r, "sin_precio_en_archivo": ignoradas}




@router.get("/documentos/{did}")
async def documento(did: str, db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    d = await db.get(RehabDocumento, did)
    if not d:
        raise HTTPException(404, "Documento no encontrado")
    return Response(d.contenido, media_type=d.mime, headers={"Content-Disposition": f'inline; filename="{re.sub(r"[^A-Za-z0-9._-]", "_", d.nombre or "documento")}"', "Cache-Control": "private, max-age=3600"})


@router.get("/documentos/{did}/info")
async def documento_info(did: str, db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    d = await db.get(RehabDocumento, did)
    if not d:
        raise HTTPException(404, "Documento no encontrado")
    return {"id": d.id, "tipo": d.tipo, "tipo_txt": DOC_TIPOS.get(d.tipo, ""), "folio": txt(d.folio), "nombre": txt(d.nombre), "mime": d.mime, "tam": d.tam, "subido_por": txt(d.subido_por), "subido_en": iso(d.subido_en)}




# ---------- cotizador: estimar el precio de un codigo (cualquiera de Odoo, este o no en el almacen) para una clasificacion ----------
def cotizar_costo(costo: float, desc_pct: float, base_div: float, piso_div: float, desc_tarima: float, iva: float) -> dict:
    """Misma regla que la lista de precios (precio_por_costo), con el desglose para que se vea de donde sale el precio."""
    lista = costo / base_div
    k = lista * (1 - desc_pct / 100)
    piso = k < costo - 0.005
    precio = precio_por_costo(costo, desc_pct, base_div, piso_div)
    return {"costo": round(costo, 2), "lista": round(lista, 2), "descuento_clase": desc_pct, "con_descuento": round(k, 2), "bajo_costo": piso,
            "precio": precio, "iva": iva, "precio_con_iva": con_iva(precio, iva), "descuento_tarima": desc_tarima,
            "precio_tarima": round(precio * (1 - desc_tarima / 100), 2), "precio_tarima_con_iva": con_iva(round(precio * (1 - desc_tarima / 100), 2), iva)}


@router.get("/cotizador/productos")
async def cotizador_productos(q: str = "", u: dict = Depends(com_user)):
    """Busca codigos en Odoo (solo lectura) por codigo o nombre, para elegir el SKU a cotizar."""
    no_sy(u)
    from services import inv_odoo
    q = txt(q)
    if len(q) < 2 or not inv_odoo.configurado():
        return {"productos": [], "odoo": inv_odoo.configurado()}
    try:
        prs = await inv_odoo.rpc("product.product", "search_read", [["|", ["default_code", "ilike", q], ["name", "ilike", q], ["default_code", "!=", False]]],
                                 {"fields": ["default_code", "name"], "limit": 15, "order": "default_code", "context": {"active_test": False}})
    except Exception as ex:
        raise HTTPException(502, f"No se pudo consultar Odoo: {str(ex)[:120]}")
    return {"productos": [{"codigo": txt(p.get("default_code")), "descripcion": txt(p.get("name"))} for p in prs if txt(p.get("default_code"))], "odoo": True}


@router.post("/cotizador")
async def cotizador(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(com_user)):
    """Precio de venta estimado de un codigo segun su clasificacion. AA y A: promedio de lo que se ha vendido (aproximado). B y C: precio calculado con las reglas vigentes.
    Nunca devuelve el costo de Odoo. No guarda nada."""
    no_sy(u)
    modelo, clase = txt(body.get("modelo")), norm_grado(txt(body.get("clase")))
    if not modelo:
        raise HTTPException(422, "Elige o escribe el codigo del producto")
    if clase not in MARGENES:
        raise HTTPException(422, "Elige la clasificacion: AA, A, B o C")
    d_tar = await cfg_valor(db, "desc_tarima")
    costos, info = await costos_odoo(db, [modelo], forzar=bool(body.get("actualizar")))
    iva = info["iva"].get(modelo, await cfg_valor(db, "iva_defecto") / 100.0)
    if clase in ("AA", "A"):
        n, prom = (await db.execute(select(func.count(RehabEquipo.id), func.avg(RehabEquipo.venta_precio)).where(
            RehabEquipo.modelo == modelo, RehabEquipo.grado == clase, RehabEquipo.venta_precio.isnot(None), RehabEquipo.venta_precio > 0))).one()
        if not n:   # sin ventas no hay promedio: se deja en blanco
            return {"modelo": modelo, "clase": clase, "tipo": "promedio", "ventas": 0, "iva": iva, "precio": None, "precio_con_iva": None,
                    "descuento_tarima": d_tar, "precio_tarima": None, "precio_tarima_con_iva": None}
        precio, tipo, ventas = round(float(prom), 2), "promedio", int(n)
    else:
        desc = await cfg_valor(db, "desc_" + clase)
        if desc is None or desc < 0:
            raise HTTPException(422, f"La clasificacion {clase} no tiene descuento definido en Reglas")
        c = costos.get(modelo)
        if not c or c <= 0:
            raise HTTPException(404, "No se pudo calcular el precio de este codigo (Odoo no tiene el codigo o no tiene costo)")
        precio, tipo, ventas = cotizar_costo(c, desc, await cfg_valor(db, "base_div"), await cfg_valor(db, "piso_div"), d_tar, iva)["precio"], "calculado", 0
    pt = round(precio * (1 - d_tar / 100), 2)
    return {"modelo": modelo, "clase": clase, "tipo": tipo, "ventas": ventas, "iva": iva, "precio": precio, "precio_con_iva": con_iva(precio, iva),
            "descuento_tarima": d_tar, "precio_tarima": pt, "precio_tarima_con_iva": con_iva(pt, iva)}
