"""Plataforma de gastos: copia de trabajo de la contabilidad analitica de Odoo (solo lectura en Odoo; aqui solo se guarda lo leido)."""
from sqlalchemy import Column, String, Integer, Float, Date, DateTime, Text, Boolean, Index, func
from database import Base


class GxMov(Base):
    __tablename__ = "gx_movimientos"
    id = Column(Integer, primary_key=True)             # id de account.analytic.line en Odoo
    fecha = Column(Date, index=True, nullable=False)
    sociedad = Column(String(120), index=True)
    cuenta_codigo = Column(String(40), index=True)
    cuenta_nombre = Column(String(200))
    grupo_cuenta = Column(String(200), index=True)
    tipo_cuenta = Column(String(40))                   # expense | expense_depreciation | asset_fixed
    proveedor = Column(String(200), index=True)
    descripcion = Column(String(400))
    ref = Column(String(200))
    poliza = Column(String(80))
    monto = Column(Float, default=0)                   # sin IVA, gasto en positivo
    iva = Column(Float, default=0)                     # IVA trasladado (prorrateado a la parte analitica)
    iva_retenido = Column(Float, default=0)
    isr_retenido = Column(Float, default=0)
    ieps = Column(Float, default=0)
    otros_imp = Column(Float, default=0)
    iva_no_acreditable = Column(Float, default=0)
    deducible = Column(Boolean, default=True)
    lugar = Column(String(120), index=True)
    departamento = Column(String(120), index=True)
    planes = Column(Text)                              # JSON {plan: cuenta analitica}
    bloque = Column(String(20), index=True)            # recurrente | extraordinario | capex | depreciacion
    motivo = Column(String(300))
    sincronizado_en = Column(DateTime, server_default=func.now())


class GxConfig(Base):
    __tablename__ = "gx_config"
    clave = Column(String(60), primary_key=True)
    valor = Column(Text)                               # JSON


class GxSync(Base):
    __tablename__ = "gx_sincronizaciones"
    id = Column(Integer, primary_key=True, autoincrement=True)
    inicio = Column(DateTime, server_default=func.now())
    usuario = Column(String(50))
    desde = Column(Date)
    hasta = Column(Date)
    lineas = Column(Integer, default=0)
    estado = Column(String(20), default="ok")          # ok | error
    detalle = Column(Text)


class GxAlcance(Base):
    __tablename__ = "gx_alcance"
    usuario = Column(String(50), primary_key=True)
    lugares = Column(Text, default="[]")               # JSON; vacio = todos
    departamentos = Column(Text, default="[]")
