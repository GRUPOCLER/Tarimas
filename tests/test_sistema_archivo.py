"""Carga de la existencia del sistema (columna de stock de la hoja) a un conteo importado y a los consolidados que lo contienen. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_sistema_archivo.py"""
import os, sys, asyncio, io, datetime as dt
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from openpyxl import Workbook
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin, inventario_soc
app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_soc.router): app.include_router(r, prefix="/api/inventario")
from services.permisos import usuario_actual
async def fake(): return {"sub": "adm@x.com", "email": "adm@x.com", "rol": "usuario", "modulos": {"inventario": "admin"}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    now = dt.datetime.now(); cod = "EXT1|EXTERNO"
    async with AsyncSessionLocal() as s:
        for cid, tipo in (("EXT1", "externo"), ("CON1", "consolidado")):
            s.add(M.InvConteo(id=cid, nombre=cid, alcance="x", estatus="cerrado", creado_por="a", fecha=now, tipo=tipo, sociedad="Raiker" if cid == "EXT1" else None))
            s.add(M.InvConteoUbic(id_conteo=cid, codigo=cod, bodega="B", estado="contada", ronda=1))
        for cid, o in (("EXT1", None), ("CON1", "EXT1")):
            s.add(M.InvConteoLinea(id_conteo=cid, codigo=cod, producto="A1", producto_desc="d", esperado=0, contado=10, inesperado=True, veces=1, id_origen=o))
        s.add(M.InvCosto(producto="A1", costo=5.0)); s.add(M.InvCosto(producto="B2", costo=3.0)); await s.commit()
    wb = Workbook(); ws = wb.active; ws.title = "H"; ws.append(["Numero de articulo", "Descripcion", "Stock actualizado", "Total fisico"]); ws.append(["A1", "d", 12, 10]); ws.append(["B2", "otro", 7, 0])
    b = io.BytesIO(); wb.save(b)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        f = lambda a: dict(files={"archivo": ("h.xlsx", b.getvalue())}, data={"hoja": "H", "aplicar": a})
        r = (await c.post("/api/inventario/conteos/EXT1/sistema-archivo", **f("false"))).json()
        chk(not r["aplicado"] and r["cambian"] == 1 and r["agregan"] == 1 and r["valor_agregado"] == 21 and sorted(r["conteos"]) == ["CON1", "EXT1"], f"vista previa {r}")
        async with AsyncSessionLocal() as s: chk(all(num == 0 for num in [l.esperado for l in (await s.execute(select(M.InvConteoLinea))).scalars()]), "la vista previa no cambia nada")
        r = (await c.post("/api/inventario/conteos/EXT1/sistema-archivo", **f("true"))).json(); chk(r["aplicado"], f"aplica {r}")
        async with AsyncSessionLocal() as s:
            L = {(l.id_conteo, l.producto): l for l in (await s.execute(select(M.InvConteoLinea))).scalars()}
            chk(L[("EXT1", "A1")].esperado == 12 and not L[("EXT1", "A1")].inesperado and L[("CON1", "A1")].esperado == 12, "A1 con sistema en el original y en el consolidado")
            chk(L[("EXT1", "B2")].esperado == 7 and L[("EXT1", "B2")].contado == 0 and L[("CON1", "B2")].esperado == 7 and L[("CON1", "B2")].id_origen == "EXT1", "B2 agregado con contado 0")
        r = (await c.post("/api/inventario/conteos/EXT1/sistema-archivo", **f("true"))).json(); chk(r["cambian"] == 0 and r["agregan"] == 0, "no duplica")
        r = await c.post("/api/inventario/conteos/CON1/sistema-archivo", **f("false")); chk(r.status_code == 404, "solo conteos importados")
        # reporte de existencias SAP (solo clave + existencia)
        wb2 = Workbook(); w2 = wb2.active; w2.title = "SAP"; w2.append(["Resumen de existencias"]); w2.append(["Numero de articulo", "Descripcion", "En stock"]); w2.append(["A1", "d", 30]); w2.append(["A1", "d", 5]); w2.append(["C3", "no contado", 8]); w2.append(["Z9", "cero", 0])
        b2 = io.BytesIO(); wb2.save(b2)
        g = lambda ap, ag: dict(files={"archivo": ("s.xlsx", b2.getvalue())}, data={"hoja": "SAP", "aplicar": ap, "agregar_no_contados": ag})
        r = (await c.post("/api/inventario/existencias-sap/hojas", files={"archivo": ("s.xlsx", b2.getvalue())})).json(); chk(r["hojas"] and r["hojas"][0]["renglones"] == 3, f"hojas sap {r}")
        r = (await c.post("/api/inventario/conteos/EXT1/sistema-sap", **g("false", "false"))).json()
        chk(r["en_reporte"] == 3 and r["cambian"] == 1 and r["agregan"] == 0 and r["no_contados"] == 1, f"vista previa sap {r}")
        r = (await c.post("/api/inventario/conteos/EXT1/sistema-sap", **g("true", "false"))).json()
        async with AsyncSessionLocal() as s:
            L = {(l.id_conteo, l.producto): l for l in (await s.execute(select(M.InvConteoLinea))).scalars()}
            chk(L[("EXT1", "A1")].esperado == 35 and L[("CON1", "A1")].esperado == 35 and ("EXT1", "C3") not in L, "A1 con la existencia total y sin agregar lo no contado")
        r = (await c.post("/api/inventario/conteos/EXT1/sistema-sap", **g("true", "true"))).json()
        async with AsyncSessionLocal() as s:
            L = {(l.id_conteo, l.producto): l for l in (await s.execute(select(M.InvConteoLinea))).scalars()}
            chk(L[("EXT1", "C3")].esperado == 8 and L[("EXT1", "C3")].contado == 0 and L[("CON1", "C3")].id_origen == "EXT1", "C3 agregado como faltante a peticion")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
