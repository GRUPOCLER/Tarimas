"""Etiquetas, lista de empaque (completa y parcial) y control de impresion/reimpresion."""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Header

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select, func, delete

from sqlalchemy.exc import IntegrityError

from pydantic import BaseModel

from typing import Optional, List

from datetime import datetime

import io, re, time, uuid, json

from database import get_db

from models.models import Entrega, Producto, Tarima, DetalleTarima, SistemaEnum, EstatusEntrega, LogAcceso, SolicitudReimpresion, SolicitudCambioSistema, CatalogoItem

from services.auth import verificar_token

from services.comunes import require_roles as _require_roles

from services.comunes import iso as _iso

# ── DEPENDENCIA DE AUTH ──────────────────────────────────────
from services.permisos import acceso_modulo

from services.entregas_comun import (
    MarcarImpresoIn,
    MarcarImpresoLoteIn,
    PackingParcialIn,
    _armar_packing,
    _barcode_url,
    _controlar_impresion,
    _es_ext,
    _gen_id_solicitud,
    _mapa_numeros_secuenciales,
    _numero_tarima,
    _remitente,
    _resumen_parcial,
    _sku_base,
    _solicitud_parcial,
    get_current_user,
)

router = APIRouter()

# ── DATOS COMPLETOS PARA ETIQUETA DE TARIMA ───────────────────
@router.get("/{id_entrega}/tarimas/{id_tarima}/etiqueta")
async def etiqueta_tarima(
    id_entrega: str,
    id_tarima:  str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")

    t = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima, Tarima.id_entrega == id_entrega))
    tarima = t.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")

    todas = await db.execute(select(Tarima).where(Tarima.id_entrega == id_entrega, Tarima.estatus == "cerrada"))
    tarimas_cerradas = todas.scalars().all()
    total_tarimas = len(tarimas_cerradas)

    # Para MIX: el conteo de bultos combina tarimas + carga suelta pendiente,
    # ya que ambos son "bultos" fisicos que suben al mismo embarque
    es_mix = entrega.sistema == "MIX"
    total_bultos = total_tarimas
    if es_mix:
        prods_r2 = await db.execute(select(Producto).where(Producto.id_entrega == id_entrega))
        pend = [p for p in prods_r2.scalars()
                if (p.cantidad_pendiente if p.cantidad_pendiente is not None else p.cantidad_total) > 0]
        total_bultos = total_tarimas + len(pend)

    detalles_r = await db.execute(select(DetalleTarima).where(DetalleTarima.id_tarima == id_tarima))
    productos = [{
        "id_producto":    d.id_producto,
        "clave":          d.clave,
        "descripcion":    d.descripcion,
        "cantidad_total": d.cantidad_asignada,
        "unidad":         d.unidad,
    } for d in detalles_r.scalars()]

    # Peso calculado del contenido, a partir del catalogo (peso por pieza x cantidad)
    claves_tarima = list(set((p["clave"] or "").strip().upper() for p in productos if p["clave"]))
    pesos_map = {}
    if claves_tarima:
        cat_r2 = await db.execute(select(CatalogoItem).where(CatalogoItem.sku.in_(claves_tarima)))
        for c in cat_r2.scalars():
            pesos_map[c.sku] = c.peso_unit or 0
    peso_contenido_kg = round(sum(pesos_map.get((p["clave"] or "").strip().upper(), 0) * p["cantidad_total"] for p in productos), 3)

    folio_limpio = re.sub(r"[^A-Z0-9\-]", "", (entrega.num_entrega or id_tarima).upper())
    numero_tarima = _mapa_numeros_secuenciales(tarimas_cerradas).get(id_tarima, 1)
    barcode_entrega = folio_limpio
    barcode_tarima  = f"{folio_limpio}-T{numero_tarima}"

    peso_palet   = tarima.peso_palet_kg or 0
    total_piezas = sum(p["cantidad_total"] for p in productos)

    return {
        "id_tarima":       tarima.id_tarima,
        "numero_tarima":   numero_tarima,
        "total_tarimas":   total_tarimas,
        "tipo_bulto":      tarima.tipo_bulto or "tarima",
        "es_mix":          es_mix,
        "total_bultos":    total_bultos,
        "id_entrega":      entrega.id_entrega,
        "num_entrega":     entrega.num_entrega,
        "nombre_cliente":  entrega.nombre_cliente,
        "direccion":       entrega.direccion,
        "orden":           entrega.orden,
        "comercializador": entrega.comercializador,
        "remitente":       _remitente(entrega.comercializador),
        "sucursal":        entrega.sucursal,
        "fecha_entrega":   entrega.fecha_entrega,
        "estatus":         tarima.estatus,
        "impresa_veces":   tarima.impresa_veces or 0,
        "primera_impresion_en":  _iso(tarima.primera_impresion_en),
        "ultima_impresion_en":   _iso(tarima.ultima_impresion_en),
        "ultima_impresion_por":  tarima.ultima_impresion_por,
        "productos":       productos,
        "total_piezas":    total_piezas,
        "peso_palet_kg":   peso_palet,
        "peso_neto_kg":    peso_contenido_kg,
        "peso_bruto_kg":   round(peso_palet + peso_contenido_kg, 3),
        "largo_cm":        tarima.largo_cm or 0,
        "ancho_cm":        tarima.ancho_cm or 0,
        "alto_cm":         tarima.alto_cm or 0,
        "barcode_entrega":     barcode_entrega,
        "barcode_entrega_url": _barcode_url(barcode_entrega),
        "barcode_tarima":      barcode_tarima,
        "barcode_tarima_url":  _barcode_url(barcode_tarima),
    }

