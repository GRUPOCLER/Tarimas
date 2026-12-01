"""Helpers, esquemas (Pydantic) y serializadores compartidos por los routers de entregas (crud, tarimas, impresion)."""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Header

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import select, func, delete

from sqlalchemy.exc import IntegrityError

from pydantic import BaseModel

from typing import Optional, List

from datetime import datetime, timedelta

import io, re, time, uuid, json

from database import get_db

from routers.guias import guias_de
from models.models import Entrega, Producto, Tarima, DetalleTarima, SistemaEnum, EstatusEntrega, LogAcceso, SolicitudReimpresion, SolicitudCambioSistema, CatalogoItem

from services.auth import verificar_token

from services.comunes import require_roles as _require_roles

from services.comunes import iso as _iso

# ── DEPENDENCIA DE AUTH ──────────────────────────────────────
from services.permisos import acceso_modulo


# ── REMITENTE POR COMERCIALIZADOR (para etiquetas) ────────────
REMITENTE_MAP = {
    "ECOR":   "EQUIPOS COREANOS SA DE CV",
    "Raiker": "AGROINDUSTRIAS RAIKER SA DE CV",
    "TDK":    "TDK INTERNATIONAL SA DE CV",
    "Korei":  "WORLD KOREI CORPORATION SA DE CV",
}

REMITENTE_DEFAULT = "GRUPO CLER"

_RE_EXT = re.compile(r"\s*\(EXT\d+\)\s*$", re.I)

def _sku_base(clave: str) -> str:
    """'RKD52 (EXT1)' -> 'RKD52'. Las extensiones se cruzan con el catalogo por su SKU base
    (asi heredan las piezas por caja master)."""
    return _RE_EXT.sub("", (clave or "").strip()).upper()

def _es_ext(clave: str) -> bool:
    return bool(_RE_EXT.search(clave or ""))

def _remitente(comercializador: str) -> str:
    """Razon social segun la empresa que genera la entrega. Sin distinguir
    mayusculas ni espacios ('RAIKER', 'raiker ' y 'Raiker' dan lo mismo).
    Si la empresa no esta en el mapa, se muestra tal cual en vez de 'GRUPO CLER'."""
    c = (comercializador or "").strip()
    if not c:
        return REMITENTE_DEFAULT
    mapa = {k.lower(): v for k, v in REMITENTE_MAP.items()}
    if c.lower() in mapa:
        return mapa[c.lower()]
    for k, v in mapa.items():          # ej. 'Raiker Agroindustrias' contiene 'raiker'
        if k in c.lower():
            return v
    return c.upper()

def _barcode_url(data: str, height: int = 50) -> str:
    import urllib.parse
    return (
        "https://barcode.tec-it.com/barcode.ashx?data="
        + urllib.parse.quote(data)
        + f"&code=Code128&dpi=200&unit=Fit&width=280&height={height}&quiet=0&color=%23000000"
    )

get_current_user = acceso_modulo("embarques")

def require_roles(*roles):
    return _require_roles(get_current_user, *roles, msg='No tienes permisos para esta accion. Se requiere autorizacion de un Gerente.')

# ── SCHEMAS ───────────────────────────────────────────────────
class ProductoIn(BaseModel):
    clave:          str
    descripcion:    str
    cantidad_total: int
    unidad:         str = "PZA"
    es_extension:   bool = False

class EntregaIn(BaseModel):
    sistema:        str  # TAR | CS | MIX
    num_entrega:    str
    nombre_cliente: str
    rfc_cliente:    Optional[str] = ""
    direccion:      Optional[str] = ""
    orden:          Optional[str] = ""
    fecha_entrega:  Optional[str] = ""
    comercializador:Optional[str] = ""
    sucursal:       Optional[str] = ""
    fuente:         Optional[str] = "manual"
    forzar:         Optional[bool] = False  # si True, ignora el candado de folio duplicado
    productos:      List[ProductoIn]

class EliminarEntregaIn(BaseModel):
    motivo: str

