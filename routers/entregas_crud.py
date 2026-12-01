"""CRUD de entregas: listar, crear (manual/PDF), detalle, editar, fusion, completar, cambio de sistema."""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Header

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select, func, delete

from sqlalchemy.exc import IntegrityError

from pydantic import BaseModel

from typing import Optional, List

from datetime import datetime

import io, re, time, uuid, json

from database import get_db

from routers.guias import guias_de
from models.models import Entrega, Producto, Tarima, DetalleTarima, SistemaEnum, EstatusEntrega, LogAcceso, SolicitudReimpresion, SolicitudCambioSistema, CatalogoItem

from services.auth import verificar_token

from services.comunes import require_roles as _require_roles

from services.comunes import iso as _iso

# ── DEPENDENCIA DE AUTH ──────────────────────────────────────
from services.permisos import acceso_modulo

from services.entregas_comun import (
    ActualizarEntregaIn,
    CambioSistemaIn,
    EliminarEntregaIn,
    EntregaIn,
    ExtensionIn,
    FusionDetalleIn,
    _crear_adicionales_catalogo,
    _es_ext,
    _extraer_texto_pdf,
    _gen_id_cambio,
    _gen_id_entrega,
    _gen_id_prod,
    _mapa_numeros_secuenciales,
    _ser_prod,
    _ser_tarima,
    _serializar_entrega,
    _sku_base,
    _tarimas_relacionadas,
    get_current_user,
    require_roles,
)

router = APIRouter()

# ── LISTAR ENTREGAS ───────────────────────────────────────────
@router.get("/")
async def listar_entregas(
    sistema:      Optional[str] = None,
    estatus:      Optional[str] = None,
    fuente:       Optional[str] = None,
    fecha_desde:  Optional[str] = None,
    fecha_hasta:  Optional[str] = None,
    buscar:       Optional[str] = None,
    limite:       int = 200,
    db:           AsyncSession = Depends(get_db),
    user:         dict = Depends(get_current_user)
):
    q = select(Entrega).order_by(Entrega.fecha_creacion.desc()).limit(limite)
    if sistema: q = q.where(Entrega.sistema == sistema)
    if estatus: q = q.where(Entrega.estatus == estatus)
    if fuente:  q = q.where(Entrega.fuente == fuente)
    if fecha_desde: q = q.where(func.date(Entrega.fecha_creacion) >= fecha_desde)
    if fecha_hasta: q = q.where(func.date(Entrega.fecha_creacion) <= fecha_hasta)
    if buscar:
        patron = f"%{buscar.strip()}%"
        q = q.where(
            Entrega.num_entrega.ilike(patron) | Entrega.orden.ilike(patron)
        )
    result = await db.execute(q)
    entregas = result.scalars().all()

    # Cruzar con tarimas fusionadas para marcar que entregas estan agrupadas
    tarimas_fus = await db.execute(select(Tarima).where(Tarima.ids_entregas_fusionadas.is_not(None)))
    grupos: dict = {}       # id_entrega -> set(otros ids del mismo grupo)
    grupo_clave: dict = {}  # id_entrega -> clave de grupo compartida (para colorear igual en frontend)
    for t in tarimas_fus.scalars():
        ids = sorted(set(x for x in t.ids_entregas_fusionadas.split(",") if x))
        if not ids:
            continue
        clave = "|".join(ids)
        for id_e in ids:
            grupos.setdefault(id_e, set()).update(set(ids) - {id_e})
            grupo_clave[id_e] = clave

    ids_para_nombres = set()
    for otros in grupos.values():
        ids_para_nombres |= otros
    nombres = {}
    if ids_para_nombres:
        nr = await db.execute(select(Entrega.id_entrega, Entrega.num_entrega).where(Entrega.id_entrega.in_(list(ids_para_nombres))))
        nombres = {row[0]: row[1] for row in nr.all()}

    resultado = []
    for e in entregas:
        data = _serializar_entrega(e)
        otros_ids = grupos.get(e.id_entrega)
        if otros_ids:
            data["es_fusion"]    = True
            data["fusion_con"]   = [nombres.get(i, i) for i in otros_ids]
            data["grupo_fusion"] = grupo_clave.get(e.id_entrega)
        else:
            data["es_fusion"]    = False
            data["fusion_con"]   = []
            data["grupo_fusion"] = None
        resultado.append(data)
    return resultado

