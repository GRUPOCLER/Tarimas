"""Ocultar conteos no validos (solo admin). Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_ocultar_conteo.py"""
import os, sys, asyncio, datetime as dt
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin
from services.permisos import usuario_actual
app = FastAPI()
for r in (inventario.router, inventario_fin.router): app.include_router(r, prefix="/api/inventario")
quien = {"rol": "admin", "sub": "adm@x.com"}
async def fake(): return {"sub": quien["sub"], "rol": "usuario", "modulos": {"inventario": quien["rol"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        for i in ("A", "B"):
            s.add(M.InvConteo(id="C" + i, nombre="Conteo " + i, alcance="x", ciego=True, estatus="abierto", creado_por="adm", fecha=dt.datetime.now(), tipo="ubicacion"))
            s.add(M.InvConteoUbic(id_conteo="C" + i, codigo="U1", bodega="B", estado="pendiente", ronda=1))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        L = "/api/inventario/conteos"
        chk(len((await c.get(L)).json()) == 2, "2 visibles")
        for rol in ("gerente", "auditor"):
            quien["rol"] = rol; chk((await c.post(L + "/CA/ocultar", json={"motivo": "prueba mal hecha"})).status_code == 403, f"{rol} no puede ocultar")
        quien["rol"] = "admin"
        chk((await c.post(L + "/CA/ocultar", json={"motivo": "x"})).status_code == 422, "motivo obligatorio")
        r = await c.post(L + "/CA/ocultar", json={"motivo": "Se creo por error con el almacen equivocado"}); chk(r.status_code == 200, f"ocultar {r.text}")
        chk((await c.post(L + "/CA/ocultar", json={"motivo": "otra vez aqui"})).status_code == 409, "ya oculto")
        chk([x["id"] for x in (await c.get(L)).json()] == ["CB"], "oculto no sale en la lista")
        o = (await c.get(L + "?ocultos=true")).json(); chk([x["id"] for x in o] == ["CA"] and o[0]["oculto_motivo"].startswith("Se creo") and o[0]["oculto_por"] == "adm@x.com" and o[0]["oculto"], f"admin ve ocultos {o}")
        quien["rol"] = "gerente"; chk([x["id"] for x in (await c.get(L + "?ocultos=true")).json()] == ["CB"], "gerente no ve ocultos aunque lo pida")
        async with AsyncSessionLocal() as s:
            chk(await s.get(M.InvConteo, "CA") is not None and len((await s.execute(select(M.InvConteoUbic).where(M.InvConteoUbic.id_conteo == "CA"))).scalars().all()) == 1, "no se borra nada")
            n = [l.accion for l in (await s.execute(select(M.InvLog))).scalars()]; chk("CONTEO_OCULTO" in n, f"historial {n}")
        quien["rol"] = "auditor"; chk((await c.post(L + "/CA/mostrar", json={})).status_code == 403, "auditor no muestra")
        quien["rol"] = "admin"; chk((await c.post(L + "/CB/mostrar", json={})).status_code == 409, "no oculto")
        chk((await c.post(L + "/CA/mostrar", json={})).status_code == 200 and len((await c.get(L)).json()) == 2, "mostrar de nuevo")
        # un conteo ciego oculto ya no esconde las existencias a los auditores
        await c.post(L + "/CA/ocultar", json={"motivo": "no valido, repetido"}); await c.post(L + "/CB/ocultar", json={"motivo": "no valido, repetido"})
        async with AsyncSessionLocal() as s:
            quien["rol"] = "auditor"; chk(not await inventario.existencias_ocultas(s, {"nivel": 2}), "conteos ocultos no bloquean existencias")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
