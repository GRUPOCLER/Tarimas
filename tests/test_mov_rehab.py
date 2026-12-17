import sys, os, asyncio
from datetime import datetime, timedelta
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from database import AsyncSessionLocal as S, engine
from models.models import Base, RehabEquipo, RehabHistorial
from routers.mov_odoo import rehabilitados_de
fallas=[]
def ok(c,m):
    if not c: fallas.append(m)
async def main():
    async with engine.begin() as c: await c.run_sync(Base.metadata.create_all)
    ahora=datetime.utcnow()
    async with S() as db:
        a=RehabEquipo(folio="REH-T00001",modelo="ZZT-100",serie="S1",estado="ubicado",ubicacion="REH-A-01",grado="B")
        b=RehabEquipo(folio="REH-T00002",modelo="ZZT-100",serie="S2",estado="por_recibir",ubicacion_prevista="REH-A-02")
        c2=RehabEquipo(folio="REH-T00003",modelo="ZZT-100",serie="S3",estado="salido",ubicacion="REH-A-03")
        db.add_all([a,b,c2]); await db.flush()
        db.add(RehabHistorial(equipo_id=a.id,fecha=ahora,usuario="alm@x",accion="UBICADO",detalle="REH-A-01"))
        await db.commit()
        r=await rehabilitados_de(db,"ZZT100",ahora-timedelta(days=1),ahora+timedelta(days=1))
        ub={e["serie"]:e for e in r["equipos"]}
        ok(set(ub)=={"S1","S2"},"activos "+str(set(ub)))
        ok(ub["S1"]["asignada_desde"].startswith("Recepción") and ub["S1"]["asignada_por"]=="alm@x","desde S1")
        ok(ub["S2"]["asignada_desde"].startswith("Precarga"),"desde S2")
        ok(len(r["movimientos"])==1,"movs")
        for x in (a,b,c2): await db.delete(x)
        await db.execute(RehabHistorial.__table__.delete().where(RehabHistorial.equipo_id==a.id)); await db.commit()
asyncio.run(main()); print("FALLAS:", fallas or "ninguna")
