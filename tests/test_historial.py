"""Historial, fusion de claves en todo el conteo y cortes. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_historial.py"""
import os, sys, asyncio, datetime as dt, json, gzip
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin, inventario_resp, inventario_hist, inventario_xlsx
from services.permisos import usuario_actual

app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_resp.router, inventario_hist.router, inventario_xlsx.router): app.include_router(r, prefix="/api/inventario")
async def fake(): return {"sub": "admin", "rol": "usuario", "modulos": {"inventario": "admin"}}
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
        s.add(M.InvConteo(id="C1", nombre="N1", alcance="n", ciego=True, estatus="pausado", creado_por="admin", fecha=T, tipo="ubicacion"))
        for cod in ("U1", "U2", "U3"): s.add(M.InvConteoUbic(id_conteo="C1", codigo=cod, bodega="B", zona="ORO", estado="contada", contada_por="a@x.com", fecha_conteo=T))
        L = lambda cod, p, e, k, ines=False: s.add(M.InvConteoLinea(id_conteo="C1", codigo=cod, producto=p, producto_desc=p, esperado=e, contado=k, inesperado=ines, fecha_conteo=T))
        L("U1", "HKEM3", 10, 4); L("U1", "Hkem3", 0, 6, True)     # misma ubicacion: se suma
        L("U2", "hkem3", 0, 5, True)                              # otra ubicacion: solo cambia la clave
        L("U3", "HYPER12", 8, 8); L("U3", "HYPER1", 0, 2, True)   # error de escritura (parecida)
        s.add(M.InvExistencia(codigo="U1", producto="HKEM3", cantidad=10)); s.add(M.InvExistencia(codigo="U3", producto="HYPER12", cantidad=8))
        s.add(M.InvCosto(producto="HKEM3", costo=100)); s.add(M.InvCosto(producto="HYPER12", costo=50))
        await s.commit()
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        P = (await c.get("/api/inventario/conteos/C1/claves/propuestas")).json()
        d = {x["de"]: x for x in P["propuestas"]}
        chk(set(d) == {"Hkem3", "hkem3", "HYPER1"}, f"propuestas {list(d)}")
        chk(d["Hkem3"]["tipo"] == "formato" and d["Hkem3"]["a"] == "HKEM3" and d["Hkem3"]["valor"] == 600, f"formato {d.get('Hkem3')}")
        chk(d["HYPER1"]["tipo"] == "parecida" and d["HYPER1"]["a"] == "HYPER12", "parecida")
        r = await c.post("/api/inventario/conteos/C1/claves/fusionar", json={"items": [{"de": "Hkem3", "a": "HKEM3"}, {"de": "hkem3", "a": "HKEM3"}]}); chk(r.status_code == 200, f"fusionar {r.text[:200]}")
        r2_ = await c.post("/api/inventario/conteos/C1/claves/fusionar", json={"items": [{"de": "X", "a": "NOEXISTE"}]}); chk(r2_.status_code == 422, "rechaza clave desconocida")
        async with AsyncSessionLocal() as s:
            ls = {(l.codigo, l.producto): l for l in (await s.execute(select(M.InvConteoLinea))).scalars().all()}
            chk(ls[("U1", "HKEM3")].contado == 10, f"suma en misma ubicacion {ls[('U1','HKEM3')].contado}")
            chk(("U2", "HKEM3") in ls and ls[("U2", "HKEM3")].contado == 5 and ("U2", "hkem3") not in ls, "renombra en otra ubicacion")
        P = (await c.get("/api/inventario/conteos/C1/claves/propuestas")).json(); chk([x["de"] for x in P["propuestas"]] == ["HYPER1"], f"quedan {P['propuestas']}")
        rs = (await c.get("/api/inventario/conteos/C1/respaldos")).json(); chk(any(x["tipo"] == "previo" and "Hkem3" in x["nota"] for x in rs), "respaldo previo automatico")
        # historial
        H = (await c.get("/api/inventario/conteos/C1/historial")).json()
        chk(sum(1 for x in H["filas"] if x["accion"] == "FUSION_CLAVES") == 2 and "FUSION_CLAVES" in H["acciones"], f"historial {[x['accion'] for x in H['filas']]}")
        H2 = (await c.get("/api/inventario/conteos/C1/historial", params={"accion": "FUSION_CLAVES", "q": "hkem3"})).json(); chk(len(H2["filas"]) == 2, "filtro")
        x = await c.get("/api/inventario/conteos/C1/historial.xlsx"); chk(x.status_code == 200 and x.content[:2] == b"PK", "historial xlsx")
        # corte
        k = await c.post("/api/inventario/conteos/C1/cortes", json={"nota": "antes de ajustes"}); chk(k.status_code == 200, f"corte {k.text[:300]}")
        kid = k.json()["id"]; chk("valor" in k.json()["resumen"], f"resumen {list(k.json()['resumen'])}")
        chk(len((await c.get("/api/inventario/conteos/C1/cortes")).json()) == 1, "lista cortes")
        g = await c.get(f"/api/inventario/cortes/{kid}/descargar"); chk(g.status_code == 200 and "conteo" in json.loads(gzip.decompress(g.content)), "descarga corte")
        x = await c.get(f"/api/inventario/cortes/{kid}/xlsx"); chk(x.status_code == 200 and x.content[:2] == b"PK", f"corte xlsx {x.status_code}")
        H = (await c.get("/api/inventario/conteos/C1/historial", params={"accion": "CORTE_GUARDADO"})).json(); chk(len(H["filas"]) == 1, "corte queda en el historial")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
