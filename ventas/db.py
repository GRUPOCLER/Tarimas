"""Ventas comparte el motor y las sesiones de Tarimas (una sola base de datos), con su propia base declarativa: sus tablas (prefijo vt_) no se mezclan con las de Tarimas."""
from sqlalchemy.orm import DeclarativeBase
from database import engine, AsyncSessionLocal, get_db  # noqa: F401


class Base(DeclarativeBase):
    pass
