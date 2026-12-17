import sys, os, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from database import AsyncSessionLocal as S, engine
from models.models import Base, RehabEquipo
from routers.inventario import ocupacion_fuera_odoo
fallas=[]
async def main():
    async with engine.begin() as c: await c.run_sync(Base.metadata.create_all)
    async with S() as db:
        a=RehabEquipo(folio="REH-U00001",modelo="ZZU-1",serie="S1",estado="ubicado",ubicacion=" rx-a-01 ",grado="B")
        b=RehabEquipo(folio="REH-U00002",modelo="ZZU-1",serie="S2",estado="salido",ubicacion="RX-A-01")
        db.add_all([a,b]); await db.commit()
        r=await ocupacion_fuera_odoo(db,"RX-A-01")
        if [x["folio"] for x in r]!=["REH-U00001"]: fallas.append(str(r))
        if await ocupacion_fuera_odoo(db,"RX-A-02"): fallas.append("otra ubicacion")
        await db.delete(a); await db.delete(b); await db.commit()
asyncio.run(main()); print("FALLAS:", fallas or "ninguna")
