"""Modelo de datos comun. Ninguna tabla sabe de que ERP viene el dato salvo por la columna erp_origen
(ODOO, SAP, R1). El motor de forecast solo lee estas tablas."""
from sqlalchemy import Column, Integer, String, Boolean, DateTime, Date, Text, Float, UniqueConstraint, Index, func
from forecast.db import Base


class Usuario(Base):
    __tablename__ = "fc_usuarios"
    id = Column(Integer, primary_key=True, autoincrement=True)
    usuario = Column(String(60), unique=True, nullable=False, index=True)
    nombre = Column(String(120))
    email = Column(String(150))
    password_hash = Column(String(200), nullable=False)
    rol = Column(String(20), nullable=False, default="consulta")   # ver auth.ROLES
    canales = Column(String(500), default="")                        # separados por coma; vacio = todos
    activo = Column(Boolean, default=True)
    creado_en = Column(DateTime, server_default=func.now())
    ultimo_acceso = Column(DateTime)


class Bitacora(Base):
    __tablename__ = "fc_bitacora"
    id = Column(Integer, primary_key=True, autoincrement=True)
    usuario = Column(String(60), index=True)
    accion = Column(String(40))
    detalle = Column(Text)
    fecha = Column(DateTime, server_default=func.now())


class Canal(Base):
    __tablename__ = "fc_canales"
    id = Column(Integer, primary_key=True, autoincrement=True)
    nombre = Column(String(80), unique=True, nullable=False)
    orden = Column(Integer, default=0)
    activo = Column(Boolean, default=True)


