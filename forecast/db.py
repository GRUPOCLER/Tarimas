"""Forecast comparte el motor y las sesiones de Tarimas (una sola base de datos), pero tiene su propia base declarativa:
sus tablas (prefijo fc_) no se mezclan con el registro de modelos de Tarimas."""
from sqlalchemy.orm import DeclarativeBase
from database import engine, AsyncSessionLocal, get_db  # noqa: F401  (se reexportan para el resto del paquete)


class Base(DeclarativeBase):
    pass