# ── ETIQUETAS INDIVIDUALES POR SKU (carga suelta) ──────────────
@router.get("/{id_entrega}/etiquetas-sueltas")
async def etiquetas_sueltas(
    id_entrega: str,
    master:     Optional[str] = None,  # claves separadas por coma que SI usan caja master
    solo:       Optional[str] = None,  # ids de producto separados por coma — si viene, solo imprime esos
    motivo:     Optional[str] = None,  # obligatorio cuando "solo" deja productos fuera
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    skus_master = set(s.strip().upper() for s in (master or "").split(",") if s.strip())
    ids_solo = set(s.strip() for s in (solo or "").split(",") if s.strip())
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")

    prods_r = await db.execute(select(Producto).where(Producto.id_entrega == id_entrega))
    todos = list(prods_r.scalars())
    # Solo lo que sigue pendiente (no asignado a ninguna tarima) se imprime como suelto
    productos_pendientes = [p for p in todos if (p.cantidad_pendiente if p.cantidad_pendiente is not None else p.cantidad_total) > 0]
    productos = productos_pendientes
    # Si se marcaron productos especificos, solo esos — el resto del pedido
    # (lo que no va fisicamente en esta entrega) se queda fuera de la impresion.
    # Si en efecto deja algo fuera, exigimos motivo para que quede asentado
    # por que esta entrega no sale completa, y lo guardamos en la Bitacora.
    if ids_solo:
        productos = [p for p in productos_pendientes if p.id_producto in ids_solo]
        if not productos:
            raise HTTPException(status_code=422, detail="Los productos seleccionados ya no estan pendientes o no existen")
        es_parcial = len(productos) < len(productos_pendientes)
        if es_parcial:
            if not motivo or not motivo.strip():
                raise HTTPException(status_code=400, detail="Debes indicar el motivo de la entrega parcial")
            excluidos = [p.clave for p in productos_pendientes if p.id_producto not in ids_solo]
            db.add(LogAcceso(
                usuario=user["sub"], accion="entrega_parcial",
                detalle=f"Imprimio etiquetas sueltas parciales de {entrega.num_entrega or id_entrega}. "
                        f"Quedaron fuera: {', '.join(excluidos)}. Motivo: {motivo.strip()}",
                exito=True
            ))
            await db.commit()
    if not productos:
        raise HTTPException(status_code=404, detail="No hay productos pendientes de asignar (todo esta en tarimas)")

    folio_limpio = re.sub(r"[^A-Z0-9\-]", "", (entrega.num_entrega or id_entrega).upper())
    barcode_entrega = folio_limpio
    barcode_url = _barcode_url(barcode_entrega)

    # Para MIX: la numeracion de bultos continua despues de las tarimas ya
    # cerradas (que ya se contaron como bultos 1..N en sus propias etiquetas)
    offset = 0
    if entrega.sistema == "MIX":
        tars_r = await db.execute(
            select(func.count(Tarima.id_tarima)).where(Tarima.id_entrega == id_entrega, Tarima.estatus == "cerrada")
        )
        offset = tars_r.scalar() or 0

    # Cruzar con el catalogo para saber cuantas piezas trae cada caja master y sus pesos
    claves = list(set(_sku_base(p.clave) for p in productos if p.clave))
    catalogo_map = {}
    if claves:
        cat_r = await db.execute(select(CatalogoItem).where(CatalogoItem.sku.in_(claves)))
        for c in cat_r.scalars():
            catalogo_map[c.sku] = {"cm_cant": c.cm_cant or 0, "peso_unit": c.peso_unit or 0, "cm_peso": c.cm_peso or 0}

    # Cada producto se reparte en N bultos si viene en caja master —
    # una sola etiqueta con 800 piezas esta mal si son 3 por caja;
    # deben ser ~267 etiquetas, una por caja fisica — PERO solo para los
    # SKUs que el operador eligio usar en modo caja master (default: no).
    bultos = []
    for p in productos:
        clave_norm = (p.clave or "").strip().upper()
        es_ext = _es_ext(p.clave)
        info_cat = catalogo_map.get(_sku_base(p.clave), {})
        cm_cant = info_cat.get("cm_cant", 0)
        # El peso del catalogo es del producto, no del empaque extra: en extensiones queda en 0
        peso_unit = 0 if es_ext else info_cat.get("peso_unit", 0)
        cm_peso = 0 if es_ext else info_cat.get("cm_peso", 0)
        cantidad_pend = int(p.cantidad_pendiente or 0)
        if cantidad_pend <= 0:
            continue
        # Una extension va en caja master si se marco ella o si se marco su SKU base:
        # 16 pzas de extension a 4 por caja = 4 cajas master de extension (no 16 etiquetas)
        marcado = clave_norm in skus_master or (es_ext and _sku_base(p.clave) in skus_master)
        usar_master = marcado and cm_cant and cm_cant > 0
        if usar_master:
            num_cajas = max(-(-cantidad_pend // cm_cant), 1)  # division hacia arriba, minimo 1
            restante = cantidad_pend
            for j in range(num_cajas):
                cant_este = min(cm_cant, restante) if restante > 0 else 0
                restante -= cant_este
                # Peso de la caja: usa el peso de caja master del catalogo si existe,
                # si no, lo calcula multiplicando el peso unitario por lo que trae esta caja
                peso_bulto = cm_peso if cm_peso > 0 else round(peso_unit * cant_este, 3)
                bultos.append({"producto": p, "cantidad": cant_este, "caja_master": True, "num_caja": j + 1, "total_cajas": num_cajas, "peso_kg": peso_bulto})
        else:
            # Modo pieza: una etiqueta POR CADA UNIDAD, no una sola con el total
            # (11 piezas pendientes = 11 etiquetas individuales, no "11 PZA" en una)
            for i in range(cantidad_pend):
                bultos.append({"producto": p, "cantidad": 1, "caja_master": False, "num_caja": i + 1, "total_cajas": cantidad_pend, "peso_kg": round(peso_unit, 3)})

    total_bultos_suelto = len(bultos)
    total_piezas = sum(b["cantidad"] for b in bultos)

    resultado = []
    acumulado = 0
    for i, b in enumerate(bultos, 1):
        p = b["producto"]
        cant = b["cantidad"]
        pieza_inicio = acumulado + 1
        acumulado += cant
        resultado.append({
            "id_producto":         p.id_producto,
            "clave":               p.clave,
            "descripcion":         p.descripcion,
            "cantidad":            cant,
            "unidad":              p.unidad,
            "num_sku":             offset + i,
            "total_skus_entrega":  offset + total_bultos_suelto,
            "es_mix":              entrega.sistema == "MIX",
            "caja_master":         b["caja_master"],
            "num_caja":            b["num_caja"],
            "total_cajas_sku":     b["total_cajas"],
            "peso_kg":             b.get("peso_kg", 0),
            "pieza_inicio":        pieza_inicio,
            "total_piezas_entrega":total_piezas,
            "num_entrega":         entrega.num_entrega,
            "nombre_cliente":      entrega.nombre_cliente,
            "direccion":           entrega.direccion,
            "orden":               entrega.orden,
            "comercializador":     entrega.comercializador,
            "remitente":           _remitente(entrega.comercializador),
            "sucursal":            entrega.sucursal,
            "fecha_entrega":       entrega.fecha_entrega,
            "barcode_entrega":     barcode_entrega,
            "barcode_entrega_url": barcode_url,
            "impresa_veces":       entrega.etiquetas_sueltas_impresas_veces or 0,
            "primera_impresion_en": _iso(entrega.sueltas_primera_en),
            "ultima_impresion_en":  _iso(entrega.sueltas_ultima_en),
            "ultima_impresion_por": entrega.sueltas_ultima_por,
        })
    return resultado

@router.get("/{id_entrega}/packing")
async def lista_empaque(
    id_entrega: str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    return await _armar_packing(db, id_entrega)

# ── TODAS LAS ETIQUETAS DE UNA ENTREGA ─────────────────────────
@router.get("/{id_entrega}/etiquetas")
async def todas_etiquetas(
    id_entrega: str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    tarimas = await db.execute(select(Tarima).where(Tarima.id_entrega == id_entrega, Tarima.estatus == "cerrada"))
    ids = sorted((t.id_tarima for t in tarimas.scalars()), key=_numero_tarima)
    if not ids:
        raise HTTPException(status_code=404, detail="Esta entrega no tiene tarimas cerradas")
    resultado = []
    for id_t in ids:
        resultado.append(await etiqueta_tarima(id_entrega, id_t, db, user))
    return resultado

@router.post("/{id_entrega}/tarimas/{id_tarima}/marcar-impresa")
async def marcar_impresa_tarima(
    id_entrega: str,
    id_tarima:  str,
    body:       MarcarImpresoIn = MarcarImpresoIn(),
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Tarima).where(Tarima.id_tarima == id_tarima, Tarima.id_entrega == id_entrega))
    tarima = result.scalar_one_or_none()
    if not tarima:
        raise HTTPException(status_code=404, detail="Tarima no encontrada")
    ent_r = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = ent_r.scalar_one_or_none()
    await _controlar_impresion(db, user, tarima.impresa_veces or 0, body.motivo, "TARIMA", id_tarima,
                                id_entrega, entrega.num_entrega if entrega else "")
    ahora = datetime.utcnow()
    if not tarima.impresa_veces:
        tarima.primera_impresion_en  = ahora
        tarima.primera_impresion_por = user["sub"]
    tarima.ultima_impresion_en  = ahora
    tarima.ultima_impresion_por = user["sub"]
    tarima.impresa_veces = (tarima.impresa_veces or 0) + 1
    await db.commit()
    return {"ok": True, "veces": tarima.impresa_veces}

@router.post("/{id_entrega}/tarimas/marcar-impresa-lote")
async def marcar_impresa_lote(
    id_entrega: str,
    body:       MarcarImpresoLoteIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    """Imprimir todas las etiquetas de una entrega = UNA sola autorizacion (todo o nada)."""
    if not body.ids_tarimas:
        raise HTTPException(status_code=400, detail="No hay tarimas para imprimir")
    result = await db.execute(select(Tarima).where(Tarima.id_entrega == id_entrega, Tarima.id_tarima.in_(body.ids_tarimas)))
    tarimas = result.scalars().all()
    if not tarimas:
        raise HTTPException(status_code=404, detail="Tarimas no encontradas")
    ent_r = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = ent_r.scalar_one_or_none()
    previas = max((t.impresa_veces or 0) for t in tarimas)
    await _controlar_impresion(db, user, previas, body.motivo, "TARIMA", f"LOTE-{id_entrega}",
                                id_entrega, entrega.num_entrega if entrega else "")
    ahora = datetime.utcnow()
    for t in tarimas:
        if not t.impresa_veces:
            t.primera_impresion_en  = ahora
            t.primera_impresion_por = user["sub"]
        t.ultima_impresion_en  = ahora
        t.ultima_impresion_por = user["sub"]
        t.impresa_veces = (t.impresa_veces or 0) + 1
    await db.commit()
    return {"ok": True, "tarimas": len(tarimas)}

@router.post("/{id_entrega}/etiquetas-sueltas/marcar-impresa")
async def marcar_impresa_sueltas(
    id_entrega: str,
    body:       MarcarImpresoIn = MarcarImpresoIn(),
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")
    await _controlar_impresion(db, user, entrega.etiquetas_sueltas_impresas_veces or 0, body.motivo,
                                "SUELTAS", id_entrega, id_entrega, entrega.num_entrega)
    ahora = datetime.utcnow()
    if not entrega.etiquetas_sueltas_impresas_veces:
        entrega.sueltas_primera_en = ahora
    entrega.sueltas_ultima_en  = ahora
    entrega.sueltas_ultima_por = user["sub"]
    entrega.etiquetas_sueltas_impresas_veces = (entrega.etiquetas_sueltas_impresas_veces or 0) + 1
    await db.commit()
    return {"ok": True, "veces": entrega.etiquetas_sueltas_impresas_veces}

@router.post("/{id_entrega}/packing/marcar-impreso")
async def marcar_impreso_packing(
    id_entrega: str,
    body:       MarcarImpresoIn = MarcarImpresoIn(),
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")
    await _controlar_impresion(db, user, entrega.packing_impreso_veces or 0, body.motivo,
                                "PACKING", id_entrega, id_entrega, entrega.num_entrega)
    ahora = datetime.utcnow()
    if not entrega.packing_impreso_veces:
        entrega.packing_primera_en = ahora
    entrega.packing_ultima_en  = ahora
    entrega.packing_ultima_por = user["sub"]
    entrega.packing_impreso_veces = (entrega.packing_impreso_veces or 0) + 1
    await db.commit()
    return {"ok": True, "veces": entrega.packing_impreso_veces}

@router.post("/{id_entrega}/packing/parcial/solicitar")
async def solicitar_packing_parcial(
    id_entrega: str,
    body:       PackingParcialIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    """Operador: crea una solicitud PENDIENTE que debe aprobar un Gerente/Admin.
    Gerente/Admin: queda aprobada al momento (con motivo y bitacora)."""
    if not (body.motivo or "").strip():
        raise HTTPException(status_code=400, detail="Escribe el motivo por el que la lista sera parcial.")
    if not body.tarimas and not body.sueltos:
        raise HTTPException(status_code=400, detail="Selecciona al menos un bulto o producto que si se envia.")

    ent_r = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = ent_r.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")

    # Validar contra la lista completa actual
    completa = await _armar_packing(db, id_entrega)
    ids_t = {t["id_tarima"] for t in completa["tarimas"]}
    disp  = {s["id_producto"]: s["cantidad_envio"] or 0 for s in completa["sueltos"]}
    for t in body.tarimas:
        if t not in ids_t:
            raise HTTPException(status_code=422, detail=f"El bulto {t} no esta cerrado o no pertenece a esta entrega")
    sel_sueltos = {}
    for sp in body.sueltos:
        if sp.id_producto not in disp:
            raise HTTPException(status_code=422, detail="Un producto seleccionado no pertenece a esta entrega")
        if sp.cantidad < 1 or sp.cantidad > disp[sp.id_producto]:
            raise HTTPException(status_code=422, detail=f"Cantidad invalida (1 a {disp[sp.id_producto]}) en un producto")
        sel_sueltos[sp.id_producto] = sp.cantidad
    seleccion = {"tarimas": list(dict.fromkeys(body.tarimas)), "sueltos": sel_sueltos}
    claves_s = {s["id_producto"]: s["clave"] for s in completa["sueltos"]}
    nums_t = {t["id_tarima"]: t["numero_tarima"] for t in completa["tarimas"]}
    # Texto legible para que el Gerente vea que autoriza (no afecta el armado)
    seleccion["resumen"] = {
        "bultos": [nums_t[t] for t in seleccion["tarimas"]],
        "sueltos": [{"clave": claves_s[k], "cantidad": v} for k, v in sel_sueltos.items()],
    }
    # Parcial = realmente menos que el total; si es todo, que use la lista normal
    todo = set(seleccion["tarimas"]) == ids_t and all(sel_sueltos.get(k) == v for k, v in disp.items()) and len(sel_sueltos) == len(disp)
    if todo:
        raise HTTPException(status_code=422, detail="La seleccion incluye todo el traslado; usa la lista de empaque normal.")

    es_jefe = user.get("rol") in ("admin", "gerente")
    sol_id = _gen_id_solicitud()
    ahora = datetime.utcnow()
    db.add(SolicitudReimpresion(
        id=sol_id, tipo="PACKING_PARCIAL", id_entrega=id_entrega, referencia=sol_id,
        num_entrega=entrega.num_entrega, motivo=body.motivo.strip(), solicitado_por=user["sub"],
        datos_json=json.dumps(seleccion),
        estatus="aprobada" if es_jefe else "pendiente",
        autorizado_por=user["sub"] if es_jefe else None,
        fecha_resolucion=ahora if es_jefe else None,
    ))
    db.add(LogAcceso(usuario=user["sub"], accion="SOLICITAR_PACKING_PARCIAL",
                      detalle=f"{entrega.num_entrega}: {_resumen_parcial(seleccion)} — {body.motivo.strip()}", exito=True))
    await db.commit()
    return {"ok": True, "id": sol_id, "estatus": "aprobada" if es_jefe else "pendiente"}

@router.get("/{id_entrega}/packing/parciales")
async def listar_packing_parciales(
    id_entrega: str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    q = select(SolicitudReimpresion).where(
        SolicitudReimpresion.tipo == "PACKING_PARCIAL", SolicitudReimpresion.id_entrega == id_entrega
    ).order_by(SolicitudReimpresion.fecha_solicitud.desc())
    if user.get("rol") not in ("admin", "gerente"):
        q = q.where(SolicitudReimpresion.solicitado_por == user["sub"])
    r = await db.execute(q)
    out = []
    for x in r.scalars():
        sel = json.loads(x.datos_json) if x.datos_json else {}
        out.append({"id": x.id, "estatus": x.estatus, "motivo": x.motivo, "solicitado_por": x.solicitado_por,
                    "autorizado_por": x.autorizado_por, "comentario_resolucion": x.comentario_resolucion,
                    "fecha_solicitud": str(x.fecha_solicitud or ""), "resumen": _resumen_parcial(sel)})
    return out

@router.get("/{id_entrega}/packing/parcial/{id_sol}")
async def packing_parcial(
    id_entrega: str, id_sol: str,
    db:   AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user)
):
    x = await _solicitud_parcial(db, id_entrega, id_sol, user)
    datos = await _armar_packing(db, id_entrega, json.loads(x.datos_json or "{}"))
    datos["parcial"] = {"id": x.id, "motivo": x.motivo, "solicitado_por": x.solicitado_por,
                        "autorizado_por": x.autorizado_por, "estatus": x.estatus,
                        "impresiones": json.loads(x.datos_json or "{}").get("impresiones", [])}
    return datos

@router.post("/{id_entrega}/packing/parcial/{id_sol}/marcar-impreso")
async def marcar_impreso_packing_parcial(
    id_entrega: str, id_sol: str,
    db:   AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user)
):
    """La autorizacion cubre UNA impresion. Un Gerente/Admin puede reimprimir (queda en bitacora)."""
    x = await _solicitud_parcial(db, id_entrega, id_sol, user)
    es_jefe = user.get("rol") in ("admin", "gerente")
    if x.estatus == "usada" and not es_jefe:
        raise HTTPException(status_code=403, detail="Esta lista parcial ya se imprimio. Solicita una nueva si hace falta.")
    if x.estatus == "usada":
        db.add(LogAcceso(usuario=user["sub"], accion="REIMPRESION_PACKING_PARCIAL", detalle=id_sol, exito=True))
    x.estatus = "usada"
    # Historial de impresiones de esta lista parcial (para el sello de la hoja)
    sel = json.loads(x.datos_json or "{}")
    sel.setdefault("impresiones", []).append({"en": _iso(datetime.utcnow()), "por": user["sub"]})
    x.datos_json = json.dumps(sel)
    await db.commit()
    return {"ok": True}