class MapeoCanal(Base):
    """Como se reconoce el canal de una venta de Odoo: por equipo de ventas o por etiqueta del cliente."""
    __tablename__ = "fc_mapeo_canal"
    __table_args__ = (UniqueConstraint("tipo", "valor", name="uq_mapeo_tipo_valor"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    tipo = Column(String(20), nullable=False)        # cliente (excepcion) | equipo | etiqueta
    valor = Column(String(150), nullable=False)      # nombre tal cual en Odoo (se compara en mayusculas)
    canal = Column(String(80), nullable=False)
    prioridad = Column(Integer, default=0)           # mayor gana si un cliente trae varias etiquetas


class Producto(Base):
    __tablename__ = "fc_productos"
    sku = Column(String(80), primary_key=True)       # SKU global (el de Odoo cuando existe)
    descripcion = Column(String(300))
    categoria = Column(String(150))
    costo = Column(Float, default=0)
    precio = Column(Float, default=0)
    lead_time_meses = Column(Float)                  # opcional por SKU (captura manual); manda sobre el de Odoo
    lead_time_odoo = Column(Float)                   # meses, del proveedor principal en Odoo (product.supplierinfo.delay)
    moq = Column(Float)                              # cantidad minima de compra capturada a mano (manda sobre la de Odoo)
    moq_odoo = Column(Float)                         # cantidad minima del proveedor principal en Odoo (min_qty)
    multiplo = Column(Float)                         # multiplo de empaque
    criticidad = Column(Float)                       # factor de criticidad por cliente (1.00 base)
    ultima_compra = Column(Date)                     # Odoo: fecha de la OC confirmada mas reciente
    ultima_compra_cant = Column(Float)
    ultima_compra_proveedor = Column(String(150))
    activo = Column(Boolean, default=True)
    actualizado_en = Column(DateTime, server_default=func.now(), onupdate=func.now())


class Equivalencia(Base):
    __tablename__ = "fc_equivalencias"
    __table_args__ = (UniqueConstraint("erp_origen", "sku_origen", name="uq_equiv"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    erp_origen = Column(String(10), nullable=False)
    sku_origen = Column(String(80), nullable=False)
    sku = Column(String(80), nullable=False, index=True)


class Venta(Base):
    """Linea de venta confirmada (demanda). Odoo: linea de pedido confirmado; SAP/R1: archivo semanal."""
    __tablename__ = "fc_ventas"
    __table_args__ = (UniqueConstraint("erp_origen", "ref_origen", name="uq_venta_origen"),
                      Index("ix_fc_venta_sku_canal_periodo", "sku", "canal", "periodo"))
    id = Column(Integer, primary_key=True, autoincrement=True)
    erp_origen = Column(String(10), nullable=False)
    ref_origen = Column(String(80), nullable=False)
    fecha = Column(Date, nullable=False, index=True)
    periodo = Column(String(7), nullable=False, index=True)   # AAAA-MM
    sku = Column(String(80), nullable=False)                   # indice compuesto sku+canal+periodo (arriba) cubre las busquedas por sku
    canal = Column(String(80), nullable=False)                 # se guarda el canal al momento de la venta
    almacen = Column(String(80))
    cliente = Column(String(200))
    documento = Column(String(80))
    cantidad = Column(Float, nullable=False, default=0)
    monto = Column(Float, nullable=False, default=0)
    vendedor = Column(String(150))                   # vendedor del pedido (Odoo: sale.order.user_id)
    equipo = Column(String(150))                     # Odoo: equipo de ventas del pedido (para reasignar canal sin resincronizar)
    etiquetas = Column(String(500))                  # Odoo: etiquetas del cliente, separadas por " | "


class StockFoto(Base):
    __tablename__ = "fc_stock_foto"
    __table_args__ = (UniqueConstraint("fecha", "erp_origen", "sku", "almacen", name="uq_stock_foto"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    fecha = Column(Date, nullable=False, index=True)
    erp_origen = Column(String(10), nullable=False)
    sku = Column(String(80), nullable=False, index=True)
    almacen = Column(String(80), nullable=False, default="")
    cantidad = Column(Float, default=0)
    reservado = Column(Float, default=0)


class OcAbierta(Base):
    __tablename__ = "fc_oc_abiertas"
    id = Column(Integer, primary_key=True, autoincrement=True)
    erp_origen = Column(String(10), nullable=False, index=True)
    referencia = Column(String(80))
    sku = Column(String(80), nullable=False, index=True)
    almacen = Column(String(80), default="")
    cantidad_pendiente = Column(Float, default=0)
    fecha_esperada = Column(Date)
    proveedor = Column(String(200))
    corte = Column(Date)
    tipo = Column(String(12), default="firme")      # firme (OC confirmada) | cotizacion (RFQ borrador/enviada/por aprobar)
    fecha_orden = Column(Date)


class StockSeguridad(Base):
    """Lo define el sistema origen (Odoo: regla de reabastecimiento). Aqui solo se lee."""
    __tablename__ = "fc_stock_seguridad"
    id = Column(Integer, primary_key=True, autoincrement=True)
    erp_origen = Column(String(10), nullable=False, index=True)
    sku = Column(String(80), nullable=False, index=True)
    almacen = Column(String(80), default="")
    minimo = Column(Float, default=0)
    maximo = Column(Float, default=0)
    disparador = Column(String(20))                  # auto | manual (Odoo)
    corte = Column(Date)


class Carga(Base):
    __tablename__ = "fc_cargas"
    id = Column(Integer, primary_key=True, autoincrement=True)
    erp_origen = Column(String(10), nullable=False, index=True)
    tipo = Column(String(20))                        # archivo | sincronizacion
    archivo = Column(String(200))
    corte = Column(Date)
    resumen = Column(Text)                           # JSON con filas por hoja, errores, SKU sin homologar
    usuario = Column(String(60))
    fecha = Column(DateTime, server_default=func.now())


class ForecastCorrida(Base):
    __tablename__ = "fc_forecast_corridas"
    id = Column(Integer, primary_key=True, autoincrement=True)
    fecha = Column(DateTime, server_default=func.now())
    usuario = Column(String(60))
    ultimo_mes_cerrado = Column(String(7))
    horizonte = Column(Integer)
    series = Column(Integer)
    vigente = Column(Boolean, default=True, index=True)
    oficial = Column(Boolean, default=False)          # forecast oficial del mes (contra el que se mide la precision)
    resumen = Column(Text)


class ForecastValor(Base):
    __tablename__ = "fc_forecast_valores"
    __table_args__ = (Index("ix_fc_fv_corrida_sku_canal", "corrida_id", "sku", "canal"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    corrida_id = Column(Integer, nullable=False)       # lo cubre ix_fc_fv_corrida_sku_canal
    sku = Column(String(80), nullable=False)
    canal = Column(String(80), nullable=False)
    periodo = Column(String(7), nullable=False)
    p10 = Column(Float)
    p50 = Column(Float)
    p90 = Column(Float)
    metodo = Column(String(40))
    error_prueba = Column(Float)                     # WAPE de la prueba contra meses pasados
    rmse = Column(Float)                             # error tipico (raiz del error cuadratico medio) de esa prueba, en piezas
    sesgo_prueba = Column(Float)                     # (pronostico - real) / real en la prueba; positivo = de mas
    tendencia = Column(String(10))                   # alza | estable | baja que se veia al inicio de la prueba (12 meses contra los 12 anteriores)
    clase_abc = Column(String(1))
    clase_xyz = Column(String(1))


class Ajuste(Base):
    """Ajuste al plan de demanda. El plan = forecast p50, reemplazado por el ultimo ajuste aprobado."""
    __tablename__ = "fc_ajustes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    sku = Column(String(80), nullable=False, index=True)
    canal = Column(String(80), nullable=False, index=True)
    periodo = Column(String(7), nullable=False, index=True)
    cantidad_base = Column(Float)
    cantidad = Column(Float, nullable=False)
    motivo = Column(Text, nullable=False)
    categoria = Column(String(30))                   # catalogo de motivos (routers/ajustes.CATEGORIAS); NULL en ajustes anteriores al catalogo
    referencia = Column(String(200))                 # minuta, reunion, evento
    origen = Column(String(10), default="humano")    # humano | ia
    estado = Column(String(12), default="borrador", index=True)  # borrador | aprobado | rechazado
    creado_por = Column(String(60))
    creado_en = Column(DateTime, server_default=func.now())
    resuelto_por = Column(String(60))
    resuelto_en = Column(DateTime)
    nota_resolucion = Column(String(300))


class Evento(Base):
    """Politica 12: ventas extraordinarias, licitaciones, Full, programas de gobierno."""
    __tablename__ = "fc_eventos"
    id = Column(Integer, primary_key=True, autoincrement=True)
    tipo = Column(String(20), nullable=False)        # licitacion | full | gobierno | extraordinaria | otro
    canal = Column(String(80), nullable=False, index=True)
    sku = Column(String(80), nullable=False, index=True)
    cantidad = Column(Float, nullable=False)
    probabilidad = Column(Integer, default=100)      # %
    fecha_estimada = Column(Date)
    motivo = Column(Text)
    estado = Column(String(12), default="abierto")   # abierto | cerrado
    creado_por = Column(String(60))
    creado_en = Column(DateTime, server_default=func.now())


class Atipica(Base):
    __tablename__ = "fc_atipicas"
    __table_args__ = (UniqueConstraint("sku", "canal", "periodo", name="uq_atipica"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    sku = Column(String(80), nullable=False, index=True)
    canal = Column(String(80), nullable=False)
    periodo = Column(String(7), nullable=False)
    cantidad = Column(Float)
    esperado = Column(Float)
    umbral = Column(Float)
    monto = Column(Float)
    direccion = Column(String(6), default="alta")    # alta | baja
    impacto = Column(Float)                          # caidas: (lo normal - lo vendido) x precio promedio de 12 meses
    notificada = Column(Boolean, default=False)
    estado = Column(String(12), default="pendiente", index=True)  # pendiente | revisada
    clasificacion = Column(String(20))               # evento_unico | tendencia | promocion | error
    efecto = Column(String(12))                      # topar | conservar
    nota = Column(Text)
    revisado_por = Column(String(60))
    revisado_en = Column(DateTime)
    detectada_en = Column(DateTime, server_default=func.now())


class VentaPerdida(Base):
    __tablename__ = "fc_ventas_perdidas"
    id = Column(Integer, primary_key=True, autoincrement=True)
    fecha = Column(Date, nullable=False, index=True)
    periodo = Column(String(7), nullable=False, index=True)
    canal = Column(String(80), nullable=False, index=True)
    vendedor = Column(String(150))
    cliente = Column(String(200))
    sku = Column(String(80), nullable=False, index=True)
    cantidad = Column(Float, nullable=False)
    tipo = Column(String(10), nullable=False)        # backorder | perdida
    motivo = Column(String(30), nullable=False)      # sin_stock | apartado_otro_canal | llegada_lejana | otro
    sku_sustituto = Column(String(80))
    comentario = Column(Text)
    estado = Column(String(10), default="abierto")   # abierto | surtido (backorder) | cerrado
    atipica_id = Column(Integer)                     # si nacio de revisar una caida atipica (falta de existencias)
    capturado_por = Column(String(60))
    creado_en = Column(DateTime, server_default=func.now())


class CierreSemana(Base):
    __tablename__ = "fc_cierres_semana"
    id = Column(Integer, primary_key=True, autoincrement=True)
    semana = Column(String(8), unique=True, nullable=False)   # AAAA-Www
    cerrado_por = Column(String(60))
    fecha = Column(DateTime, server_default=func.now())


class UsoIA(Base):
    __tablename__ = "fc_uso_ia"
    id = Column(Integer, primary_key=True, autoincrement=True)
    usuario = Column(String(60), index=True)
    periodo = Column(String(7), index=True)
    modelo = Column(String(60))
    tokens_entrada = Column(Integer, default=0)
    tokens_salida = Column(Integer, default=0)
    costo_usd = Column(Float, default=0)
    pregunta = Column(String(300))
    fecha = Column(DateTime, server_default=func.now())


class Parametro(Base):
    """Parametros globales de la politica de inventario (editables por Planeacion)."""
    __tablename__ = "fc_parametros"
    clave = Column(String(40), primary_key=True)
    valor = Column(Float, nullable=False)
    actualizado_por = Column(String(80))
    actualizado_en = Column(DateTime, server_default=func.now(), onupdate=func.now())


class Tarea(Base):
    """Actualizacion de datos (automatica diaria o solicitada por un usuario)."""
    __tablename__ = "fc_tareas"
    id = Column(Integer, primary_key=True)
    tipo = Column(String(30), nullable=False, default="actualizacion")
    origen = Column(String(20), nullable=False)          # automatica | manual | cron
    usuario = Column(String(80))
    estado = Column(String(20), nullable=False, default="en_curso")   # en_curso | ok | error
    paso = Column(String(120))
    inicio = Column(DateTime, server_default=func.now())
    fin = Column(DateTime)
    resumen = Column(Text)
    error = Column(Text)
