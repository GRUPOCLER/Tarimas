from sqlalchemy import Column, String, Integer, Float, DateTime, Boolean, Text, ForeignKey, text, LargeBinary, UniqueConstraint
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
import enum, uuid
from database import Base

def gen_id():
    return str(uuid.uuid4())[:8].upper()

class RolEnum(str, enum.Enum):
    admin  = "admin"
    editor = "editor"

class SistemaEnum(str, enum.Enum):
    tarimas     = "TAR"
    carga_suelta= "CS"
    mixta       = "MIX"

class EstatusEntrega(str, enum.Enum):
    pendiente  = "pendiente"
    completada = "completada"

# ── USUARIOS ─────────────────────────────────────────────────
class Usuario(Base):
    __tablename__ = "usuarios"
    id             = Column(String, primary_key=True, default=gen_id)
    usuario        = Column(String(50), unique=True, nullable=False, index=True)
    email          = Column(String(120), nullable=True, index=True)
    password_hash  = Column(String(64), nullable=False)
    rol            = Column(String(20), default="operador")  # admin | gerente | operador
    activo         = Column(Boolean, default=True)
    nombre_display = Column(String(100))
    ultimo_acceso  = Column(DateTime)
    creado_en      = Column(DateTime, server_default=func.now())

# ── ENTREGAS ──────────────────────────────────────────────────
class Entrega(Base):
    __tablename__ = "entregas"
    id_entrega     = Column(String(20), primary_key=True)
    num_entrega    = Column(String(60), index=True)
    sistema        = Column(String(20), nullable=False)   # TAR | CS | MIX
    nombre_cliente = Column(String(200))
    rfc_cliente    = Column(String(20))
    direccion      = Column(Text)
    orden          = Column(String(40), index=True)   # OV Odoo
    fecha_entrega  = Column(String(20))
    fecha_creacion = Column(DateTime, server_default=func.now())
    estatus        = Column(String(20), default="pendiente")  # pendiente | completada
    comercializador= Column(String(40))
    sucursal       = Column(String(60))
    fuente         = Column(String(20), default="pdf") # pdf | odoo | manual
    creado_por     = Column(String(50))
    etiquetas_sueltas_impresas_veces = Column(Integer, default=0)
    packing_impreso_veces            = Column(Integer, default=0)
    # Fechas de impresion (UTC) de etiquetas sueltas y lista de empaque
    sueltas_primera_en  = Column(DateTime, nullable=True)
    sueltas_ultima_en   = Column(DateTime, nullable=True)
    sueltas_ultima_por  = Column(String(50), nullable=True)
    packing_primera_en  = Column(DateTime, nullable=True)
    packing_ultima_en   = Column(DateTime, nullable=True)
    packing_ultima_por  = Column(String(50), nullable=True)
    # Relaciones
    productos      = relationship("Producto", back_populates="entrega", cascade="all,delete")
    tarimas        = relationship("Tarima",   back_populates="entrega", cascade="all,delete")

# ── PRODUCTOS ─────────────────────────────────────────────────
class Producto(Base):
    __tablename__ = "productos"
    id_producto        = Column(String(30), primary_key=True)
    id_entrega         = Column(String(20), ForeignKey("entregas.id_entrega"), nullable=False)
    clave              = Column(String(40), index=True)
    descripcion        = Column(Text)
    cantidad_total     = Column(Integer, default=0)
    cantidad_asignada  = Column(Integer, default=0)
    cantidad_pendiente = Column(Integer, default=0)
    unidad             = Column(String(20), default="PZA")
    es_extension       = Column(Boolean, default=False)
    # Relaciones
    entrega            = relationship("Entrega", back_populates="productos")

# ── TARIMAS ───────────────────────────────────────────────────
class Tarima(Base):
    __tablename__ = "tarimas"
    id_tarima      = Column(String(30), primary_key=True)
    id_entrega     = Column(String(20), ForeignKey("entregas.id_entrega"), nullable=False)
    estatus        = Column(String(20), default="abierta")
    fecha_creacion = Column(DateTime, server_default=func.now())
    fecha_cierre   = Column(DateTime, nullable=True)
    comentario     = Column(Text)
    cerrado_por    = Column(String(50))
    peso_palet_kg  = Column(Float, default=0)
    largo_cm       = Column(Float, default=0)
    ancho_cm       = Column(Float, default=0)
    alto_cm        = Column(Float, default=0)
    tipo_bulto     = Column(String(10), default="tarima")  # "tarima" | "caja"
    ids_entregas_fusionadas = Column(Text, nullable=True)  # "ID1,ID2,ID3" — mismo cliente
    impresa_veces        = Column(Integer, default=0)
    primera_impresion_en = Column(DateTime, nullable=True)
    primera_impresion_por= Column(String(50), nullable=True)
    ultima_impresion_en  = Column(DateTime, nullable=True)
    ultima_impresion_por = Column(String(50), nullable=True)
    # Relaciones
    entrega        = relationship("Entrega", back_populates="tarimas")
    detalles       = relationship("DetalleTarima", back_populates="tarima", cascade="all,delete")

# ── DETALLE DE TARIMA — reparto de cantidades por SKU ──────────
class DetalleTarima(Base):
    __tablename__ = "detalle_tarimas"
    id_detalle        = Column(String(35), primary_key=True)
    id_tarima         = Column(String(30), ForeignKey("tarimas.id_tarima"), nullable=False, index=True)
    id_producto        = Column(String(30), ForeignKey("productos.id_producto"), nullable=False, index=True)
    clave              = Column(String(40))
    descripcion        = Column(Text)
    cantidad_asignada  = Column(Integer, default=0)
    unidad             = Column(String(20), default="PZA")
    fecha_asignacion   = Column(DateTime, server_default=func.now())
    # Relaciones
    tarima             = relationship("Tarima", back_populates="detalles")

# ── CATÁLOGO HMCK (cache local) ───────────────────────────────
class CatalogoItem(Base):
    __tablename__ = "catalogo"
    sku            = Column(String(40), primary_key=True)
    descripcion    = Column(Text)
    peso_unit      = Column(Float, default=0)
    lr_unit        = Column(Float, default=0)
    an_unit        = Column(Float, default=0)
    al_unit        = Column(Float, default=0)
    m3_unit        = Column(Float, default=0)
    cm_cant        = Column(Integer, default=0)
    cm_peso        = Column(Float, default=0)
    cm_lr          = Column(Float, default=0)
    cm_an          = Column(Float, default=0)
    cm_al          = Column(Float, default=0)
    cm_m3          = Column(Float, default=0)
    sat_codigo     = Column(String(20))
    sat_desc       = Column(Text)
    actualizado_en = Column(DateTime, server_default=func.now())
    # Gestion local: campos editados en la plataforma (JSON ["peso_unit", ...]); la hoja ya no los pisa
    linea          = Column(String(12))  # 'refaccion' | None (equipo)
    campos_manuales = Column(Text)
    origen          = Column(String(12), default="hoja")      # hoja | manual
    editado_por     = Column(String(50))
    editado_en      = Column(DateTime)
    # Fuente por campo: lo que dijo la hoja (JSON) y de donde sale el valor vigente (hoja | odoo | manual | sin_dato)
    valores_hoja    = Column(Text)
    fuentes         = Column(Text)


