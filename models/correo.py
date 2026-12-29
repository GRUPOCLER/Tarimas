"""Correo de avisos de la plataforma: una sola configuracion (fila id=1) y bitacora de envios."""
from sqlalchemy import Column, String, Integer, DateTime, Boolean, Text, func
from database import Base


class CorreoConfig(Base):
    __tablename__ = "correo_config"
    id = Column(Integer, primary_key=True)
    activo = Column(Boolean, default=False)
    servidor = Column(String(200))                  # p. ej. smtp.office365.com
    puerto = Column(Integer, default=587)
    seguridad = Column(String(10), default="starttls")   # starttls | ssl | ninguna
    usuario = Column(String(200))
    clave_cifrada = Column(Text)                     # nunca se devuelve por la API
    remitente_correo = Column(String(200))
    remitente_nombre = Column(String(100), default="Plataforma Grupo CLER")
    responder_a = Column(String(200))
    actualizado_por = Column(String(50))
    actualizado = Column(DateTime, server_default=func.now())


class CorreoEnvio(Base):
    __tablename__ = "correo_envios"
    id = Column(Integer, primary_key=True)
    fecha = Column(DateTime, server_default=func.now(), index=True)
    destino = Column(String(300))
    asunto = Column(String(200))
    motivo = Column(String(40))                      # prueba | aviso | alerta | acceso
    ok = Column(Boolean, default=False)
    error = Column(String(300))
