from sqlalchemy import Column, Integer, String, Boolean, DateTime, Date, Numeric, Text, UniqueConstraint, func
from ventas.db import Base


class Usuario(Base):
    """Ficha de Ventas de una persona de Tarimas: con que nombre aparece como vendedor en Odoo (la identidad y la contrasena viven en Tarimas)."""
    __tablename__ = "vt_usuarios"
    usuario = Column(String(60), primary_key=True)
    vendedor_odoo = Column(String(150))


class CatProducto(Base):
    """Clasificacion por codigo (tipo, marca, division, grupo). NO es una tabla propia: es el mismo maestro de categorias que usa Refacciones
    (catalogo_refacciones). Se carga una vez, en cualquiera de los dos modulos, y sirve a los dos."""
    __tablename__ = "catalogo_refacciones"
    __table_args__ = {"extend_existing": True}
    codigo_n = Column("codigo_norm", String(60), primary_key=True)
    codigo = Column(String(60))
    descripcion = Column(Text)
    tipo = Column(String(40))
    marca = Column(String(60))
    division = Column(String(60))
    grupo = Column(String(80))


class Meta(Base):
    __tablename__ = "vt_metas"
    __table_args__ = (UniqueConstraint("vendedor", "periodo", name="uq_vt_meta_vendedor_periodo"),)
    id = Column(Integer, primary_key=True, autoincrement=True)
    vendedor = Column(String(150), nullable=False, index=True)
    periodo = Column(String(7), nullable=False, index=True)   # AAAA-MM
    monto = Column(Numeric(14, 2), nullable=False)
    actualizado_por = Column(String(60))
    actualizado_en = Column(DateTime, server_default=func.now())


class ReglaExclusion(Base):
    """Filtros de exclusion por vendedor ('*' = todos). Se aplican al calcular los reportes."""
    __tablename__ = "vt_reglas_exclusion"
    id = Column(Integer, primary_key=True, autoincrement=True)
    vendedor = Column(String(150), nullable=False, default="*", index=True)
    tipo = Column(String(20), nullable=False)       # cliente | codigo | marca | division | grupo | etiqueta
    valor = Column(String(200), nullable=False)
    efecto = Column(String(20), nullable=False, default="todo")   # todo (monto y piezas) | piezas (solo piezas, p. ej. flete)
    nota = Column(String(300))
    activa = Column(Boolean, default=True)
    creado_por = Column(String(60))
    creado_en = Column(DateTime, server_default=func.now())


class Bitacora(Base):
    __tablename__ = "vt_bitacora"
    id = Column(Integer, primary_key=True, autoincrement=True)
    usuario = Column(String(60), index=True)
    accion = Column(String(40))
    detalle = Column(Text)
    fecha = Column(DateTime, server_default=func.now())


class VentaExterna(Base):
    """Lineas de factura que vienen de otro ERP (Excel). Se suman a lo de Odoo en los reportes."""
    __tablename__ = "vt_ventas_externas"
    id = Column(Integer, primary_key=True, autoincrement=True)
    sociedad = Column(String(40), nullable=False, index=True)
    periodo = Column(String(7), nullable=False, index=True)       # AAAA-MM de la fecha de factura
    fecha = Column(Date)
    factura = Column(String(40), index=True)
    cliente_cod = Column(String(40))
    cliente = Column(String(200))
    codigo = Column(String(80))
    descripcion = Column(String(300))
    cantidad = Column(Numeric(14, 3), nullable=False, default=0)
    total = Column(Numeric(14, 2), nullable=False, default=0)       # subtotal sin IVA (negativo en notas de credito)
    costo = Column(Numeric(14, 2))
    vendedor_origen = Column(String(150), index=True)
    fabricante = Column(String(80))
    grupo = Column(String(80))
    tipo_cliente = Column(String(40))
    estado = Column(String(20))
    ciudad = Column(String(80))
    interco = Column(Boolean, default=False, index=True)
    lote_id = Column(Integer, index=True)


class LoteImportacion(Base):
    __tablename__ = "vt_lotes_importacion"
    id = Column(Integer, primary_key=True, autoincrement=True)
    archivo = Column(String(200))
    detalle = Column(Text)           # JSON: sociedad/periodo -> lineas y monto
    lineas = Column(Integer)
    monto = Column(Numeric(16, 2))
    usuario = Column(String(60))
    creado_en = Column(DateTime, server_default=func.now())


class EquivalenciaVendedor(Base):
    """Nombre del vendedor tal como viene en el otro ERP -> vendedor y equipo con los que se reporta."""
    __tablename__ = "vt_equivalencias_vendedor"
    origen_n = Column(String(150), primary_key=True)    # en mayusculas, sin espacios dobles
    origen = Column(String(150), nullable=False)
    vendedor = Column(String(150), nullable=False)
    equipo = Column(String(120))
    actualizado_por = Column(String(60))
    actualizado_en = Column(DateTime, server_default=func.now())


class AsignacionCliente(Base):
    """Cartera: a que vendedor (y equipo) se le reportan las ventas importadas de un cliente. Manda sobre el vendedor que trae el archivo."""
    __tablename__ = "vt_asignacion_cliente"
    cliente_n = Column(String(200), primary_key=True)    # nombre normalizado (sin acentos, mayusculas, sin SA DE CV)
    cliente = Column(String(200), nullable=False)
    vendedor = Column(String(150), nullable=False)
    equipo = Column(String(120))
    origen = Column(String(12), default="manual")       # manual | odoo | archivo
    actualizado_por = Column(String(60))
    actualizado_en = Column(DateTime, server_default=func.now())