class CatalogoOdoo(Base):
    """Copia (solo lectura) de lo que Odoo tiene de cada producto: peso, volumen, medidas y empaques."""
    __tablename__ = "catalogo_odoo"
    sku            = Column(String(40), primary_key=True)
    encontrado     = Column(Boolean, default=False)
    odoo_id        = Column(Integer)
    datos          = Column(Text)          # JSON con los valores ya convertidos a kg / cm / m3
    sincronizado_en = Column(DateTime, server_default=func.now())


class CatalogoHistorial(Base):
    """Bitacora de cambios del catalogo (ediciones, altas, sincronizaciones, empaques adicionales)."""
    __tablename__ = "catalogo_historial"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    sku            = Column(String(40), index=True, nullable=False)
    campo          = Column(String(40))
    valor_anterior = Column(Text)
    valor_nuevo    = Column(Text)
    origen         = Column(String(12))     # manual | hoja | alta | adicional
    motivo         = Column(Text)
    usuario        = Column(String(50))
    creado_en      = Column(DateTime, server_default=func.now(), index=True)


class CatalogoAdicional(Base):
    """Empaque extra declarado para un SKU (extension, adicional o accesorio). Al cargar una entrega con ese SKU
    se crea solo, sin que el operador tenga que inventarlo."""
    __tablename__ = "catalogo_adicionales"
    id                  = Column(String(12), primary_key=True, default=gen_id)
    sku_base            = Column(String(40), index=True, nullable=False)
    tipo                = Column(String(20), default="extension")     # extension | adicional | accesorio
    nombre              = Column(String(120), nullable=False)
    corresponde_a       = Column(Text)                                 # a que corresponde (parte, funcion, proveedor...)
    cantidad_por_equipo = Column(Integer, default=1)
    peso_kg             = Column(Float, default=0)
    lr                  = Column(Float, default=0)
    an                  = Column(Float, default=0)
    al                  = Column(Float, default=0)
    activo              = Column(Boolean, default=True)
    creado_por          = Column(String(50))
    creado_en           = Column(DateTime, server_default=func.now())
    actualizado_en      = Column(DateTime, server_default=func.now())


# ── LOG DE ACCESOS ────────────────────────────────────────────
class LogAcceso(Base):
    __tablename__ = "log_accesos"
    id      = Column(Integer, primary_key=True, autoincrement=True)
    fecha   = Column(DateTime, server_default=func.now())  # UTC — fuente de verdad
    fecha_local = Column(DateTime, server_default=text("(now() AT TIME ZONE 'America/Mexico_City')"))  # hora Veracruz, solo para auditoria directa en BD
    usuario = Column(String(50))
    accion  = Column(String(50))
    detalle = Column(Text)
    exito   = Column(Boolean, default=True)

# ── SOLICITUDES DE REIMPRESION ──────────────────────────────────
class SolicitudReimpresion(Base):
    __tablename__ = "solicitudes_reimpresion"
    id                     = Column(String(35), primary_key=True)
    tipo                   = Column(String(20))   # TARIMA | SUELTAS | PACKING
    id_entrega             = Column(String(20), index=True)
    referencia             = Column(String(40))   # id_tarima o id_entrega, para mostrar
    num_entrega            = Column(String(60))   # folio, para mostrar sin joins
    motivo                 = Column(Text)
    solicitado_por         = Column(String(50))
    fecha_solicitud        = Column(DateTime, server_default=func.now())  # UTC — fuente de verdad
    fecha_solicitud_local  = Column(DateTime, server_default=text("(now() AT TIME ZONE 'America/Mexico_City')"))
    estatus                = Column(String(20), default="pendiente")  # pendiente | aprobada | rechazada | usada
    autorizado_por         = Column(String(50), nullable=True)
    fecha_resolucion       = Column(DateTime, nullable=True)
    comentario_resolucion  = Column(Text, nullable=True)
    datos_json             = Column(Text, nullable=True)  # PACKING_PARCIAL: seleccion de bultos/cantidades

# ── SOLICITUDES DE CAMBIO DE SISTEMA (TAR/CS/MIX) ───────────────
class SolicitudCambioSistema(Base):
    __tablename__ = "solicitudes_cambio_sistema"
    id                     = Column(String(35), primary_key=True)
    id_entrega             = Column(String(20), index=True)
    num_entrega            = Column(String(60))
    sistema_actual         = Column(String(10))
    sistema_nuevo          = Column(String(10))
    motivo                 = Column(Text)
    solicitado_por         = Column(String(50))
    fecha_solicitud        = Column(DateTime, server_default=func.now())  # UTC — fuente de verdad
    fecha_solicitud_local  = Column(DateTime, server_default=text("(now() AT TIME ZONE 'America/Mexico_City')"))
    estatus                = Column(String(20), default="pendiente")  # pendiente | aprobada | rechazada
    autorizado_por         = Column(String(50), nullable=True)
    fecha_resolucion       = Column(DateTime, nullable=True)
    comentario_resolucion  = Column(Text, nullable=True)

# ── ALMACENES DE TRASPASO CONFIGURADOS (destinos a vigilar en Odoo) ─
class AlmacenTraspaso(Base):
    __tablename__ = "almacenes_traspaso"
    id                 = Column(Integer, primary_key=True, autoincrement=True)
    odoo_warehouse_id  = Column(Integer, nullable=False)
    odoo_location_id   = Column(Integer, nullable=False)  # view_location_id, para el filtro child_of
    tipo               = Column(String(10), default="destino")  # "destino" | "origen"
    nombre             = Column(String(120))
    codigo             = Column(String(30))
    activo             = Column(Boolean, default=True)
    agregado_por       = Column(String(50))
    fecha_agregado     = Column(DateTime, server_default=func.now())

# ── ALMACENES AUTORIZADOS POR USUARIO (visibilidad de OVs/Traspasos) ─
class UsuarioAlmacen(Base):
    __tablename__ = "usuarios_almacenes"
    id                 = Column(Integer, primary_key=True, autoincrement=True)
    usuario            = Column(String(50), index=True)
    odoo_warehouse_id  = Column(Integer, nullable=False)
    nombre             = Column(String(120))
    codigo             = Column(String(30))
    agregado_por       = Column(String(50))
    fecha_agregado     = Column(DateTime, server_default=func.now())


