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
    from services import inv_odoo
    visto = []
    async def fake_rpc(model, method, args, kwargs=None):
        visto.append((model, method, args))
        if method == "search_count": return 1 if args[0][0][2] == "ZZ1" else 0
        return [{"default_code": "ZZ1", "name": "Maquina"}]
    inv_odoo.rpc = fake_rpc; inv_odoo.configurado = lambda: True
    u = {"rol": "comercial"}
    async with AsyncSessionLocal() as db:
        for g in ("AA", "A"):
            try: await V.cotizador({"modelo": "ZZ1", "clase": g}, db, u); F.append(f"{g} no debe cotizarse")
            except HTTPException as e:
                if e.status_code != 422: F.append(f"{g} {e.status_code}")
        try: await V.cotizador({"modelo": "REF9", "clase": "B"}, db, u); F.append("una refaccion no debe cotizarse")
        except HTTPException as e:
            if e.status_code != 404: F.append(f"refaccion {e.status_code}")
        await V.cotizador_productos("ZZ", u)
        if not any("product_tag_ids.name" in str(a) for _m, mt, a in visto if mt == "search_read"): F.append("la busqueda no filtra por maquinaria")
        r = await V.cotizador({"modelo": "ZZ1", "clase": "B"}, db, u)
        if r["precio"] != precio_por_costo(1000, 15) or any(k in r for k in ("costo", "lista")): F.append(f"B calculado {r}")
asyncio.run(main())
print("FALLAS:", F or "ninguna")