class CrearTarimaIn(BaseModel):
    peso_palet_kg: Optional[float] = 0
    tipo_bulto: Optional[str] = "tarima"  # "tarima" | "caja"
    ids_entregas_fusionadas: Optional[List[str]] = None  # 2+ ids del mismo cliente

class FusionDetalleIn(BaseModel):
    ids_entregas: List[str]

class AsignacionIn(BaseModel):
    id_producto: str
    cantidad:    int

class AsignarLoteIn(BaseModel):
    asignaciones: List[AsignacionIn]

class CerrarTarimaIn(BaseModel):
    categoria: Optional[str] = ""
    notas:     Optional[str] = ""
    largo_cm:  Optional[float] = 0
    ancho_cm:  Optional[float] = 0
    alto_cm:   Optional[float] = 0

class DimensionesIn(BaseModel):
    largo_cm: float = 0
    ancho_cm: float = 0
    alto_cm:  float = 0

class MarcarImpresoIn(BaseModel):
    motivo: Optional[str] = None

class CambioSistemaIn(BaseModel):
    sistema_nuevo: str
    motivo: str

class ExtensionIn(BaseModel):
    cantidad: int

class ActualizarEntregaIn(BaseModel):
    sucursal:        Optional[str] = None
    comercializador: Optional[str] = None
    direccion:       Optional[str] = None
    nombre_cliente:  Optional[str] = None

# ── HELPERS ───────────────────────────────────────────────────
def _gen_id_entrega(sistema: str, extra_seg: int = 0) -> str:
    # extra_seg: si dos entregas se crean en el mismo segundo se desplaza el sello para no chocar con la llave primaria
    ts = (datetime.now() + timedelta(seconds=extra_seg)).strftime("%y%m%d%H%M%S")
    return f"{sistema}-{ts}"

def _gen_id_prod(id_entrega: str, idx: int) -> str:
    return f"{id_entrega}-P{idx:03d}"

def _gen_id_tarima(id_entrega: str, idx: int) -> str:
    return f"{id_entrega}-T{idx:03d}"

def _gen_id_detalle(id_tarima: str) -> str:
    return f"{id_tarima}-D{uuid.uuid4().hex[:8]}"

def _numero_tarima(id_tarima: str) -> int:
    m = re.search(r"-T(\d+)$", id_tarima)
    return int(m.group(1)) if m else 1

def _mapa_numeros_secuenciales(tarimas: list) -> dict:
    """Numera las tarimas/cajas 1, 2, 3... segun su orden real de creacion
    entre las que siguen existiendo — si se borro una en medio, no deja
    hueco (nunca muestra 1, 3, 4 por una eliminada)."""
    ordenadas = sorted(tarimas, key=lambda t: t.fecha_creacion or datetime.min)
    return {t.id_tarima: i + 1 for i, t in enumerate(ordenadas)}

async def _crear_adicionales_catalogo(db, id_e: str, productos) -> list:
    """Por cada producto cuyo SKU tenga empaques adicionales activos en el catalogo, agrega esas lineas a la entrega
    (misma mecanica que la extension manual: clave 'SKU (EXTn)', pendiente por asignar a una tarima)."""
    from models.models import CatalogoAdicional
    bases = {_sku_base(p.clave) for p in productos if p.clave and not p.es_extension}
    if not bases:
        return []
    r = await db.execute(select(CatalogoAdicional).where(CatalogoAdicional.sku_base.in_(list(bases)), CatalogoAdicional.activo == True)  # noqa: E712
                         .order_by(CatalogoAdicional.creado_en))
    por_sku = {}
    for a in r.scalars():
        por_sku.setdefault(a.sku_base, []).append(a)
    # si la entrega ya trae sus propias extensiones de un SKU, no se duplican
    ya_traen = {_sku_base(p.clave) for p in productos if p.clave and p.es_extension}
    creados = []
    for i, p in enumerate(productos, 1):
        if not p.clave or p.es_extension:
            continue
        base = _sku_base(p.clave)
        if base in ya_traen:
            continue
        id_p = _gen_id_prod(id_e, i)
        for n, a in enumerate(por_sku.get(base, []), 1):
            cant = max(1, int(p.cantidad_total or 0) * (a.cantidad_por_equipo or 1))
            clave = f"{p.clave.strip().upper()} (EXT{n})"
            db.add(Producto(
                id_producto=f"{id_p}-EXT{n}", id_entrega=id_e, clave=clave,
                descripcion=f"{p.descripcion or ''} - {a.nombre}",
                cantidad_total=cant, cantidad_asignada=0, cantidad_pendiente=cant,
                unidad=p.unidad, es_extension=True))
            creados.append({"clave": clave, "nombre": a.nombre, "tipo": a.tipo, "cantidad": cant, "corresponde_a": a.corresponde_a})
    return creados