# ══════════════════════════════════════════════════════════════
#  CONTROL DE OV (refacciones): surtido -> preparacion -> entrega SAP -> factura
# ══════════════════════════════════════════════════════════════
class OrdenVenta(Base):
    __tablename__ = "ordenes_venta"
    id               = Column(String(30), primary_key=True)          # = num_ov de SAP
    num_ov           = Column(String(30), unique=True, index=True)
    fecha_ov         = Column(String(12))
    emisor           = Column(String(120))                           # razon social que emite la OV
    cliente          = Column(String(200), index=True)
    cliente_codigo   = Column(String(30))
    cliente_rfc      = Column(String(20))
    destino          = Column(String(200))
    destino_ciudad   = Column(String(120))
    fecha_entrega    = Column(String(12))
    fecha_cancelacion= Column(String(12))
    referencia       = Column(String(200))
    notas_json       = Column(Text)
    permite_parcial  = Column(Boolean, default=False)
    almacen          = Column(String(30))
    moneda           = Column(String(8))
    total            = Column(Float, default=0)
    estatus          = Column(String(20), default="recibida", index=True)
    estatus_desde    = Column(DateTime, server_default=func.now())
    creado_en        = Column(DateTime, server_default=func.now())
    creado_por       = Column(String(50))
    nota_faltantes   = Column(Text)
    # entrega SAP
    entrega_folio    = Column(String(30), index=True)
    entrega_fecha    = Column(String(12))
    entrega_en       = Column(DateTime)
    entrega_por      = Column(String(50))
    # factura
    factura_folio    = Column(String(30))
    factura_uuid     = Column(String(40))
    factura_fecha    = Column(String(12))
    factura_en       = Column(DateTime)
    factura_por      = Column(String(50))
    # responsables (usuario asignado por etapa)
    asig_surtido     = Column(String(50), index=True)
    asig_surtido_en  = Column(DateTime)
    asig_surtido_por = Column(String(50))
    asig_prep        = Column(String(50), index=True)
    asig_prep_en     = Column(DateTime)
    asig_prep_por    = Column(String(50))
    # OV ligada: si esta OV es complemento de otra, aqui va el num_ov de la principal (cada OV conserva sus lineas y su flujo)
    complemento_de   = Column(String(30), index=True)
    cuadrilla_id     = Column(Integer, index=True)           # equipo de Refacciones que surte la OV (ver OVCuadrilla)
    prep_cuadrilla_id = Column(Integer, index=True)          # equipo que la prepara/embala; vacio = el mismo que surte (p. ej. todo se prepara en Mezzanine)


class OVLinea(Base):
    __tablename__ = "ov_lineas"
    id               = Column(Integer, primary_key=True, autoincrement=True)
    ov_id            = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    linea            = Column(Integer)
    codigo           = Column(String(60))
    codigo_norm      = Column(String(60), index=True)
    descripcion      = Column(Text)
    cantidad         = Column(Integer, default=0)
    surtida          = Column(Integer, default=0)
    empacada         = Column(Integer, default=0)
    precio           = Column(Float, default=0)
    tipo             = Column(String(40))
    marca            = Column(String(60))
    division         = Column(String(60))
    grupo            = Column(String(80))
    en_mezanine      = Column(Boolean, default=False)
    motivo_faltante  = Column(String(200))
    entrega_cantidad = Column(Integer)          # lo que quedo en la entrega de SAP (conciliacion)
    entrega_lotes    = Column(Text)             # JSON [{lote, cantidad}]


class OVEvento(Base):
    __tablename__ = "ov_eventos"
    id      = Column(Integer, primary_key=True, autoincrement=True)
    ov_id   = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    estatus = Column(String(20))
    en      = Column(DateTime, server_default=func.now())
    por     = Column(String(50))
    nota    = Column(Text)


class OVEscaneo(Base):
    __tablename__ = "ov_escaneos"
    id       = Column(Integer, primary_key=True, autoincrement=True)
    ov_id    = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    linea_id = Column(Integer, index=True)
    caja_id  = Column(Integer)
    etapa    = Column(String(15))               # surtido | preparacion
    cantidad = Column(Integer)                  # negativo = correccion
    codigo   = Column(String(60))
    metodo   = Column(String(10), default="scan")   # scan | manual | total
    usuario  = Column(String(50))
    ts       = Column(DateTime, server_default=func.now())


class OVCaja(Base):
    __tablename__ = "ov_cajas"
    id               = Column(Integer, primary_key=True, autoincrement=True)
    ov_id            = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    numero           = Column(Integer)
    estatus          = Column(String(10), default="abierta")      # abierta | cerrada
    peso_kg          = Column(Float)
    creada_en        = Column(DateTime, server_default=func.now())
    creada_por       = Column(String(50))
    cerrada_en       = Column(DateTime)
    cerrada_por      = Column(String(50))
    impresa_veces    = Column(Integer, default=0)
    primera_impresion_en  = Column(DateTime)
    ultima_impresion_en   = Column(DateTime)
    ultima_impresion_por  = Column(String(50))
    reimpresion_libre     = Column(Boolean, default=False)   # tras reabrirla: su nueva etiqueta se puede imprimir sin pedir permiso de reimpresion


class OVCajaItem(Base):
    __tablename__ = "ov_caja_items"
    id       = Column(Integer, primary_key=True, autoincrement=True)
    caja_id  = Column(Integer, ForeignKey("ov_cajas.id"), index=True, nullable=False)
    linea_id = Column(Integer, index=True)
    cantidad = Column(Integer, default=0)


class CatalogoRefacciones(Base):
    """Maestro de categorias (archivo CATEGORIAS de SAP): tipo, marca, division, grupo."""
    __tablename__ = "catalogo_refacciones"
    codigo_norm = Column(String(60), primary_key=True)
    codigo      = Column(String(60))
    descripcion = Column(Text)
    tipo        = Column(String(40))
    marca       = Column(String(60))
    division    = Column(String(60))
    grupo       = Column(String(80))
    en_catalogo = Column(Boolean, default=False)
    en_mezanine = Column(Boolean, default=False)
    ubicacion   = Column(String(60))      # ubicacion de surtido (ej. Z-14-03); ordena la ruta de surtido


# ── ACCESO POR MODULO ────────────────────────────────────────
class OVEnlace(Base):
    """Liga publica de seguimiento de una OV para el cliente (sin usuario). El token es secreto y se puede revocar."""
    __tablename__ = "ov_enlaces"
    token      = Column(String(60), primary_key=True)
    ov_id      = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    activo     = Column(Boolean, default=True)
    creado_en  = Column(DateTime, server_default=func.now())
    creado_por = Column(String(50))
    revocado_en = Column(DateTime)
    vistas     = Column(Integer, default=0)
    ultima_vista = Column(DateTime)


class OVAdjunto(Base):
    """PDF / XML de una OV (OV, entrega, factura). Se guardan en la base para no depender de disco."""
    __tablename__ = "ov_adjuntos"
    id         = Column(String(12), primary_key=True, default=gen_id)
    ov_id      = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    tipo       = Column(String(20), nullable=False)
    nombre     = Column(String(150))
    mime       = Column(String(60))
    tam        = Column(Integer, default=0)
    subido_en  = Column(DateTime, server_default=func.now())
    subido_por = Column(String(50))
    contenido  = Column(LargeBinary)


class OVFoto(Base):
    """Evidencia fotografica de la preparacion (por caja o de la OV completa). La foto se reduce al guardarla."""
    __tablename__ = "ov_fotos"
    id         = Column(String(12), primary_key=True, default=gen_id)
    ov_id      = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    caja_id    = Column(Integer, index=True)           # None = de toda la OV
    nota       = Column(String(120))
    nombre     = Column(String(150))
    tam        = Column(Integer, default=0)
    subido_en  = Column(DateTime, server_default=func.now())
    subido_por = Column(String(50))
    contenido  = Column(LargeBinary)
    miniatura  = Column(LargeBinary)