# ── DETALLE DE ENTREGA ────────────────────────────────────────
@router.get("/candidatas-fusion")
async def candidatas_fusion(
    db:   AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.estatus == "pendiente"))
    entregas = list(result.scalars())
    por_cliente: dict = {}
    for e in entregas:
        cliente = (e.nombre_cliente or "Sin nombre").strip()
        por_cliente.setdefault(cliente, []).append(_serializar_entrega(e))
    return [{"cliente": c, "entregas": lista} for c, lista in por_cliente.items() if len(lista) >= 2]

@router.post("/fusion/detalle")
async def fusion_detalle(
    body: FusionDetalleIn,
    db:   AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user)
):
    if len(body.ids_entregas) < 2:
        raise HTTPException(status_code=400, detail="Selecciona al menos 2 entregas")

    result = await db.execute(select(Entrega).where(Entrega.id_entrega.in_(body.ids_entregas)))
    entregas = list(result.scalars())
    if len(entregas) != len(set(body.ids_entregas)):
        raise HTTPException(status_code=404, detail="Alguna entrega no fue encontrada")
    clientes = set((e.nombre_cliente or "").strip() for e in entregas)
    if len(clientes) > 1:
        raise HTTPException(status_code=400, detail="Solo puedes fusionar entregas del mismo cliente")

    prods_r = await db.execute(select(Producto).where(Producto.id_entrega.in_(body.ids_entregas)))
    productos = list(prods_r.scalars())

    tarimas_ids = set()
    tarimas_todas = []
    for id_e in body.ids_entregas:
        for t in await _tarimas_relacionadas(db, id_e):
            if t.id_tarima not in tarimas_ids:
                tarimas_ids.add(t.id_tarima)
                tarimas_todas.append(t)

    detalles_r = await db.execute(
        select(DetalleTarima).where(DetalleTarima.id_tarima.in_(list(tarimas_ids)))
    ) if tarimas_ids else None
    detalles = list(detalles_r.scalars()) if detalles_r else []

    total_unidades  = sum(p.cantidad_total for p in productos)
    total_asignado  = sum(p.cantidad_asignada or 0 for p in productos)
    total_pendiente = sum(p.cantidad_pendiente if p.cantidad_pendiente is not None else p.cantidad_total for p in productos)

    return {
        "es_fusion":       True,
        "ids_entregas":    body.ids_entregas,
        "entregas":        [_serializar_entrega(e) for e in entregas],
        "cliente":         entregas[0].nombre_cliente,
        "productos":       [_ser_prod(p) for p in productos],
        "tarimas":         [_ser_tarima(t, [d for d in detalles if d.id_tarima == t.id_tarima]) for t in tarimas_todas],
        "total_unidades":  total_unidades,
        "total_asignado":  total_asignado,
        "total_pendiente": total_pendiente,
    }

