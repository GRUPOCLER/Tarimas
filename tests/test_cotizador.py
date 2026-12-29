import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from routers.comercial_venta import cotizar_costo, precio_por_costo
F = []
r = cotizar_costo(1000, 10, 0.85, 0.99, 10, 0.16)
# lista = 1000/0.85 = 1176.47; -10 % = 1058.82 -> termina en 5 o 9 = 1059
if r["lista"] != 1176.47 or r["precio"] != 1059 or r["bajo_costo"]: F.append(f"clase A {r}")
if r["precio_con_iva"] != round(1059 * 1.16, 2) or r["precio_tarima"] != round(1059 * 0.9, 2): F.append(f"iva/tarima {r}")
r2 = cotizar_costo(1000, 30, 0.85, 0.99, 10, 0.16)   # 823.53 < costo: piso costo/0.99 = 1010.1 -> 1015
if not r2["bajo_costo"] or r2["precio"] != precio_por_costo(1000, 30): F.append(f"piso {r2}")
if r2["precio"] < 1000: F.append("precio bajo costo")
print("FALLAS:", F or "ninguna")

# --- endpoint: AA/A = promedio de ventas; B/C = calculado; nunca devuelve costo
import asyncio
from fastapi import HTTPException
import routers.comercial_venta as V
from database import AsyncSessionLocal, engine, Base
from models.models import RehabEquipo
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async def fake_costos(db, modelos, forzar=False):
        return {"ZZ1": 1000.0}, {"iva": {"ZZ1": 0.16}, "actualizado": None, "error": None, "sin_odoo": []}
    V.costos_odoo = fake_costos
    u = {"rol": "comercial"}
    async with AsyncSessionLocal() as db:
        for i, p in enumerate((2000.0, 3000.0)): db.add(RehabEquipo(folio=f"REH-{i}", modelo="ZZ1", grado="AA", venta_precio=p, estado="vendido"))
        db.add(RehabEquipo(folio="REH-9", modelo="ZZ1", grado="A", estado="ubicado")); await db.commit()
        r = await V.cotizador({"modelo": "ZZ1", "clase": "AA"}, db, u)
        if r["tipo"] != "promedio" or r["precio"] != 2500 or r["ventas"] != 2 or r["precio_tarima"] != 2250: F.append(f"AA promedio {r}")
        if any(k in r for k in ("costo", "lista", "con_descuento")): F.append("expone costo")
        r = await V.cotizador({"modelo": "ZZ1", "clase": "A"}, db, u)
        if r["precio"] is not None or r["precio_tarima"] is not None or r["precio_con_iva"] is not None: F.append(f"A sin ventas debe quedar en blanco {r}")
        r = await V.cotizador({"modelo": "ZZ1", "clase": "B"}, db, u)
        if r["tipo"] != "calculado" or r["precio"] != precio_por_costo(1000, 15) or any(k in r for k in ("costo", "lista")): F.append(f"B calculado {r}")
asyncio.run(main())
print("FALLAS:", F or "ninguna")