class OVCorreccion(Base):
    """Solicitud de 'Corregir preparacion': reabrir una OV ya preparada/entregada para reacomodar sus cajas. La autoriza un gerente."""
    __tablename__ = "ov_correcciones"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    ov_id          = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    solicitado_por = Column(String(50))
    solicitado_en  = Column(DateTime, server_default=func.now())
    motivo         = Column(Text)
    estatus        = Column(String(12), default="pendiente")   # pendiente | aprobada | rechazada | retirada | cerrada
    estatus_origen = Column(String(20))                         # en que etapa estaba la OV al pedirla
    resuelto_por   = Column(String(50))
    resuelto_en    = Column(DateTime)
    comentario     = Column(Text)
    cerrada_en     = Column(DateTime)                           # cuando la OV volvio a quedar preparada


class OVBitacora(Base):
    """Correcciones y acciones delicadas sobre una OV (reapertura de cajas, etc.), con motivo y responsable."""
    __tablename__ = "ov_bitacora"
    id     = Column(Integer, primary_key=True, autoincrement=True)
    ov_id  = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    en     = Column(DateTime, server_default=func.now())
    por    = Column(String(50))
    accion = Column(String(30))     # reabrir_caja
    caja   = Column(Integer)        # numero de caja, si aplica
    motivo = Column(Text)


class OVConfig(Base):
    __tablename__ = "ov_config"
    clave = Column(String(40), primary_key=True)
    valor = Column(String(200))


class UsuarioModulo(Base):
    """Un usuario tiene acceso a un modulo con un rol propio en ese modulo.
    Los admin entran a todo y no necesitan filas aqui."""
    __tablename__ = "usuario_modulos"
    id      = Column(Integer, primary_key=True, autoincrement=True)
    usuario = Column(String(50), nullable=False, index=True)
    modulo  = Column(String(20), nullable=False)
    rol     = Column(String(20), nullable=False, default="operador")


# ───────────────────────── INVENTARIO Y OPERACIONES ─────────────────────────
# Ubicaciones (plano), existencias leidas de Odoo (solo lectura) y conteos de auditoria.
# Odoo nunca se modifica: todo lo que se captura vive en estas tablas.

class InvUbicacion(Base):
    __tablename__ = "inv_ubicaciones"
    codigo    = Column(String(40), primary_key=True)
    bodega    = Column(String(40))
    rack      = Column(String(20))
    lado      = Column(String(10))
    tramo     = Column(String(10))
    nivel     = Column(String(10))
    zona      = Column(String(20))
    capacidad = Column(Float)
    x         = Column(Float, default=0)
    y         = Column(Float, default=0)
    ancho     = Column(Float, default=0)
    alto      = Column(Float, default=0)
    tipo      = Column(String(20))
    almacen_id = Column(Integer)             # stock.warehouse de Odoo (se completa solo; sirve para limitar a cada usuario a sus almacenes)
    almacen    = Column(String(120))


class InvExistencia(Base):
    __tablename__ = "inv_existencias"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    codigo        = Column(String(40), index=True, nullable=False)   # ubicacion (codigo de barras en Odoo)
    producto      = Column(String(60), index=True, nullable=False)   # clave / default_code
    producto_desc = Column(String(250))
    cantidad      = Column(Float, default=0)
    reservado     = Column(Float, default=0)


class InvSync(Base):
    __tablename__ = "inv_sync"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    fecha       = Column(DateTime, nullable=False)
    usuario     = Column(String(80))
    quants      = Column(Integer, default=0)
    ubicaciones = Column(Integer, default=0)
    sin_mapa    = Column(Integer, default=0)
    detalle     = Column(Text)


class InvConteo(Base):
    __tablename__ = "inv_conteos"
    id           = Column(String(20), primary_key=True)
    nombre       = Column(String(120))
    alcance      = Column(String(250))
    ciego        = Column(Boolean, default=True)
    estatus      = Column(String(12), default="abierto")   # abierto | pausado | cerrado
    creado_por   = Column(String(50))
    fecha        = Column(DateTime)
    cerrado_por  = Column(String(50))
    fecha_cierre = Column(DateTime)
    tipo         = Column(String(12), default="ubicacion")  # ubicacion | producto
    productos    = Column(Text)
    resumen      = Column(Text)    # foto de cifras al cierre (JSON)
    firmas       = Column(Text)    # JSON [{nombre, cargo}]
    sync_base    = Column(DateTime)  # sincronizacion de Odoo de la que salio lo esperado
    origenes     = Column(Text)         # conteo consolidado: ids de los conteos que se juntaron (separados por coma)
    sociedad     = Column(String(60))   # sociedad dueña de la mercancia de este conteo (si el producto no tiene otra marcada)
    oculto       = Column(Boolean, default=False)   # conteo no valido: no se muestra en las listas, pero NO se borra
    oculto_por   = Column(String(120))
    oculto_fecha = Column(DateTime)
    oculto_motivo= Column(String(300))


class InvConteoUbic(Base):
    __tablename__ = "inv_conteo_ubic"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    id_conteo   = Column(String(20), index=True, nullable=False)
    codigo      = Column(String(40), index=True, nullable=False)
    bodega      = Column(String(40))
    zona        = Column(String(20))
    estado      = Column(String(12), default="pendiente")   # pendiente | contada | reconteo
    contada_por = Column(String(50))
    fecha_conteo = Column(DateTime)
    nota        = Column(Text)
    grupo       = Column(String(80))
    asignado_a  = Column(String(50))
    ronda       = Column(Integer, default=1)
    modo_reco   = Column(String(10))


class InvConteoLinea(Base):
    __tablename__ = "inv_conteo_lineas"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    id_conteo     = Column(String(20), index=True, nullable=False)
    codigo        = Column(String(40), index=True, nullable=False)
    producto      = Column(String(60), nullable=False)
    producto_desc = Column(String(250))
    esperado      = Column(Float, default=0)
    contado       = Column(Float)           # NULL = aun sin contar
    inesperado    = Column(Boolean, default=False)
    veces         = Column(Integer, default=0)
    contado_por   = Column(String(50))
    fecha_conteo  = Column(DateTime)
    origen        = Column(String(80))
    id_origen     = Column(String(20))   # en un conteo consolidado: el conteo del que salio este renglon


class InvConteoRonda(Base):
    __tablename__ = "inv_conteo_rondas"
    id              = Column(Integer, primary_key=True, autoincrement=True)
    id_conteo       = Column(String(20), index=True, nullable=False)
    ronda           = Column(String(10))    # "1", "2", ... | "final" | "anulado"
    codigo          = Column(String(40))
    producto        = Column(String(60))
    contado         = Column(Float)
    contado_por     = Column(String(50))
    fecha_conteo    = Column(DateTime)
    nota            = Column(Text)
    anulada         = Column(Boolean, default=False)
    anulada_por     = Column(String(50))
    fecha_anulacion = Column(DateTime)
    motivo_anulacion = Column(Text)


class InvConteoPausa(Base):
    __tablename__ = "inv_conteo_pausas"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    id_conteo     = Column(String(20), index=True, nullable=False)
    inicio        = Column(DateTime)
    pausado_por   = Column(String(50))
    motivo        = Column(Text)
    fin           = Column(DateTime)
    reanudado_por = Column(String(50))