def _extraer_texto_pdf(contenido: bytes) -> str:
    import pdfplumber, io
    texto = ""
    with pdfplumber.open(io.BytesIO(contenido)) as pdf:
        for page in pdf.pages:
            texto += (page.extract_text() or "") + "\n"
    return texto

# ── FUSION DE ENTREGAS (mismo cliente) ──────────────────────────
async def _tarimas_relacionadas(db: AsyncSession, id_entrega: str):
    """Tarimas propias de la entrega + tarimas fusionadas que la incluyen."""
    propias = await db.execute(select(Tarima).where(Tarima.id_entrega == id_entrega))
    resultado = {t.id_tarima: t for t in propias.scalars()}
    con_fusion = await db.execute(select(Tarima).where(Tarima.ids_entregas_fusionadas.is_not(None)))
    for t in con_fusion.scalars():
        if id_entrega in (t.ids_entregas_fusionadas or "").split(","):
            resultado[t.id_tarima] = t
    return list(resultado.values())

# ── LISTA DE EMPAQUE (packing list) ─────────────────────────────
async def _armar_packing(db: AsyncSession, id_entrega: str, seleccion: Optional[dict] = None) -> dict:
    """Arma la lista de empaque. Si `seleccion` viene (lista PARCIAL), solo incluye
    {"tarimas": [id_tarima...], "sueltos": {id_producto: cantidad}}."""
    result = await db.execute(select(Entrega).where(Entrega.id_entrega == id_entrega))
    entrega = result.scalar_one_or_none()
    if not entrega:
        raise HTTPException(status_code=404, detail="Entrega no encontrada")

    tarimas_todas = await _tarimas_relacionadas(db, id_entrega)
    tarimas = [t for t in tarimas_todas if t.estatus == "cerrada"]

    ids_involucrados = {id_entrega}
    for t in tarimas_todas:
        ids_involucrados.add(t.id_entrega)
        if t.ids_entregas_fusionadas:
            ids_involucrados |= set(t.ids_entregas_fusionadas.split(","))

    entregas_r = await db.execute(select(Entrega).where(Entrega.id_entrega.in_(list(ids_involucrados))))
    entregas_involucradas = [_serializar_entrega(e) for e in entregas_r.scalars()]
    es_fusion = len(entregas_involucradas) > 1

    tarimas_ids = [t.id_tarima for t in tarimas]
    detalles_r = await db.execute(
        select(DetalleTarima).where(DetalleTarima.id_tarima.in_(tarimas_ids))
    ) if tarimas_ids else None
    detalles_todos = list(detalles_r.scalars()) if detalles_r else []
    detalles_omit = {}
    for d in detalles_todos:
        detalles_omit.setdefault(d.id_tarima, []).append(d)
    detalles = detalles_todos

    tarimas_ordenadas = sorted(tarimas, key=lambda x: _numero_tarima(x.id_tarima))
    # numeracion ORIGINAL de las tarimas (la de sus etiquetas ya impresas)
    mapa_num_packing = _mapa_numeros_secuenciales(tarimas_ordenadas)
    if seleccion is not None:
        sel_t = set(seleccion.get("tarimas") or [])
        tarimas_ordenadas = [t for t in tarimas_ordenadas if t.id_tarima in sel_t]
    total_tarimas_cerradas = len(tarimas_ordenadas)

    # Productos sueltos (sin tarima): en CS son todos; en MIX solo lo pendiente
    prods_r = await db.execute(select(Producto).where(Producto.id_entrega.in_(list(ids_involucrados))))
    todos_prods = list(prods_r.scalars())
    if entrega.sistema == "CS":
        sueltos_prods = [p for p in todos_prods if p.cantidad_total > 0]
    else:
        sueltos_prods = [p for p in todos_prods
                          if (p.cantidad_pendiente if p.cantidad_pendiente is not None else p.cantidad_total) > 0]

    sueltos_completos = list(sueltos_prods)          # para calcular lo omitido en una parcial
    cant_sel = {}
    if seleccion is not None:
        cant_sel = {k: int(v) for k, v in (seleccion.get("sueltos") or {}).items()}
        sueltos_prods = [p for p in sueltos_prods if p.id_producto in cant_sel]

    # Numeracion combinada: en MIX, tarimas ocupan 1..T y sueltos continuan T+1..T+S
    es_mix = entrega.sistema == "MIX"
    offset_sueltos = total_tarimas_cerradas if es_mix else 0
    total_bultos = total_tarimas_cerradas if not es_mix and entrega.sistema == "TAR" else \
                   len(sueltos_prods) if entrega.sistema == "CS" else \
                   total_tarimas_cerradas + len(sueltos_prods)

    # Cruzar con catalogo para peso por producto — tanto lo que va en
    # tarima/caja como lo suelto
    claves_todas = set()
    for d in detalles:
        if d.clave: claves_todas.add(d.clave.strip().upper())
    for p in sueltos_prods:
        if p.clave: claves_todas.add(p.clave.strip().upper())
    pesos_map = {}
    if claves_todas:
        cat_r3 = await db.execute(select(CatalogoItem).where(CatalogoItem.sku.in_(list(claves_todas))))
        for c in cat_r3.scalars():
            pesos_map[c.sku] = c.peso_unit or 0

    tarimas_data = []
    peso_mercancia_total = 0.0
    for idx_b, t in enumerate(tarimas_ordenadas, 1):
        det = [d for d in detalles if d.id_tarima == t.id_tarima]
        piezas = sum(d.cantidad_asignada for d in det)
        peso_contenido = round(sum(pesos_map.get((d.clave or "").strip().upper(), 0) * d.cantidad_asignada for d in det), 3)
        peso_mercancia_total += peso_contenido
        tarimas_data.append({
            "id_tarima":     t.id_tarima,
            "numero_tarima": mapa_num_packing[t.id_tarima],
            "numero_bulto":  idx_b,
            "total_bultos":  total_bultos,
            "tipo_bulto":    t.tipo_bulto or "tarima",
            "estatus":       t.estatus,
            "peso_palet_kg": t.peso_palet_kg or 0,
            "peso_neto_kg":  peso_contenido,
            "peso_bruto_kg": round((t.peso_palet_kg or 0) + peso_contenido, 3),
            "largo_cm":      t.largo_cm or 0,
            "ancho_cm":      t.ancho_cm or 0,
            "alto_cm":       t.alto_cm or 0,
            "total_piezas":  piezas,
            "productos":     [
                {**_ser_detalle(d), "peso_kg": round(pesos_map.get((d.clave or "").strip().upper(), 0) * d.cantidad_asignada, 3)}
                for d in det
            ],
        })

    sueltos_data = []
    for i, p in enumerate(sueltos_prods, 1):
        s = _ser_prod(p)
        s["numero_bulto"] = offset_sueltos + i
        s["total_bultos"] = total_bultos
        cant_p = cant_sel.get(p.id_producto) if seleccion is not None else \
                 (s.get("cantidad_pendiente") if entrega.sistema != "CS" else s.get("cantidad_total"))
        s["cantidad_envio"] = cant_p
        peso_p = round(pesos_map.get((p.clave or "").strip().upper(), 0) * (cant_p or 0), 3)
        s["peso_kg"] = peso_p
        peso_mercancia_total += peso_p
        sueltos_data.append(s)

    if not tarimas_data and not sueltos_data:
        raise HTTPException(status_code=404, detail="No hay productos ni tarimas cerradas para generar la lista de empaque")

    total_piezas_sueltos = sum(
        (p["cantidad_envio"] or 0) for p in sueltos_data
    )

    folio_limpio = re.sub(r"[^A-Z0-9\-]", "", (entrega.num_entrega or id_entrega).upper())

    resultado = {
        "guias":                await guias_de(db, [entrega.orden, entrega.num_entrega] + [x for e in entregas_involucradas for x in (e["orden"], e["num_entrega"])]),
        "entrega":              _serializar_entrega(entrega),
        "es_fusion":            es_fusion,
        "es_mix":               es_mix,
        "entregas_involucradas":entregas_involucradas,
        "remitente":            _remitente(entrega.comercializador),
        "tarimas":              tarimas_data,
        "sueltos":              sueltos_data,
        "total_bultos":         total_bultos,
        "total_piezas":         sum(t["total_piezas"] for t in tarimas_data) + total_piezas_sueltos,
        "total_piezas_sueltos": total_piezas_sueltos,
        "peso_palet_total_kg":  round(sum(t["peso_palet_kg"] for t in tarimas_data), 2),
        "peso_mercancia_kg":    round(peso_mercancia_total, 2),
        "peso_total_kg":        round(sum(t["peso_palet_kg"] for t in tarimas_data) + peso_mercancia_total, 2),
        "barcode_entrega":      folio_limpio,
        "barcode_entrega_url":  _barcode_url(folio_limpio),
        "es_parcial":           seleccion is not None,
    }
    if seleccion is not None:
        # Lo que NO viaja en este envio (queda documentado en la lista)
        omit_t = [t for t in tarimas_todas if t.estatus == "cerrada" and t.id_tarima not in set(seleccion.get("tarimas") or [])]
        omitidos = [{"tipo": "tarima", "referencia": t.id_tarima,
                     "piezas": sum(d.cantidad_asignada for d in detalles_omit.get(t.id_tarima, []))} for t in omit_t]
        for p in sueltos_completos:
            tot = p.cantidad_pendiente if (entrega.sistema != "CS" and p.cantidad_pendiente is not None) else p.cantidad_total
            env = cant_sel.get(p.id_producto, 0)
            if env < (tot or 0):
                omitidos.append({"tipo": "suelto", "referencia": p.clave, "descripcion": p.descripcion,
                                 "solicitado": tot, "enviado": env, "faltante": (tot or 0) - env})
        resultado["omitidos"] = omitidos
    return resultado

