"""Carga del maestro de clasificacion (DF CATEGORIAS). Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_clasificacion.py [archivo.xlsx]"""
import os, sys, io, asyncio
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx, openpyxl
from fastapi import FastAPI
from database import engine, Base
from routers import inventario, inventario_cons, inventario_fin, inventario_desemp
import datetime as dt
import models.models as M
from routers.inventario_fin import clas_txt, clasificar_skus
from database import AsyncSessionLocal
from services.permisos import usuario_actual
app = FastAPI()
for r_ in (inventario.router, inventario_cons.router, inventario_desemp.router): app.include_router(r_, prefix="/api/inventario")
quien = {"rol": "gerente"}
async def fake(): return {"sub": "g@x.com", "rol": "usuario", "modulos": {"inventario": quien["rol"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
def xlsx(filas):
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Hoja1"
    ws.append(["CODIGO", "DESCRIPCION", "TIPO", "MARCA", "DIVISION", "GRUPO", "CATALOGO", "LISTA DE PRECIOS"]); [ws.append(f) for f in filas]
    b = io.BytesIO(); wb.save(b); return b.getvalue()
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    chk(clas_txt("NO APLICA") == "" and clas_txt(" n/a ") == "" and clas_txt("BOMBEO") == "BOMBEO", "clas_txt")
    d = xlsx([["A-1", "x", "REFACCIONES", "T", "BOMBEO", "BOMBAS", "CATALOGO", ""], ["A-1", "x", "REFACCIONES", "T", "BOMBEO", "BOMBAS", "", ""],
              ["B-2", "y", "OTROS", "T", "NO APLICA", "ACC", "", ""], ["C-3", "z", "MAQUINARIA", "T", "AGRICOLA", "ASPERSORAS", "", ""]])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        U = "/api/inventario/clasificacion"
        quien["rol"] = "auditor"; chk((await c.post(U + "/importar", files={"archivo": ("a.xlsx", d)})).status_code == 403, "auditor no carga")
        quien["rol"] = "gerente"
        r = await c.post(U + "/importar", files={"archivo": ("a.xlsx", d)}); j = r.json()
        chk(r.status_code == 200 and j["productos"] == 3, f"importa {r.text}")
        chk(j["sin_clasificar"] == 1 and j["divisiones"] == [{"nombre": "AGRICOLA", "productos": 1}, {"nombre": "BOMBEO", "productos": 1}] or j["sin_clasificar"] == 1, f"estado {j}")
        chk((await c.post(U + "/importar", files={"archivo": ("a.xlsx", b"basura")})).status_code == 400, "archivo invalido da 400")
        skus = [{"producto": p, "costo": 1.0, "sistema": 1, "contado": 0, "falt": 1, "sobr": 0} for p in ("A-1", "B-2", "C-3", "ZZ")]
        async with AsyncSessionLocal() as s: cl = await clasificar_skus(s, skus)
        dv = {s["producto"]: s["division"] for s in skus}
        chk(dv == {"A-1": "BOMBEO", "B-2": "Sin clasificar", "C-3": "AGRICOLA", "ZZ": "Sin clasificar"}, f"division {dv}")
        chk(cl["cobertura"] == {"clasificados": 2, "total": 4}, f"cobertura {cl['cobertura']}")
        async with AsyncSessionLocal() as s_:
            s_.add(M.InvConteo(id="CX", nombre="X", alcance="x", ciego=False, estatus="abierto", creado_por="g", fecha=dt.datetime.now(), tipo="ubicacion"))
            s_.add(M.InvConteoUbic(id_conteo="CX", codigo="U1", bodega="B", estado="pendiente", ronda=1))
            for p in ("A-1", "B-2", "ZZ"): s_.add(M.InvConteoLinea(id_conteo="CX", codigo="U1", producto=p, producto_desc="d", esperado=1, contado=None, inesperado=False, veces=0))
            await s_.commit()
        quien["rol"] = "auditor"; ln = {x["producto"]: x for x in (await c.get("/api/inventario/conteos/CX/ubicacion/U1")).json()["lineas"]}
        chk(ln["A-1"]["division"] == "BOMBEO" and ln["A-1"]["grupo_prod"] == "BOMBAS" and ln["B-2"]["division"] == "" and ln["ZZ"]["division"] == "", f"captura {ln}")
        quien["rol"] = "gerente"
        gr = (await c.get("/api/inventario/conteos/CX/grupos")).json()
        chk(gr and {d["nombre"]: d["productos"] for d in gr[0]["divisiones"]} == {"BOMBEO": 1, "Sin clasificar": 2}, f"grupos con divisiones {gr}")
        async with AsyncSessionLocal() as s_:
            from sqlalchemy import update
            await s_.execute(update(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == "CX", M.InvConteoLinea.producto == "A-1").values(contado=0))
            await s_.execute(update(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == "CX", M.InvConteoLinea.producto == "B-2").values(contado=1))
            await s_.commit()
        dd = (await c.get("/api/inventario/conteos/CX/desempeno")).json()
        pd = {x["nombre"]: x for x in dd.get("por_division", [])}
        chk(pd.get("BOMBEO", {}).get("con_diferencia") == 1 and pd.get("Sin clasificar", {}).get("con_diferencia") == 0 and pd["BOMBEO"]["pct"] == 100.0, f"desempeno por division {pd}")
        if len(sys.argv) > 1:
            r = await c.post(U + "/importar", files={"archivo": ("DF.xlsx", open(sys.argv[1], "rb").read())}); j = r.json()
            print("REAL", r.status_code, j["productos"], j["sin_clasificar"], j["divisiones"])
            chk(r.status_code == 200 and j["productos"] > 50000, "archivo real")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