class InvIncidencia(Base):
    __tablename__ = "inv_incidencias"
    id               = Column(String(20), primary_key=True)
    id_conteo        = Column(String(20), index=True)   # vacio = de toda la auditoria (historicas)
    fecha            = Column(DateTime)
    reportado_por    = Column(String(50))
    codigo           = Column(String(40))
    producto         = Column(String(120))
    producto_desc    = Column(String(250))
    tipo             = Column(String(30))
    cantidad         = Column(Float)
    detalle          = Column(Text)
    evidencia        = Column(Text)
    estado           = Column(String(12), default="abierta")
    resuelta_por     = Column(String(50))
    fecha_resolucion = Column(DateTime)
    nota_resolucion  = Column(Text)
    auditor          = Column(String(80))
    impacto          = Column(String(40))
    accion           = Column(String(60))
    almacen_virtual  = Column(String(120))   # solo 'virtual_fisico': almacen de Odoo al que pertenece el producto
    validacion_odoo  = Column(String(16))    # ok | parcial | sin_existencia | no_en_odoo | sin_validar
    odoo_cantidad    = Column(Float)         # existencia que Odoo tiene de ese producto en ese almacen
    odoo_reservado   = Column(Float)
    odoo_fecha       = Column(DateTime)
    pasada_fecha     = Column(DateTime)   # cuando un sobrante registrado como incidencia se paso al conteo
    pasada_por       = Column(String(120))


class InvTraspasoSoc(Base):
    """Traspasos entre sociedades que explican un sobrante (entrada) o un faltante (salida) de una sociedad en un conteo (hoja Importes TT)."""
    __tablename__ = "inv_traspasos_soc"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    id_conteo  = Column(String(20), index=True, nullable=False)
    sociedad   = Column(String(60))      # la sociedad cuyo sobrante/faltante explica
    tipo       = Column(String(8))       # entrada | salida
    producto   = Column(String(60))
    cantidad   = Column(Float, default=0)
    folio      = Column(String(60))
    nota       = Column(String(250))
    creado_por = Column(String(120))
    fecha      = Column(DateTime)


class InvCosto(Base):
    __tablename__ = "inv_costos"
    producto = Column(String(60), primary_key=True)
    costo    = Column(Float, default=0)
    fecha    = Column(DateTime)


class InvOtraUN(Base):
    """Productos que se marcan como mercancia de OTRA unidad de negocio (no cuentan como sobrante)."""
    __tablename__ = "inv_otras_un"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    producto   = Column(String(60), index=True)
    unidad     = Column(String(60))
    nota       = Column(Text)
    creado_por = Column(String(50))
    fecha      = Column(DateTime)


class InvRecontoSKU(Base):
    __tablename__ = "inv_reconteo_sku"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    id_conteo   = Column(String(20), index=True)
    producto    = Column(String(60))
    recontado   = Column(Float)
    observacion = Column(Text)
    personas    = Column(Text)
    cargado_por = Column(String(50))
    fecha       = Column(DateTime)


class InvComprometido(Base):
    __tablename__ = "inv_comprometido"
    id        = Column(Integer, primary_key=True, autoincrement=True)
    id_conteo = Column(String(20), index=True)
    producto  = Column(String(60))
    fuente    = Column(String(30))
    cantidad  = Column(Float)
    motivo    = Column(Text)
    usuario   = Column(String(50))
    fecha     = Column(DateTime)


class InvRespaldo(Base):
    """Foto completa de un conteo (ubicaciones, lineas, rondas, incidencias...) y de las existencias de Odoo, guardada dentro de la herramienta."""
    __tablename__ = "inv_respaldos"
    id        = Column(String(20), primary_key=True)
    id_conteo = Column(String(20), index=True)
    fecha     = Column(DateTime)
    usuario   = Column(String(80))
    tipo      = Column(String(12), default="manual")   # manual | cierre | previo (antes de restaurar)
    nota      = Column(Text)
    sha256    = Column(String(64))
    bytes     = Column(Integer)
    filas     = Column(Text)        # JSON {tabla: n}
    datos     = Column(LargeBinary)  # JSON comprimido (gzip)


class InvCorte(Base):
    """Foto del reporte final ya calculado (comparacion con Odoo, compensaciones, comprometido, por acomodar...) en un momento dado."""
    __tablename__ = "inv_cortes"
    id        = Column(String(20), primary_key=True)
    id_conteo = Column(String(20), index=True)
    fecha     = Column(DateTime)
    usuario   = Column(String(80))
    nota      = Column(Text)
    parametros = Column(Text)   # JSON {actualizar_costos, movimientos}
    resumen   = Column(Text)    # JSON con las cifras principales
    sha256    = Column(String(64))
    bytes     = Column(Integer)
    datos     = Column(LargeBinary)  # reporte completo, JSON comprimido
# ── MESA DE CONTROL E-COMMERCE ────────────────────────────────
class MesaParametro(Base):
    __tablename__ = "mesa_parametros"
    clave       = Column(String(60), primary_key=True)
    valor       = Column(Text)
    actualizado_por = Column(String(80))
    actualizado_en  = Column(DateTime)


class MesaUsuarioPlat(Base):
    """Plataformas que opera cada Coordinador/a de Plataforma (solo ve y opera esas)."""
    __tablename__ = "mesa_usuario_plat"
    id        = Column(Integer, primary_key=True, autoincrement=True)
    usuario   = Column(String(50), index=True, nullable=False)
    plataforma = Column(String(40), nullable=False)
    __table_args__ = (UniqueConstraint("usuario", "plataforma", name="uq_mesa_usuario_plat"),)


class MesaExcepcion(Base):
    """Partida no enviada: REPORTADA -> RESGUARDADA -> REUTILIZADA | DEVOLUCION -> CERRADA."""
    __tablename__ = "mesa_excepciones"
    id          = Column(String(20), primary_key=True)          # EXC-AAAAMMDD-NN
    estado      = Column(String(14), index=True, default="REPORTADA")
    fecha_no_envio = Column(DateTime)                           # dia en que no salio
    fecha_reporte  = Column(DateTime)
    reportada_por  = Column(String(80))
    plataforma  = Column(String(40), index=True)
    tanda_folio = Column(String(30), index=True)
    venta_folio = Column(String(60), index=True)
    sku         = Column(String(60), index=True)
    descripcion = Column(String(250))
    piezas      = Column(Float, default=1)
    causa       = Column(String(30))
    causa_detalle = Column(Text)
    tiene_factura_raiker = Column(Boolean, default=False)
    ubicacion_resguardo = Column(String(80))
    evidencia   = Column(Text)                                  # fotos o notas de resguardo
    fecha_resguardo = Column(DateTime)
    resguardada_por = Column(String(80))
    venta_nueva = Column(String(60))
    fecha_reutiliza = Column(DateTime)
    fecha_devolucion = Column(DateTime)
    solicitada_por = Column(String(80))
    motivo_devolucion = Column(Text)
    nc_encontradas = Column(Text)                               # JSON de notas de credito leidas de Odoo
    fecha_cierre = Column(DateTime)


class MesaFoto(Base):
    """Evidencia del resguardo de una partida no enviada (misma reduccion que las fotos de Rehabilitados y OV)."""
    __tablename__ = "mesa_fotos"
    id         = Column(String(12), primary_key=True, default=gen_id)
    excepcion  = Column(String(20), index=True, nullable=False)
    nota       = Column(String(120))
    nombre     = Column(String(150))
    tam        = Column(Integer, default=0)
    subido_en  = Column(DateTime, server_default=func.now())
    subido_por = Column(String(60))
    contenido  = Column(LargeBinary)
    miniatura  = Column(LargeBinary)