# ── REABRIR TARIMA (solo Gerente/Admin) ─────────────────────────
class SolicitarReaperturaIn(BaseModel):
    motivo: str

def _gen_id_cambio() -> str:
    return f"SC-{int(time.time()*1000) % 100000000}"

# ── MARCAR IMPRESION (bloquea reimpresion a Operador) ───────────
async def _controlar_impresion(db: AsyncSession, user: dict, veces_previas: int, motivo: str,
                                tipo: str, referencia: str, id_entrega: str, num_entrega: str) -> bool:
    """Primera impresion: libre para cualquiera.
    Reimpresion:
      - Admin/Gerente: pueden reimprimir directo, con motivo obligatorio (queda en bitacora).
      - Operador: no puede reimprimir directo. Si ya tiene una solicitud APROBADA
        para este mismo documento, se le permite (y se consume). Si no, se crea
        una solicitud PENDIENTE con su motivo y se le informa que debe esperar
        autorizacion de un Gerente.
    """
    if veces_previas == 0:
        return True

    if user.get("rol") in ("admin", "gerente"):
        if not (motivo or "").strip():
            raise HTTPException(status_code=400, detail="Debes indicar un motivo para justificar la reimpresion.")
        ahora = datetime.utcnow()
        db.add(LogAcceso(
            usuario=user["sub"], accion=f"REIMPRESION_{tipo}",
            detalle=f"{referencia} — motivo: {motivo.strip()}", exito=True
        ))
        db.add(SolicitudReimpresion(
            id=_gen_id_solicitud(), tipo=tipo, id_entrega=id_entrega, referencia=referencia,
            num_entrega=num_entrega, motivo=motivo.strip(), solicitado_por=user["sub"],
            estatus="aprobada", autorizado_por=user["sub"], fecha_resolucion=ahora
        ))
        return True

    # Operador
    aprobada = await db.execute(
        select(SolicitudReimpresion).where(
            SolicitudReimpresion.tipo == tipo,
            SolicitudReimpresion.referencia == referencia,
            SolicitudReimpresion.solicitado_por == user["sub"],
            SolicitudReimpresion.estatus == "aprobada"
        )
    )
    sol_aprobada = aprobada.scalars().first()
    if sol_aprobada:
        sol_aprobada.estatus = "usada"
        return True

    pendiente = await db.execute(
        select(SolicitudReimpresion).where(
            SolicitudReimpresion.tipo == tipo,
            SolicitudReimpresion.referencia == referencia,
            SolicitudReimpresion.solicitado_por == user["sub"],
            SolicitudReimpresion.estatus == "pendiente"
        )
    )
    if pendiente.scalars().first():
        raise HTTPException(status_code=403, detail="Ya existe una solicitud pendiente de autorizacion para este documento.")

    rechazada = await db.execute(
        select(SolicitudReimpresion).where(
            SolicitudReimpresion.tipo == tipo,
            SolicitudReimpresion.referencia == referencia,
            SolicitudReimpresion.solicitado_por == user["sub"],
            SolicitudReimpresion.estatus == "rechazada"
        ).order_by(SolicitudReimpresion.fecha_resolucion.desc())
    )
    sol_rechazada = rechazada.scalars().first()
    if sol_rechazada and not (motivo or "").strip():
        raise HTTPException(
            status_code=403,
            detail=f"Tu solicitud anterior fue rechazada" +
                   (f" ({sol_rechazada.comentario_resolucion})" if sol_rechazada.comentario_resolucion else "") +
                   ". Escribe un nuevo motivo para volver a solicitar."
        )

    if not (motivo or "").strip():
        raise HTTPException(status_code=400, detail="Escribe el motivo de la reimpresion para enviar la solicitud.")

    db.add(SolicitudReimpresion(
        id=_gen_id_solicitud(), tipo=tipo, id_entrega=id_entrega, referencia=referencia,
        num_entrega=num_entrega, motivo=motivo.strip(), solicitado_por=user["sub"], estatus="pendiente"
    ))
    await db.commit()
    raise HTTPException(status_code=403, detail="Solicitud enviada. Debe ser autorizada por un Gerente antes de imprimir.")

