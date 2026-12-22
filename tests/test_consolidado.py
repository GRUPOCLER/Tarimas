"""Consolidado de varios conteos + 'Por acomodar (Exis)'. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_consolidado.py"""
import os, sys, asyncio, datetime as dt, io
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin, inventario_xlsx, inventario_cons
from routers.inventario_fin import calcular_final
from services.permisos import usuario_actual

app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_xlsx.router, inventario_cons.router): app.include_router(r, prefix="/api/inventario")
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
        for i, n in (("C1", "Nave 1"), ("C2", "Nave 2"), ("C3", "Nave 3")):
            s.add(M.InvConteo(id=i, nombre=n, alcance=n, ciego=True, estatus="cerrado", creado_por="admin", fecha=T, tipo="ubicacion"))
        def ub(c, cod, b): s.add(M.InvConteoUbic(id_conteo=c, codigo=cod, bodega=b, zona="ORO", estado="contada", contada_por="a@x.com", fecha_conteo=T))
        def ln(c, cod, p, e, k, ines=False): s.add(M.InvConteoLinea(id_conteo=c, codigo=cod, producto=p, producto_desc=p, esperado=e, contado=k, inesperado=ines))
        ub("C1", "ADISR1AC01N01", "ADIS"); ub("C2", "ADIS2R1AC01N01", "ADIS2"); ub("C3", "ADIS3R7AC01N01", "ADIS3")
        ln("C1", "ADISR1AC01N01", "SKU1", 10, 6)        # falta 4 en nave 1
        ln("C2", "ADIS2R1AC01N01", "SKU1", 0, 4, True)  # sobra 4 en nave 2 (el mismo producto) -> se compensa
        ln("C2", "ADIS2R1AC01N01", "SKU2", 5, 5)
        ln("C3", "ADIS3R7AC01N01", "SKU3", 0, 7, True)  # sobrante, y Odoo lo tiene en Exis -> por acomodar
        ln("C3", "ADIS3R7AC01N01", "SKU4", 0, 2, True)  # sobrante real (no esta en Exis)
        for p, c in (("SKU1", 100), ("SKU2", 10), ("SKU3", 50), ("SKU4", 20)): s.add(M.InvCosto(producto=p, costo=c, fecha=T))
        s.add(M.InvExistencia(codigo="ALM-PT/Exis/ADIS", producto="SKU3", producto_desc="SKU3", cantidad=5, reservado=0))
        s.add(M.InvExistencia(codigo="ALMACÉNPT-STOCK", producto="SKU9", producto_desc="SKU9", cantidad=3, reservado=0))
        s.add(M.InvExistencia(codigo="ADISR1AC01N01", producto="SKU1", producto_desc="SKU1", cantidad=10, reservado=0))
        await s.commit()
        # un conteo solo: SKU1 falta 4 en la nave 1 (sin compensar); con Exis tambien se calcula
        r1 = await calcular_final(s, await s.get(M.InvConteo, "C1"))
        sk1 = {x["producto"]: x for x in r1["inventario"]}
        chk(sk1["SKU1"]["falt_neto"] == 4, f"un conteo solo: faltante neto SKU1 = 4, es {sk1['SKU1']['falt_neto']}")
        chk("por_acomodar" in r1 and r1["por_conteo"] == [], "un conteo no trae por_conteo")
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        r = await c.get("/api/inventario/consolidado/final?ids=C1,C2,C3"); chk(r.status_code == 200, f"final {r.status_code} {r.text[:200]}")
        d = r.json(); sk = {x["producto"]: x for x in d["inventario"]}
        chk(sk["SKU1"]["falt"] == 4 and sk["SKU1"]["sobr"] == 4 and sk["SKU1"]["compensado"] == 4 and sk["SKU1"]["falt_neto"] == 0 and sk["SKU1"]["sobr_neto"] == 0, f"SKU1 se compensa entre naves: {sk['SKU1']}")
        chk(set(sk["SKU1"]["naves"]) == {"C1", "C2"}, "SKU1 muestra sus 2 naves")
        chk(sk["SKU3"]["exis"] == 5 and sk["SKU3"]["por_acomodar"] == 5 and sk["SKU3"]["sobr_real"] == 2, f"SKU3: 5 por acomodar y 2 reales: {sk['SKU3']}")
        chk(sk["SKU4"]["por_acomodar"] == 0 and sk["SKU4"]["sobr_real"] == 2, "SKU4 es sobrante real")
        pa = d["por_acomodar"]; chk(pa["productos"] == 1 and pa["valor"] == 250 and pa["sobrante_real_valor"] == 140, f"por acomodar: {pa['productos']} {pa['valor']} {pa['sobrante_real_valor']}")
        chk([x["producto"] for x in pa["exis_sin_cubrir"]] == ["SKU9"], f"Exis sin cubrir: {pa['exis_sin_cubrir']}")
        chk(len(d["por_conteo"]) == 3 and d["avance"]["ubicaciones"] == 3, "3 conteos, 3 ubicaciones")
        chk(d["conteo"]["estatus"] == "cerrado", "consolidado cerrado si todos lo estan")
        r = await c.get("/api/inventario/consolidado/final?ids=C1"); chk(r.status_code == 422, "con 1 solo conteo da 422")
        r = await c.get("/api/inventario/consolidado/final?ids=C1,ZZ"); chk(r.status_code == 404, f"conteo inexistente 404, dio {r.status_code}")
        r = await c.get("/api/inventario/consolidado/analisis?ids=C1,C2,C3"); chk(r.status_code == 200 and "titular" in r.json(), f"analisis {r.status_code} {r.text[:150]}")
        r = await c.get("/api/inventario/consolidado/resultados.xlsx?ids=C1,C2,C3"); chk(r.status_code == 200 and r.content[:2] == b"PK", f"xlsx {r.status_code}")
        if r.status_code == 200:
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(r.content)); chk({"Resumen", "Por conteo", "Por producto", "Por acomodar (Exis)", "Exis sin cubrir"} <= set(wb.sheetnames), f"hojas {wb.sheetnames}")
        r = await c.get("/api/inventario/consolidado/dictamen.docx?ids=C1,C2,C3"); chk(r.status_code == 200 and r.content[:2] == b"PK", f"dictamen {r.status_code} {r.text[:150] if r.status_code != 200 else ''}")
        # un conteo abierto avisa
    async with AsyncSessionLocal() as s:
        (await s.get(M.InvConteo, "C3")).estatus = "abierto"; await s.commit()
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        d = (await c.get("/api/inventario/consolidado/final?ids=C1,C2,C3")).json()
        chk(any("no esta cerrado" in a for a in d["avisos"]) and d["conteo"]["estatus"] == "abierto", "avisa si hay un conteo sin cerrar")
    # traslape: la misma ubicacion en dos conteos
    async with AsyncSessionLocal() as s:
        s.add(M.InvConteoUbic(id_conteo="C2", codigo="ADISR1AC01N01", bodega="ADIS", zona="ORO", estado="contada", contada_por="a@x.com", fecha_conteo=T))
        s.add(M.InvConteoLinea(id_conteo="C2", codigo="ADISR1AC01N01", producto="SKU1", producto_desc="SKU1", esperado=10, contado=10, inesperado=False)); await s.commit()
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        d = (await c.get("/api/inventario/consolidado/final?ids=C1,C2")).json()
        chk(any("ADISR1AC01N01" in a for a in d["avisos"]), "avisa traslape de ubicaciones")
        chk(d["avance"]["ubicaciones"] == 2, f"con traslape no se duplica la ubicacion: {d['avance']}")
    print("FALLAS:", "; ".join(FALLAS) if FALLAS else "ninguna")
asyncio.run(main())