class MesaBitacora(Base):
    __tablename__ = "mesa_bitacora"
    id      = Column(Integer, primary_key=True, autoincrement=True)
    fecha   = Column(DateTime, index=True)
    usuario = Column(String(80))
    entidad = Column(String(20), index=True)    # EXCEPCION | PARAMETRO | USUARIO | SISTEMA
    folio   = Column(String(40), index=True)
    accion  = Column(String(40))
    detalle = Column(Text)


class InvLog(Base):
    __tablename__ = "inv_log"
    id      = Column(Integer, primary_key=True, autoincrement=True)
    fecha   = Column(DateTime)
    usuario = Column(String(80))
    accion  = Column(String(40), index=True)
    detalle = Column(Text)


# ── RECEPCION Y ACOMODO ───────────────────────────────────────
class InvNivelRack(Base):
    """Medidas de un nivel de rack. rack y/o nivel '*' = aplica a todos (lo mas especifico gana).
    Se capturan en la plataforma porque las alturas pueden cambiar."""
    __tablename__ = "inv_nivel_rack"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    bodega         = Column(String(40), nullable=False)
    rack           = Column(String(20), nullable=False, default="*")
    nivel          = Column(String(10), nullable=False, default="*")
    alto_libre_cm  = Column(Float)           # altura libre para la carga
    carga_max_kg   = Column(Float)           # carga maxima por posicion
    tarimas_max    = Column(Integer)         # tarimas por ubicacion (hoy 2)
    actualizado_por = Column(String(50))
    actualizado_en = Column(DateTime)
    __table_args__ = (UniqueConstraint("bodega", "rack", "nivel", name="uq_inv_nivel_rack"),)


class ProdClase(Base):
    """Clase del producto en el almacen: ORO, PLATA o BRONCE (por producto y rotacion)."""
    __tablename__ = "prod_clase"
    sku            = Column(String(40), primary_key=True)
    clase          = Column(String(10), nullable=False)
    rotacion       = Column(Float)
    piezas_tarima  = Column(Integer)        # maximo de piezas por tarima (si se captura; si no, se calcula con pesos y medidas)
    actualizado_por = Column(String(50))
    actualizado_en = Column(DateTime)


class AcomodoRegistro(Base):
    """Una tarima acomodada: que recibo, que ubicacion se sugirio, cual se uso y en que estado va el traspaso en Odoo.
    Es registro propio de la plataforma; Odoo no se modifica (el supervisor hace el traspaso)."""
    __tablename__ = "acomodo_registro"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    picking       = Column(String(60), index=True)       # recibo de Odoo, ej. WH/IN/00412
    recibido_en   = Column(DateTime)                      # fecha del recibo en Odoo
    sku           = Column(String(40), index=True)
    descripcion   = Column(String(200))
    clase         = Column(String(10))
    tarima_no     = Column(Integer)
    tarimas_total = Column(Integer)
    piezas        = Column(Integer)
    peso_kg       = Column(Float)
    sugerida      = Column(String(60))
    real          = Column(String(60))
    motivo        = Column(String(200))                   # obligatorio si real != sugerida
    estado        = Column(String(20), default="pendiente")   # pendiente (falta traspaso) | completado | cancelado
    aviso         = Column(Boolean, default=False)        # el operador aviso al supervisor
    usuario       = Column(String(60))
    creado_en     = Column(DateTime)
    completado_en = Column(DateTime)


class GuiaEnvio(Base):
    """Guias de paqueteria capturadas en la hoja de Google (EMBARQUES - CAPTURA DE DATOS).
    Solo lectura para el resto del sistema: sirven para mostrar paqueteria y guia por OV / factura / entrega.
    Una OV puede tener varias guias. `llave` evita duplicados cuando el script reenvia filas."""
    __tablename__ = "guias_envio"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    llave      = Column(String(120), unique=True, index=True, nullable=False)
    orden      = Column(String(40))
    orden_n    = Column(String(40), index=True)
    factura    = Column(String(40))
    factura_n  = Column(String(40), index=True)
    entrega    = Column(String(40))
    entrega_n  = Column(String(40), index=True)
    paqueteria = Column(String(60))
    guia       = Column(String(80))
    bultos     = Column(Integer)
    origen     = Column(String(40))
    cp         = Column(String(12))
    municipio  = Column(String(120))
    estado     = Column(String(80))
    cliente    = Column(String(200))
    vendedor   = Column(String(120))
    fecha_envio= Column(String(30))
    hoja       = Column(String(40))
    recibida_en= Column(DateTime, server_default=func.now())
    actualizada_en = Column(DateTime, server_default=func.now())


# ── EQUIPOS REHABILITADOS (Servicio y Garantia -> almacen, aun sin Odoo) ──
class RehabEnvio(Base):
    """Relacion de equipos que Servicio y Garantia manda al almacen (Excel precargado). Registro propio; Odoo no se toca."""
    __tablename__ = "rehab_envios"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    folio      = Column(String(20), unique=True, index=True)      # ENV-0001
    archivo    = Column(String(200))
    entrega    = Column(String(120))                               # quien entrega por Servicio
    nota       = Column(String(300))
    creado_por = Column(String(60))
    creado_en  = Column(DateTime)


class RehabEquipo(Base):
    """Un equipo rehabilitado. estado: por_recibir | ubicado | faltante | salido. La tarima solo agrupa (varios equipos, una ubicacion)."""
    __tablename__ = "rehab_equipos"
    id             = Column(Integer, primary_key=True, autoincrement=True)
    folio          = Column(String(20), unique=True, index=True)   # REH-000001
    envio_id       = Column(Integer, index=True)
    origen         = Column(String(10), default="relacion")        # relacion | manual | sobrante
    bulto          = Column(String(10), default="suelto")          # tarima | suelto
    tarima         = Column(String(60), index=True)                # llave de tarima (ENV-0001/T1); vacio = suelto
    tarima_nombre  = Column(String(40))                            # como la nombro Servicio
    modelo         = Column(String(80), index=True)
    descripcion    = Column(String(250))
    serie          = Column(String(80), index=True)
    referencia     = Column(String(80))                            # folio / orden de servicio
    grado_servicio = Column(String(3))                             # propuesta de Servicio
    grado          = Column(String(3), index=True)                 # el que confirma el almacen
    condicion      = Column(Text)
    obs_servicio   = Column(Text)
    estado         = Column(String(12), default="por_recibir", index=True)
    ubicacion      = Column(String(60), index=True)
    sugerida       = Column(String(60))
    origen_tipo    = Column(String(20))                            # devolucion | rehabilitacion | servicio | garantia | traslado | otro
    origen_folio   = Column(String(80))                            # folio del movimiento que justifica la existencia
    unidad_negocio = Column(String(60), index=True)                # unidad de negocio duena del producto
    validacion     = Column(String(12))                            # '' (anterior al control) | pendiente | validado | diferencia: testigo de auditoria
    validado_por   = Column(String(60))
    validado_en    = Column(DateTime)
    validacion_nota = Column(String(300))
    salida_doc_id  = Column(String(12))                            # factura / nota de venta que respalda la baja
    salida_tipo    = Column(String(20))
    venta_precio_lista = Column(Float)                             # precio de lista al momento de vender
    venta_descuento = Column(Float)                                # % de descuento aplicado en la venta
    venta_precio   = Column(Float)                                 # precio final cobrado por este equipo
    venta_cliente  = Column(String(120))
    entregado_en     = Column(DateTime)                             # salida fisica confirmada por Almacen (la venta deja el equipo 'vendido')
    entregado_por    = Column(String(120))
    apartado_por     = Column(String(120))                         # quien aparto la tarima (correo)
    apartado_cliente = Column(String(120))
    apartado_hasta   = Column(DateTime)                             # vigencia: pasada esa fecha deja de contar
    apartado_en      = Column(DateTime)
    id_carga       = Column(String(90), index=True)                # ID unico de carga: reimportar el mismo ID actualiza en vez de duplicar
    ubicacion_prevista = Column(String(60))                        # ubicacion que trae la relacion de Servicio/almacen (precarga); se confirma al recibir
    motivo         = Column(String(200))                           # si la ubicacion no es la sugerida
    entrega        = Column(String(120))
    recibido_por   = Column(String(60))
    recibido_en    = Column(DateTime)
    salida_motivo  = Column(String(200))
    salida_ref     = Column(String(80))
    salida_por     = Column(String(60))
    salida_en      = Column(DateTime)
    migrado_odoo   = Column(Boolean, default=False)
    creado_por     = Column(String(60))
    creado_en      = Column(DateTime)


