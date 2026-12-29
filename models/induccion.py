"""Induccion y novedades: evidencia de que cada persona vio la visita guiada (ISO 9001:2015, 7.2 competencia y 7.3 toma de conciencia)."""
from sqlalchemy import Column, String, Integer, DateTime, Boolean, Index, func
from database import Base


class InduccionReg(Base):
    __tablename__ = "induccion_registros"
    id = Column(Integer, primary_key=True)
    usuario = Column(String(50), nullable=False, index=True)
    tipo = Column(String(12), nullable=False)          # general | novedades | modulo
    version = Column(Integer, nullable=False)          # version de la visita guiada (src/recorrido.js)
    modulo = Column(String(24))                        # solo cuando tipo = modulo
    resultado = Column(String(12), nullable=False)     # completada | omitida
    fecha = Column(DateTime, server_default=func.now())
    anulado = Column(Boolean, default=False)           # un reinicio anula, nunca borra: la evidencia se conserva
    __table_args__ = (Index("ix_ind_usuario_tipo", "usuario", "tipo"),)
