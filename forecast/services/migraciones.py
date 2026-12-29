"""Migraciones ligeras e idempotentes: agregan columnas nuevas a tablas que ya existen en produccion
(create_all crea tablas nuevas pero no modifica las existentes). Cada entrada se aplica solo si falta la columna."""
from sqlalchemy import inspect, text

COLUMNAS = [
    ("fc_forecast_corridas", "oficial", "BOOLEAN DEFAULT FALSE"),
    ("fc_forecast_valores", "rmse", "FLOAT"),
    ("fc_forecast_valores", "sesgo_prueba", "FLOAT"),
    ("fc_forecast_valores", "tendencia", "VARCHAR(10)"),
    ("fc_productos", "lead_time_odoo", "FLOAT"),
    ("fc_productos", "moq", "FLOAT"),
    ("fc_productos", "moq_odoo", "FLOAT"),
    ("fc_productos", "multiplo", "FLOAT"),
    ("fc_productos", "criticidad", "FLOAT"),
    ("fc_ventas", "vendedor", "VARCHAR(150)"),
    ("fc_oc_abiertas", "tipo", "VARCHAR(12)"),
    ("fc_oc_abiertas", "fecha_orden", "DATE"),
    ("fc_productos", "ultima_compra", "DATE"),
    ("fc_productos", "ultima_compra_cant", "FLOAT"),
    ("fc_productos", "ultima_compra_proveedor", "VARCHAR(150)"),
    ("fc_ventas_perdidas", "atipica_id", "INTEGER"),
    ("fc_atipicas", "impacto", "FLOAT"),
    ("fc_ventas", "equipo", "VARCHAR(150)"),
    ("fc_ventas", "etiquetas", "VARCHAR(500)"),
    ("fc_ajustes", "categoria", "VARCHAR(30)"),
]


# indices que sobran porque un indice compuesto ya los cubre: solo cuestan espacio y hacen mas lentas las cargas
INDICES_SOBRANTES = ["ix_fc_ventas_sku", "ix_fc_ventas_canal", "ix_fc_forecast_valores_corrida_id"]


async def aplicar(engine):
    async with engine.begin() as c:
        existentes = await c.run_sync(lambda s: {t: {col["name"] for col in inspect(s).get_columns(t)} for t in inspect(s).get_table_names()})
        for tabla, col, ddl in COLUMNAS:
            if tabla in existentes and col not in existentes[tabla]:
                await c.execute(text(f"ALTER TABLE {tabla} ADD COLUMN {col} {ddl}"))
                print(f"[migracion] {tabla}.{col} agregada", flush=True)
        for ix in INDICES_SOBRANTES:
            await c.execute(text(f"DROP INDEX IF EXISTS {ix}"))