class RehabHistorial(Base):
    __tablename__ = "rehab_historial"
    id        = Column(Integer, primary_key=True, autoincrement=True)
    equipo_id = Column(Integer, index=True)
    fecha     = Column(DateTime)
    usuario   = Column(String(60))
    accion    = Column(String(30))
    detalle   = Column(String(400))


# ── CUADRILLAS DE REFACCIONES (equipos de surtido por almacen) ──
class OVCuadrilla(Base):
    """Equipo de trabajo de Refacciones. Se liga a uno o varios almacenes de SAP (como vienen en la OV); la OV cae sola en su cuadrilla."""
    __tablename__ = "ov_cuadrillas"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    nombre     = Column(String(80), nullable=False, unique=True)
    almacenes  = Column(Text, default="")                 # valores de almacen de la OV, separados por coma
    activa     = Column(Boolean, default=True)
    creado_por = Column(String(50))
    creado_en  = Column(DateTime, server_default=func.now())


class OVCuadrillaMiembro(Base):
    __tablename__ = "ov_cuadrilla_miembros"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    cuadrilla_id = Column(Integer, ForeignKey("ov_cuadrillas.id"), index=True, nullable=False)
    usuario      = Column(String(50), index=True, nullable=False)
    es_jefe      = Column(Boolean, default=False)        # jefe de la cuadrilla (el gerente del que dependen)
    __table_args__ = (UniqueConstraint("cuadrilla_id", "usuario", name="uq_cuadrilla_usuario"),)


# ── RECEPCION EN SUCURSAL RAIKER E INCIDENCIAS (malos surtidos) ──
class OVRecepcion(Base):
    """Lo que la sucursal Raiker confirma haber recibido de una OV (checklist por partida)."""
    __tablename__ = "ov_recepciones"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    ov_id         = Column(String(30), ForeignKey("ordenes_venta.id"), unique=True, index=True, nullable=False)
    estado        = Column(String(20), default="completa")      # completa | con_diferencias
    recibido_por  = Column(String(50))
    recibido_en   = Column(DateTime)
    actualizado_en = Column(DateTime)
    observaciones = Column(Text)


class OVRecepcionLinea(Base):
    __tablename__ = "ov_recepcion_lineas"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    recepcion_id = Column(Integer, ForeignKey("ov_recepciones.id"), index=True, nullable=False)
    linea_id     = Column(Integer, index=True)
    codigo       = Column(String(60))
    descripcion  = Column(Text)
    enviada      = Column(Integer, default=0)      # lo que salio de Refacciones (empacado)
    recibida     = Column(Integer, default=0)
    nota         = Column(String(200))


class RehabConfig(Base):
    """Reglas de venta que administra el gerente comercial (tope de descuento, dias de apartado)."""
    __tablename__ = "rehab_config"
    clave           = Column(String(40), primary_key=True)
    valor           = Column(Float)
    actualizado_por = Column(String(120))
    actualizado_en  = Column(DateTime)


class RehabPrecioHist(Base):
    """Historial de cambios de precio de venta por modelo y clasificacion."""
    __tablename__ = "rehab_precios_hist"
    id         = Column(Integer, primary_key=True, autoincrement=True)
    modelo     = Column(String(80), index=True)
    grado      = Column(String(3))
    anterior   = Column(Float)
    nuevo      = Column(Float)
    usuario    = Column(String(120))
    fecha      = Column(DateTime, index=True)


class RehabPrecioGrupo(Base):
    """Precio por grupo de producto (misma descripcion) y clasificacion: aplica a todo codigo del grupo que no tenga precio propio."""
    __tablename__ = "rehab_precios_grupo"
    grupo           = Column(String(200), primary_key=True)
    grado           = Column(String(3), primary_key=True)
    precio          = Column(Float)
    actualizado_por = Column(String(120))
    actualizado_en  = Column(DateTime)


class RehabPrecio(Base):
    """Precio de venta que captura Comercial por codigo de producto y clasificacion (grado) de rehabilitados."""
    __tablename__ = "rehab_precios"
    modelo         = Column(String(80), primary_key=True)
    grado          = Column(String(3), primary_key=True)
    precio         = Column(Float)
    actualizado_por = Column(String(60))
    actualizado_en = Column(DateTime)


class RehabDocumento(Base):
    """Factura o nota de venta que respalda la baja de uno o varios equipos rehabilitados."""
    __tablename__ = "rehab_documentos"
    id        = Column(String(12), primary_key=True, default=gen_id)
    tipo      = Column(String(20))                      # factura | nota_venta
    folio     = Column(String(80))
    nombre    = Column(String(150))
    mime      = Column(String(60))
    tam       = Column(Integer, default=0)
    subido_en = Column(DateTime, server_default=func.now())
    subido_por = Column(String(60))
    contenido = Column(LargeBinary)


class RehabFoto(Base):
    """Foto de una tarima o equipo rehabilitado recibido (evidencia de como llego). Misma reduccion que las demas fotos."""
    __tablename__ = "rehab_fotos"
    id        = Column(String(12), primary_key=True, default=gen_id)
    tarima    = Column(String(60), index=True)          # llave de tarima (ENV-0001/T1); vacia si es de un equipo suelto
    equipo_id = Column(Integer, index=True)             # equipo suelto (o de detalle); opcional
    nota      = Column(String(120))
    nombre    = Column(String(150))
    tam       = Column(Integer, default=0)
    subido_en = Column(DateTime, server_default=func.now())
    subido_por = Column(String(60))
    contenido = Column(LargeBinary)
    miniatura = Column(LargeBinary)