def _gen_id_solicitud() -> str:
    # uuid: evita IDs repetidos cuando se crean varias solicitudes en el mismo milisegundo
    return f"SR-{uuid.uuid4().hex[:14]}"

class MarcarImpresoLoteIn(BaseModel):
    ids_tarimas: List[str]
    motivo: Optional[str] = None

# ── LISTA DE EMPAQUE PARCIAL (requiere autorizacion de un Gerente) ──
class SueltoParcialIn(BaseModel):
    id_producto: str
    cantidad: int

class PackingParcialIn(BaseModel):
    tarimas: List[str] = []
    sueltos: List[SueltoParcialIn] = []
    motivo: str

def _resumen_parcial(sel: dict) -> str:
    return f"{len(sel.get('tarimas') or [])} bulto(s) agrupado(s), {len(sel.get('sueltos') or {})} linea(s) suelta(s)"

async def _solicitud_parcial(db: AsyncSession, id_entrega: str, id_sol: str, user: dict) -> SolicitudReimpresion:
    r = await db.execute(select(SolicitudReimpresion).where(
        SolicitudReimpresion.id == id_sol, SolicitudReimpresion.tipo == "PACKING_PARCIAL",
        SolicitudReimpresion.id_entrega == id_entrega))
    x = r.scalar_one_or_none()
    if not x:
        raise HTTPException(status_code=404, detail="Lista parcial no encontrada")
    es_jefe = user.get("rol") in ("admin", "gerente")
    if not es_jefe and x.solicitado_por != user["sub"]:
        raise HTTPException(status_code=403, detail="Esta lista parcial la solicito otro usuario")
    if x.estatus == "pendiente":
        raise HTTPException(status_code=403, detail="Esta lista parcial aun espera la autorizacion de un Gerente")
    if x.estatus == "rechazada":
        raise HTTPException(status_code=403, detail="Esta lista parcial fue rechazada" +
                            (f": {x.comentario_resolucion}" if x.comentario_resolucion else ""))
    return x

