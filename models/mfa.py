"""Segundo factor de autenticacion (TOTP, app autenticadora). Una fila por persona; la semilla va cifrada."""
from sqlalchemy import Column, String, Integer, DateTime, Boolean, Text, func
from database import Base


class UsuarioMFA(Base):
    __tablename__ = "usuario_mfa"
    usuario = Column(String(50), primary_key=True)
    secreto_cifrado = Column(Text, nullable=False)
    activo = Column(Boolean, default=False)          # False = la semilla se genero pero aun no se confirmo con un codigo
    ultimo_paso = Column(Integer, default=0)         # ultimo intervalo de 30 s aceptado: un codigo no se puede usar dos veces
    recuperacion = Column(Text)                      # JSON con las huellas SHA-256 de los codigos de recuperacion sin usar
    activado = Column(DateTime)
    creado = Column(DateTime, server_default=func.now())