class OVRecepcionFoto(Base):
    """Evidencia que sube la sucursal (por partida o general). Misma reduccion que las fotos de preparacion."""
    __tablename__ = "ov_recepcion_fotos"
    id           = Column(String(12), primary_key=True, default=gen_id)
    recepcion_id = Column(Integer, ForeignKey("ov_recepciones.id"), index=True, nullable=False)
    linea_id     = Column(Integer)
    nota         = Column(String(120))
    nombre       = Column(String(150))
    tam          = Column(Integer, default=0)
    subido_en    = Column(DateTime, server_default=func.now())
    subido_por   = Column(String(50))
    contenido    = Column(LargeBinary)
    miniatura    = Column(LargeBinary)


class OVIncidencia(Base):
    """Seguimiento de diferencias reportadas en la recepcion: sirve para comparar contra lo surtido y medir malos surtidos."""
    __tablename__ = "ov_incidencias"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    folio         = Column(String(12), unique=True, index=True)     # INC-0001
    ov_id         = Column(String(30), ForeignKey("ordenes_venta.id"), index=True, nullable=False)
    recepcion_id  = Column(Integer, index=True)
    estado        = Column(String(12), default="abierta", index=True)   # abierta | en_revision | resuelta
    causa         = Column(String(24))                                  # mal_surtido | faltante_origen | error_recepcion | dano_transporte | otra
    faltan_piezas = Column(Integer, default=0)
    sobran_piezas = Column(Integer, default=0)
    creada_en     = Column(DateTime, server_default=func.now())
    creada_por    = Column(String(50))
    resuelta_en   = Column(DateTime)
    resuelta_por  = Column(String(50))
    resolucion    = Column(Text)


class OVIncComentario(Base):
    __tablename__ = "ov_inc_comentarios"
    id            = Column(Integer, primary_key=True, autoincrement=True)
    incidencia_id = Column(Integer, ForeignKey("ov_incidencias.id"), index=True, nullable=False)
    en            = Column(DateTime, server_default=func.now())
    por           = Column(String(50))
    texto         = Column(Text)


class PortalSucursal(Base):
    """Limita a un usuario 'sucursal' a las OV Raiker cuyo destino contiene este texto (vacio = todas las de Raiker)."""
    __tablename__ = "portal_sucursales"
    id      = Column(Integer, primary_key=True, autoincrement=True)
    usuario = Column(String(50), index=True, nullable=False)
    patron  = Column(String(120), nullable=False)


class CatalogoEditor(Base):
    """Operadores designados por un gerente/admin: editores del catalogo (cajas master, pesos, medidas) y/o revisores de cambios."""
    __tablename__ = "catalogo_editores"
    usuario      = Column(String(50), primary_key=True)
    editor       = Column(Boolean, default=True)    # puede modificar el catalogo
    revisor      = Column(Boolean, default=False)   # revisa los cambios y comenta por que se hicieron
    designado_por = Column(String(50))
    designado_en = Column(DateTime, server_default=func.now())


class CatalogoComentario(Base):
    """Comentario de un revisor sobre un cambio del historial del catalogo."""
    __tablename__ = "catalogo_comentarios"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    historial_id = Column(Integer, index=True, nullable=False)
    por          = Column(String(50))
    en           = Column(DateTime, server_default=func.now())
    texto        = Column(Text)


class CalcUnidad(Base):
    """Unidades de transporte (capacidades) de la Calculadora de Pesos y Medidas."""
    __tablename__ = "calc_unidades"
    id           = Column(Integer, primary_key=True, autoincrement=True)
    nombre       = Column(String(60), unique=True, nullable=False)
    largo_m      = Column(Float, default=0)
    ancho_m      = Column(Float, default=0)
    alto_m       = Column(Float, default=0)
    vol_total_m3 = Column(Float, default=0)
    vol_disp_m3  = Column(Float, default=0)
    peso_max_kg  = Column(Float, default=0)
    tarimas      = Column(Integer, default=0)
    activa       = Column(Boolean, default=True)


class RehabCosto(Base):
    """Costo del producto leido de Odoo (standard_price por codigo). Copia para no consultar Odoo en cada pantalla; solo lectura."""
    __tablename__ = "rehab_costos"
    modelo         = Column(String(80), primary_key=True)
    costo          = Column(Float)
    iva            = Column(Float)        # tasa de IVA de venta del producto en Odoo (0.16, 0 ...); vacio = no se pudo leer
    actualizado_en = Column(DateTime)


# ── REPORTE DE SERVICIO Y GARANTIA PARA COMPRAS (base de ORs cargada desde Excel) ─────────────
class SygCarga(Base):
    """Ultima carga de la base de ORs de Servicio y Garantia (se reemplaza completa en cada carga)."""
    __tablename__ = "syg_carga"
    id       = Column(Integer, primary_key=True, autoincrement=True)
    archivo  = Column(String(200))
    por      = Column(String(50))
    en       = Column(DateTime, server_default=func.now())
    filas    = Column(Integer, default=0)
    ors      = Column(Integer, default=0)
    calidad  = Column(Text)          # JSON con lo corregido y lo marcado al cargar


class SygOR(Base):
    __tablename__ = "syg_or"
    id            = Column(Integer, primary_key=True)          # ID Llamada
    equipo        = Column(String(60), index=True)
    equipo_nombre = Column(Text)
    estatus       = Column(String(20))                          # Cerrado | Cancelado | Abierto | Facturación | Pedido | Pendiente
    grupo         = Column(String(12), index=True)             # cerrado | cancelado | abierto
    creada        = Column(DateTime, index=True)
    cierre        = Column(DateTime)
    dias_cierre   = Column(Float)
    problema      = Column(String(40), index=True)
    area          = Column(String(40), index=True)
    cliente_tipo  = Column(String(30))
    cliente       = Column(String(160))
    estado_origen = Column(String(60))
    resolucion    = Column(Text)
    ticket        = Column(String(12), index=True)             # KMX + 6 digitos, normalizado
    origen        = Column(String(60))                         # Etiqueta de SAP (DIST-TIKET, CF-TICKET, INT...)


class SygTicket(Base):
    """Tickets de la plataforma Korei (copia local; se actualiza por folio al cargar el CSV del BI). Sin cliente ni descripcion."""
    __tablename__ = "syg_ticket"
    ticket        = Column(String(20), primary_key=True)
    distribuidor  = Column(String(120))
    factura       = Column(String(60))
    modelo        = Column(String(80), index=True)
    creado        = Column(DateTime, index=True)
    cierre        = Column(DateTime)
    estatus       = Column(String(60))
    centro        = Column(String(120))
    clasificacion = Column(String(40), index=True)


class SygTicketCarga(Base):
    __tablename__ = "syg_ticket_carga"
    id       = Column(Integer, primary_key=True, autoincrement=True)
    archivo  = Column(String(200))
    por      = Column(String(50))
    en       = Column(DateTime, server_default=func.now())
    filas    = Column(Integer, default=0)
    nuevos   = Column(Integer, default=0)
    actualizados = Column(Integer, default=0)
    calidad  = Column(Text)


class SygLinea(Base):
    __tablename__ = "syg_linea"
    id          = Column(Integer, primary_key=True, autoincrement=True)
    or_id       = Column(Integer, index=True, nullable=False)
    tipo        = Column(String(12), index=True)               # refaccion | consumible | otro
    item        = Column(String(60), index=True)
    descripcion = Column(Text)
    cantidad    = Column(Float, default=0)
    importe     = Column(Float, default=0)
    alerta      = Column(String(60))                          # sin_cantidad,desc_varia (lo demas se calcula al leer)