@router.delete("/{id_entrega}")
async def eliminar_entrega(
    id_entrega: str,
    body:       EliminarEntregaIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    if user.get("rol") != "admin":
        raise HTTPException(status_code=403, detail="Solo un Administrador puede eliminar entregas")
    if not body.motivo or not body.motivo.strip():
        raise HTTPException(status_code=400, detail="Debes escribir un motivo para eliminar la entrega")

    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")

    # Borrar en el orden correcto para no violar llaves foraneas:
    # detalle de tarimas -> tarimas -> productos -> la entrega
    tarimas_r = await db.execute(select(Tarima.id_tarima).where(Tarima.id_entrega == id_entrega))
    ids_tarimas = [r[0] for r in tarimas_r.all()]
    if ids_tarimas:
        await db.execute(delete(DetalleTarima).where(DetalleTarima.id_tarima.in_(ids_tarimas)))
        await db.execute(delete(Tarima).where(Tarima.id_entrega == id_entrega))
    await db.execute(delete(Producto).where(Producto.id_entrega == id_entrega))

    # Bitacora con el motivo, para poder auditar despues quien elimino que y por que
    db.add(LogAcceso(
        usuario=user["sub"], accion="eliminar_entrega",
        detalle=f"Elimino la entrega {entrega.num_entrega or id_entrega} ({id_entrega}). Motivo: {body.motivo.strip()}",
        exito=True
    ))

    await db.delete(entrega)
    await db.commit()
    return {"ok": True}

@router.get("/{id_entrega}")
async def detalle_entrega(
    id_entrega: str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")

    prods_r  = await db.execute(select(Producto).where(Producto.id_entrega == id_entrega))
    productos = list(prods_r.scalars())

    tarimas_r = await db.execute(select(Tarima).where(Tarima.id_entrega == id_entrega))
    tarimas = list(tarimas_r.scalars())

    if tarimas:
        detalles_r = await db.execute(
            select(DetalleTarima).where(DetalleTarima.id_tarima.in_([t.id_tarima for t in tarimas]))
        )
        detalles = list(detalles_r.scalars())
    else:
        detalles = []

    data = _serializar_entrega(entrega)
    data["guias"] = await guias_de(db, [entrega.orden, entrega.num_entrega])

    # Cruzar con el catalogo para saber cuales productos PUEDEN ir en caja
    # master — el operador decide despues si los usa asi o no al imprimir.
    claves = list(set(_sku_base(p.clave) for p in productos if p.clave))
    catalogo_map = {}
    if claves:
        cat_r = await db.execute(select(CatalogoItem).where(CatalogoItem.sku.in_(claves)))
        for c in cat_r.scalars():
            catalogo_map[c.sku] = {"cm_cant": c.cm_cant or 0, "peso_unit": c.peso_unit or 0}

    productos_ser = []
    for p in productos:
        s = _ser_prod(p)
        info_cat = catalogo_map.get(_sku_base(p.clave), {})
        s["cm_cant"] = info_cat.get("cm_cant", 0)   # las extensiones heredan las piezas por caja master del SKU base
        s["peso_unit"] = 0 if _es_ext(p.clave) else info_cat.get("peso_unit", 0)
        productos_ser.append(s)

    data["productos"] = productos_ser
    mapa_num = _mapa_numeros_secuenciales(tarimas)
    data["tarimas"] = [_ser_tarima(t, [d for d in detalles if d.id_tarima == t.id_tarima], mapa_num[t.id_tarima]) for t in tarimas]
    return data

# ── CREAR ENTREGA ─────────────────────────────────────────────
@router.post("/")
async def crear_entrega(
    body: EntregaIn,
    db:   AsyncSession = Depends(get_db),
    user: dict = Depends(get_current_user)
):
    # Evitar duplicados: misma OV/folio ya registrada en cualquier sistema
    num_norm = (body.num_entrega or "").strip().upper()
    orden_norm = (body.orden or "").strip().upper()
    condiciones = [func.upper(Entrega.num_entrega) == num_norm] if num_norm else []
    if orden_norm:
        condiciones.append(func.upper(Entrega.orden) == orden_norm)
    if condiciones:
        from sqlalchemy import or_
        dup = await db.execute(select(Entrega).where(or_(*condiciones)))
        existente = dup.scalars().first()
        if existente and not body.forzar:
            raise HTTPException(
                status_code=409,
                detail=f"Ya existe una entrega para '{body.num_entrega or body.orden}' "
                       f"(folio {existente.id_entrega}, sistema {existente.sistema}). "
                       f"Si es correcto, confirma para registrarla de todas formas."
            )

    id_e = _gen_id_entrega(body.sistema)
    for _extra in range(1, 60):   # dos altas en el mismo segundo (p. ej. dos PDFs seguidos) ya no chocan
        if not (await db.execute(select(Entrega.id_entrega).where(Entrega.id_entrega == id_e))).first():
            break
        id_e = _gen_id_entrega(body.sistema, _extra)
    entrega = Entrega(
        id_entrega     = id_e,
        num_entrega    = body.num_entrega,
        sistema        = body.sistema,
        nombre_cliente = body.nombre_cliente,
        rfc_cliente    = body.rfc_cliente,
        direccion      = body.direccion,
        orden          = body.orden,
        fecha_entrega  = body.fecha_entrega,
        comercializador= body.comercializador,
        sucursal       = body.sucursal,
        fuente         = body.fuente,
        creado_por     = user["sub"]
    )
    db.add(entrega)
    for i, p in enumerate(body.productos, 1):
        cant = p.cantidad_total
        db.add(Producto(
            id_producto        = _gen_id_prod(id_e, i),
            id_entrega         = id_e,
            clave              = p.clave.strip().upper(),
            descripcion        = p.descripcion,
            cantidad_total     = cant,
            cantidad_asignada  = 0,
            cantidad_pendiente = cant,
            unidad             = p.unidad,
            es_extension       = p.es_extension
        ))
    # Empaques adicionales declarados en el catalogo (extension / adicional / accesorio): se crean solos
    creados = await _crear_adicionales_catalogo(db, id_e, body.productos)
    await db.commit()
    return {"ok": True, "id_entrega": id_e, "total": len(body.productos), "adicionales_creados": creados}

# ── PROCESAR PDF ──────────────────────────────────────────────
@router.post("/pdf")
async def procesar_pdf(
    archivo:   UploadFile = File(...),
    sistema:   str = "CS",
    comercializador: str = "",
    forzar:    bool = False,
    db:        AsyncSession = Depends(get_db),
    user:      dict = Depends(get_current_user)
):
    contenido = await archivo.read()
    from parsers.ecor import parsear_ecor
    from parsers.sap_raiker import parsear_sap_raiker
    from parsers.traspaso_raiker import parsear_traspaso_raiker
    from parsers.factura_ecor import parsear_factura_ecor
    from parsers.sap_transaccion import parsear_sap_transaccion
    from parsers.tdk_entrega import parsear_tdk_entrega
    from parsers.sap_lotes import parsear_sap_lotes
    from parsers.detector import detectar_tipo

    texto = _extraer_texto_pdf(contenido)
    tipo  = detectar_tipo(texto)

    if tipo == "SAP_RAIKER":
        datos = parsear_sap_raiker(texto, archivo.filename)
    elif tipo == "TRASPASO_RAIKER":
        datos = parsear_traspaso_raiker(texto)
    elif tipo == "FACTURA_ECOR":
        datos = parsear_factura_ecor(texto)
    elif tipo == "SAP_TRANSACCION":
        datos = parsear_sap_transaccion(texto)
    elif tipo == "TDK_ENTREGA":
        datos = parsear_tdk_entrega(texto)
    elif tipo == "SAP_LOTES":
        datos = parsear_sap_lotes(texto)
    else:
        datos = parsear_ecor(texto)

    if not datos.get("productos"):
        raise HTTPException(status_code=422, detail="No se encontraron productos en el PDF")

    datos["sistema"]  = sistema
    datos["fuente"]   = "pdf"
    datos["comercializador"] = datos.get("comercializador") or comercializador
    datos["forzar"]   = forzar
    avisos = datos.pop("avisos", []) or []
    body = EntregaIn(**datos)
    res = await crear_entrega(body, db, user)
    res["avisos"] = avisos
    res["total_piezas"] = sum(p.cantidad_total for p in body.productos)
    return res

# ── EXTENSION DE SKU (empaque fisico separado) ────────────────
@router.post("/{id_entrega}/productos/{id_producto}/extension")
async def agregar_extension(
    id_entrega:  str,
    id_producto: str,
    body:        ExtensionIn,
    db:          AsyncSession = Depends(get_db),
    user:        dict = Depends(get_current_user)
):
    result = await db.execute(select(Producto).where(Producto.id_producto == id_producto, Producto.id_entrega == id_entrega))
    original = result.scalar_one_or_none()
    if not original:
        raise HTTPException(status_code=404, detail="Producto original no encontrado")
    cant = body.cantidad or 1

    existentes = await db.execute(
        select(func.count(Producto.id_producto)).where(Producto.id_producto.like(f"{id_producto}-EXT%"))
    )
    num_ext = (existentes.scalar() or 0) + 1
    id_ext  = f"{id_producto}-EXT{num_ext}"

    db.add(Producto(
        id_producto=id_ext, id_entrega=id_entrega,
        clave=f"{original.clave} (EXT{num_ext})",
        descripcion=f"{original.descripcion} - Extension/empaque adicional",
        cantidad_total=cant, cantidad_asignada=0, cantidad_pendiente=cant,
        unidad=original.unidad
    ))
    await db.commit()
    return {"ok": True, "id_producto": id_ext, "clave": f"{original.clave} (EXT{num_ext})"}

# ── ACTUALIZAR SUCURSAL / COMERCIALIZADOR DE LA ENTREGA ───────
@router.patch("/{id_entrega}")
async def actualizar_entrega(
    id_entrega: str,
    body:       ActualizarEntregaIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")
    if body.sucursal is not None:
        entrega.sucursal = body.sucursal
    if body.comercializador is not None:
        entrega.comercializador = body.comercializador
    if body.direccion is not None:
        entrega.direccion = body.direccion
    if body.nombre_cliente is not None:
        entrega.nombre_cliente = body.nombre_cliente
    await db.commit()
    return {"ok": True}

# ── MARCAR ENTREGA COMPLETADA ─────────────────────────────────
@router.post("/{id_entrega}/completar")
async def completar_entrega(
    id_entrega: str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")
    entrega.estatus = EstatusEntrega.completada
    await db.commit()
    return {"ok": True}

# ── REABRIR ENTREGA (solo Gerente/Admin) ────────────────────────
@router.post("/{id_entrega}/reabrir")
async def reabrir_entrega(
    id_entrega: str,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(require_roles("admin", "gerente"))
):
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")
    entrega.estatus = "pendiente"
    await db.commit()
    return {"ok": True}

# ── SOLICITAR CAMBIO DE SISTEMA (TAR/CS/MIX) ────────────────────
@router.post("/{id_entrega}/solicitar-cambio-sistema")
async def solicitar_cambio_sistema(
    id_entrega: str,
    body:       CambioSistemaIn,
    db:         AsyncSession = Depends(get_db),
    user:       dict = Depends(get_current_user)
):
    if body.sistema_nuevo not in ("TAR", "CS", "MIX"):
        raise HTTPException(status_code=400, detail="Sistema invalido")
    if not (body.motivo or "").strip():
        raise HTTPException(status_code=400, detail="Escribe el motivo de la correccion")

    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")
    if entrega.sistema == body.sistema_nuevo:
        raise HTTPException(status_code=400, detail="La entrega ya esta clasificada como " + body.sistema_nuevo)

    sistema_anterior = entrega.sistema

    if user.get("rol") in ("admin", "gerente"):
        # Admin/Gerente aplican el cambio directo, queda registrado igual
        entrega.sistema = body.sistema_nuevo
        db.add(SolicitudCambioSistema(
            id=_gen_id_cambio(), id_entrega=id_entrega, num_entrega=entrega.num_entrega,
            sistema_actual=sistema_anterior, sistema_nuevo=body.sistema_nuevo,
            motivo=body.motivo.strip(), solicitado_por=user["sub"],
            estatus="aprobada", autorizado_por=user["sub"], fecha_resolucion=datetime.utcnow()
        ))
        db.add(LogAcceso(usuario=user["sub"], accion="CAMBIO_SISTEMA",
                          detalle=f"{id_entrega}: {sistema_anterior} -> {body.sistema_nuevo} — {body.motivo.strip()}", exito=True))
        await db.commit()
        return {"ok": True, "aplicado": True}

    # Operador: solo puede solicitar, requiere autorizacion
    pendiente = await db.execute(
        select(SolicitudCambioSistema).where(
            SolicitudCambioSistema.id_entrega == id_entrega,
            SolicitudCambioSistema.estatus == "pendiente"
        )
    )
    if pendiente.scalars().first():
        raise HTTPException(status_code=403, detail="Ya existe una solicitud de cambio pendiente para esta entrega.")

    db.add(SolicitudCambioSistema(
        id=_gen_id_cambio(), id_entrega=id_entrega, num_entrega=entrega.num_entrega,
        sistema_actual=sistema_anterior, sistema_nuevo=body.sistema_nuevo,
        motivo=body.motivo.strip(), solicitado_por=user["sub"], estatus="pendiente"
    ))
    await db.commit()
    raise HTTPException(status_code=403, detail="Solicitud enviada. Debe ser autorizada por un Gerente.")
