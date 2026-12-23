"""Respaldo de conteo: crear, descargar, verificar, restaurar. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_respaldo.py"""
import os, sys, asyncio, datetime as dt, io, gzip, json
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select, func
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_resp
from services.permisos import usuario_actual

app = FastAPI()
for r in (inventario.router, inventario_resp.router): app.include_router(r, prefix="/api/inventario")
ROL = {"v": "admin"}
async def fake(): return {"sub": "admin", "rol": ROL["v"], "modulos": {"inventario": "admin"}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
T = dt.datetime(2026, 12, 22, 10, 0)

async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.Usuario(usuario="admin", password_hash="x", rol="admin", activo=True))
        s.add(M.InvConteo(id="C1", nombre="Nave 1", alcance="n", ciego=True, estatus="pausado", creado_por="admin", fecha=T, tipo="ubicacion"))
        s.add(M.InvConteoUbic(id_conteo="C1", codigo="U1", bodega="B", zona="ORO", estado="contada", contada_por="a@x.com", fecha_conteo=T, ronda=1))
        s.add(M.InvConteoUbic(id_conteo="C1", codigo="U2", bodega="B", zona="ORO", estado="pendiente", ronda=1))
        s.add(M.InvConteoLinea(id_conteo="C1", codigo="U1", producto="P1", producto_desc="p", esperado=10, contado=8, fecha_conteo=T))
        s.add(M.InvConteoLinea(id_conteo="C1", codigo="U2", producto="P2", producto_desc="p", esperado=5, contado=None))
        s.add(M.InvConteoRonda(id_conteo="C1", ronda="1", codigo="U1", producto="P1", contado=8, fecha_conteo=T))
        s.add(M.InvIncidencia(id="I1", id_conteo="C1", fecha=T, codigo="U1", producto="P1", tipo="otro", estado="abierta"))
        s.add(M.InvExistencia(codigo="U1", producto="P1", cantidad=10, reservado=0))
        await s.commit()
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        r = await c.post("/api/inventario/conteos/C1/respaldos", json={"nota": "antes de ajustes"})
        chk(r.status_code == 200, f"crear {r.status_code} {r.text[:200]}")
        rid = r.json()["id"]; chk(r.json()["filas"]["lineas"] == 2 and r.json()["filas"]["existencias_odoo"] == 1, "filas")
        v = (await c.get(f"/api/inventario/respaldos/{rid}/verificar")).json()
        chk(v["sin_cambios"] is True, f"sin cambios al inicio {v}")
        # cambios posteriores
        async with AsyncSessionLocal() as s:
            l = (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.producto == "P1"))).scalar_one(); l.contado = 3
            u2 = (await s.execute(select(M.InvConteoUbic).where(M.InvConteoUbic.codigo == "U2"))).scalar_one(); u2.estado = "contada"; u2.ronda = 2
            s.add(M.InvConteoLinea(id_conteo="C1", codigo="U2", producto="P9", producto_desc="x", esperado=0, contado=4, inesperado=True))
            await s.commit()
        v = (await c.get(f"/api/inventario/respaldos/{rid}/verificar")).json()
        chk(not v["sin_cambios"] and len(v["lineas_cambiadas"]) == 2 and len(v["ubicaciones_cambiadas"]) == 1, f"detecta cambios {v['lineas_cambiadas']} {v['ubicaciones_cambiadas']}")
        # descargas
        g = await c.get(f"/api/inventario/respaldos/{rid}/descargar"); chk(g.status_code == 200 and json.loads(gzip.decompress(g.content))["conteo"]["id"] == "C1", "descarga")
        x = await c.get(f"/api/inventario/respaldos/{rid}/xlsx"); chk(x.status_code == 200 and x.content[:2] == b"PK", "xlsx")
        # restaurar exige confirmacion
        r = await c.post(f"/api/inventario/respaldos/{rid}/restaurar", json={}); chk(r.status_code == 422, "pide confirmar")
        r = await c.post(f"/api/inventario/respaldos/{rid}/restaurar", json={"confirmar": "C1"}); chk(r.status_code == 200, f"restaura {r.text[:200]}")
        v = (await c.get(f"/api/inventario/respaldos/{rid}/verificar")).json(); chk(v["sin_cambios"] is True, f"tras restaurar igual al respaldo {v['lineas_cambiadas']}")
        lista = (await c.get("/api/inventario/conteos/C1/respaldos")).json()
        chk(len(lista) == 2 and {x["tipo"] for x in lista} == {"manual", "previo"}, f"lista {lista}")
        # volver atras con el previo
        pid = [x["id"] for x in lista if x["tipo"] == "previo"][0]
        r = await c.post(f"/api/inventario/respaldos/{pid}/restaurar", json={"confirmar": "C1"}); chk(r.status_code == 200, "restaura el previo")
        async with AsyncSessionLocal() as s:
            n = (await s.execute(select(func.count()).select_from(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == "C1"))).scalar()
            chk(n == 3, f"el previo trae las 3 lineas ({n})")
        # cerrar guarda respaldo automatico
        r = await c.post("/api/inventario/conteos/C1/cerrar"); chk(r.status_code == 200, f"cerrar {r.text[:150]}")
        lista = (await c.get("/api/inventario/conteos/C1/respaldos")).json(); chk(any(x["tipo"] == "cierre" for x in lista), "respaldo al cerrar")
        ROL["v"] = "usuario"
        async def f2(): return {"sub": "admin", "rol": "usuario", "modulos": {"inventario": "usuario"}}
        app.dependency_overrides[usuario_actual] = f2
        r = await c.post("/api/inventario/conteos/C1/respaldos", json={}); chk(r.status_code == 403, f"auditor no puede {r.status_code}")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
