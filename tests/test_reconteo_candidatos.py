"""Candidatos a reconteo: no se vuelven a ofrecer las ya recontadas y confirmadas; tope de rondas al crear. DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_reconteo_candidatos.py"""
import os, sys, asyncio, datetime as dt
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_rec
from services.permisos import usuario_actual
app = FastAPI()
for r in (inventario.router, inventario_rec.router): app.include_router(r, prefix="/api/inventario")
async def fake(): return {"sub": "admin", "rol": "usuario", "modulos": {"inventario": "admin"}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
T = dt.datetime(2026, 12, 23, 10, 0)
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.Usuario(usuario="admin", password_hash="x", rol="admin", activo=True))
        s.add(M.InvConteo(id="C1", nombre="C1", alcance="x", ciego=True, estatus="abierto", creado_por="admin", fecha=T, tipo="ubicacion"))
        # U1 ronda 1 con dif | U2 ronda 2 confirmada (2 = 1 = 7) | U3 ronda 2 que difiere (7 vs 9) | U4 ronda 3 | U5 ya en reconteo | U6 ronda 1 sin dif
        for cod, ron, est in (("U1", 1, "contada"), ("U2", 2, "contada"), ("U3", 2, "contada"), ("U4", 3, "contada"), ("U5", 2, "reconteo"), ("U6", 1, "contada")):
            s.add(M.InvConteoUbic(id_conteo="C1", codigo=cod, bodega="B", zona="Z", estado=est, ronda=ron, contada_por="a@x.com", fecha_conteo=T))
        def ln(cod, e, k): s.add(M.InvConteoLinea(id_conteo="C1", codigo=cod, producto="P" + cod, producto_desc="d", esperado=e, contado=k, inesperado=False, contado_por="a@x.com"))
        ln("U1", 10, 6); ln("U2", 10, 7); ln("U3", 10, 9); ln("U4", 10, 5); ln("U5", 10, 4); ln("U6", 5, 5)
        def rd(cod, ron, k): s.add(M.InvConteoRonda(id_conteo="C1", ronda=str(ron), codigo=cod, producto="P" + cod, contado=k, contado_por="b@x.com", fecha_conteo=T))
        rd("U2", 1, 7); rd("U3", 1, 7); rd("U4", 1, 6); rd("U4", 2, 5.5)
        await s.commit()
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        base = "/api/inventario/conteos/C1/reconteo/candidatos"
        d = (await c.get(base)).json(); cods = {x["codigo"]: x for x in d["ubicaciones"]}
        chk("U1" in cods and cods["U1"]["pide_reconteo"], f"U1 (sin recontar, con dif) se ofrece: {list(cods)}")
        chk("U2" not in cods, "U2 (recontada y confirmada) ya no se ofrece")
        chk("U3" in cods and cods["U3"]["pide_reconteo"] and cods["U3"]["recontada"], "U3 (recontada pero difiere) se ofrece")
        chk("U4" not in cods, "U4 (ya tiene 3 conteos) no se ofrece para recontar: toca decidir la cantidad final")
        chk("U5" in cods and cods["U5"]["en_reconteo"], "U5 sigue visible porque esta en reconteo")
        chk("U6" not in cods, "U6 sin diferencia no se ofrece")
        d = (await c.get(base + "?recontadas=true")).json(); cods = {x["codigo"] for x in d["ubicaciones"]}
        chk("U2" in cods and "U4" in cods, "con 'mostrar recontadas' vuelven a aparecer U2 y U4")
        u4 = {x["codigo"]: x for x in d["ubicaciones"]}["U4"]; chk(not u4["pide_reconteo"] and "decidir" in u4["motivo"], f"U4 explica que toca decidir: {u4['motivo']}")
        d = (await c.get(base + "?todas=true")).json(); chk({"U1", "U2", "U3", "U4", "U6"} <= {x["codigo"] for x in d["ubicaciones"]}, "con todas aparecen todas las contadas")
        r = await c.post("/api/inventario/conteos/C1/reconteo", json={"codigos": ["U4"], "email": ""}); chk(r.status_code == 409 and r.text.find("REPETIDO") >= 0, f"U4 al tope: 409 REPETIDO, dio {r.status_code} {r.text[:120]}")
        r = await c.post("/api/inventario/conteos/C1/reconteo", json={"codigos": ["U4"], "email": "", "forzar": True}); chk(r.status_code == 200, f"con forzar se permite: {r.status_code}")
        r = await c.post("/api/inventario/conteos/C1/reconteo", json={"codigos": ["U1"], "email": ""}); chk(r.status_code == 200, f"U1 normal: {r.status_code} {r.text[:100]}")
        d = (await c.get(base)).json(); chk("U1" in {x["codigo"] for x in d["ubicaciones"]} and {x["codigo"]: x for x in d["ubicaciones"]}["U1"]["en_reconteo"], "tras mandarla, U1 queda en reconteo (no se repite como candidata)")
    print("FALLAS:", "; ".join(FALLAS) if FALLAS else "ninguna")
asyncio.run(main())