# ── SERIALIZERS ───────────────────────────────────────────────
def _serializar_entrega(e: Entrega) -> dict:
    return {
        "id_entrega":     e.id_entrega,
        "num_entrega":    e.num_entrega,
        "sistema":        e.sistema,
        "nombre_cliente": e.nombre_cliente,
        "direccion":      e.direccion,
        "orden":          e.orden,
        "fecha_entrega":  e.fecha_entrega,
        "fecha_creacion": str(e.fecha_creacion or ""),
        "estatus":        e.estatus,
        "comercializador":e.comercializador,
        "sucursal":       e.sucursal,
        "fuente":         e.fuente,
        "etiquetas_sueltas_impresas_veces": e.etiquetas_sueltas_impresas_veces or 0,
        "packing_impreso_veces":            e.packing_impreso_veces or 0,
        "packing_primera_en":               _iso(e.packing_primera_en),
        "packing_ultima_en":                _iso(e.packing_ultima_en),
        "packing_ultima_por":               e.packing_ultima_por,
    }

def _ser_prod(p: Producto) -> dict:
    return {
        "id_producto":        p.id_producto,
        "id_entrega":         p.id_entrega,
        "clave":              p.clave,
        "descripcion":        p.descripcion,
        "cantidad_total":     p.cantidad_total,
        "cantidad_asignada":  p.cantidad_asignada or 0,
        "cantidad_pendiente": p.cantidad_pendiente if p.cantidad_pendiente is not None else p.cantidad_total,
        "unidad":             p.unidad,
        "es_extension":       p.es_extension,
    }

def _ser_detalle(d: DetalleTarima) -> dict:
    return {
        "id_detalle":        d.id_detalle,
        "id_tarima":         d.id_tarima,
        "id_producto":       d.id_producto,
        "clave":             d.clave,
        "descripcion":       d.descripcion,
        "cantidad_asignada": d.cantidad_asignada,
        "unidad":            d.unidad,
    }

def _ser_tarima(t: Tarima, detalles: list = None, numero_secuencial: int = None) -> dict:
    return {
        "id_tarima":      t.id_tarima,
        "id_entrega":     t.id_entrega,
        "numero_tarima":  numero_secuencial if numero_secuencial is not None else _numero_tarima(t.id_tarima),
        "estatus":        t.estatus,
        "fecha_creacion": str(t.fecha_creacion or ""),
        "fecha_cierre":   str(t.fecha_cierre or ""),
        "comentario":     t.comentario,
        "cerrado_por":    t.cerrado_por,
        "peso_palet_kg":  t.peso_palet_kg or 0,
        "largo_cm":       t.largo_cm or 0,
        "ancho_cm":       t.ancho_cm or 0,
        "alto_cm":        t.alto_cm or 0,
        "tipo_bulto":     t.tipo_bulto or "tarima",
        "impresa_veces":  t.impresa_veces or 0,
        "productos":      [_ser_detalle(d) for d in (detalles or [])],
    }
