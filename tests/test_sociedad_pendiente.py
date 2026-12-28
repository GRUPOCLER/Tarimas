"""Sociedad por origen (Odoo=ECOR, importado=su sociedad, sin sociedad=pendiente) y costos que traen las hojas. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_sociedad_pendiente.py"""
import os, sys, asyncio, datetime as dt

os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from io import BytesIO
from openpyxl import load_workbook
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M

from routers import inventario, inventario_fin, inventario_soc, inventario_xlsx, inventario_cons, inventario_rec
from routers.inventario_soc import parsea_externo, guarda_costos_archivo, PENDIENTE
app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_soc.router, inventario_xlsx.router, inventario_cons.router, inventario_rec.router): app.include_router(r, prefix="/api/inventario")
from services.permisos import usuario_actual
async def fake(): return {"sub": "adm@x.com", "rol": "usuario", "modulos": {"inventario": "admin"}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    now = dt.datetime.now()
    async with AsyncSessionLocal() as s:
        for cid, tipo, soc in (("CNT", "ubicacion", None), ("E1", "externo", None), ("E2", "externo", "Korei")):
            s.add(M.InvConteo(id=cid, nombre=cid, alcance="x", estatus="cerrado", creado_por="a", fecha=now, tipo=tipo, sociedad=soc))
            s.add(M.InvConteoUbic(id_conteo=cid, codigo=cid + "U", bodega="B", estado="contada", ronda=1))
        L = lambda cid, p, esp, con: s.add(M.InvConteoLinea(id_conteo=cid, codigo=cid + "U", producto=p, producto_desc="d", esperado=esp, contado=con, inesperado=esp == 0, veces=1))
        L("CNT", "P1", 5, 8); L("E1", "P1", 5, 3); L("E2", "P2", 4, 1)
        s.add(M.InvExistencia(codigo="ADIS-EXIS", producto="P1", producto_desc="d", cantidad=3)); s.add(M.InvExistencia(codigo="ADIS-EXIS", producto="P3", producto_desc="solo exis", cantidad=7)); s.add(M.InvCosto(producto="P1", costo=10.0)); s.add(M.InvCosto(producto="P2", costo=0.0))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        d = (await c.get("/api/inventario/consolidado/sociedades?ids=CNT,E1,E2")).json(); S = {x["sociedad"]: x for x in d["sociedades"]}
        chk([x["sociedad"] for x in d["sociedades"]] == ["ECOR", "Korei", PENDIENTE], f"orden {[x['sociedad'] for x in d['sociedades']]}")
        chk(S["ECOR"]["sobrantes"] == 30, "lo de Odoo es ECOR")
        chk(S[PENDIENTE]["faltantes"] == -20 and d["pendiente"]["skus"] == 1, "importado sin sociedad queda pendiente")
        chk(d["entre_sociedades"]["sugeridas"] == [], "lo pendiente no se compensa")
        chk(any("Pendiente" in a for a in d["avisos"]), "aviso de pendientes")
        chk([o["id"] for o in d["origenes"]] == ["E1", "E2"] and d["origenes"][0]["sociedad"] == "", f"origenes {d['origenes']}")
        r = await c.post("/api/inventario/conteos/E1/sociedad", json={"sociedad": "Raiker"}); chk(r.status_code == 200, "poner sociedad al conteo importado")
        d = (await c.get("/api/inventario/consolidado/sociedades?ids=CNT,E1,E2")).json(); S = {x["sociedad"]: x for x in d["sociedades"]}
        chk("Raiker" in S and PENDIENTE not in S and d["pendiente"] is None, f"el importado pasa a Raiker {set(S)}")
        await c.post("/api/inventario/conteos/E1/sociedad", json={"sociedad": ""})
        r = (await c.get("/api/inventario/conteos/CNT/sociedades/skus?ids=CNT,E1,E2")).json(); F = {f["producto"]: f for f in r["filas"]}
        chk(r["sociedades"] == ["ECOR", "Korei", PENDIENTE] and set(F) == {"P1", "P2", "P3"}, f"skus {r['sociedades']} {set(F)}")
        chk(F["P1"]["sistema"] == 8 and F["P1"]["contado"] == 11 and F["P1"]["estado"] == "otras" and F["P1"]["contado_otras"] == 3 and F["P1"]["exis"] == 3, f"P1 solo Odoo es sistema {F['P1']}")
        chk(F["P2"]["estado"] == "otras" and F["P2"]["sistema"] == 0 and F["P2"]["contado"] == 1, f"P2 contado en otra sociedad {F['P2']}")
        chk(F["P3"]["estado"] == "falta" and F["P3"]["sistema"] == 7 and F["P3"]["contado"] == 0 and r["cobertura"]["skus_solo_en_exis"] == 1, f"P3 solo en Exis {F['P3']} {r['cobertura']}")
        chk(r["cobertura"]["ubicaciones_sin_contar"] == 0 and r["cobertura"]["ubicaciones"] == 3, f"cobertura {r['cobertura']}")
        x = await c.get("/api/inventario/conteos/CNT/sociedades/skus.xlsx?ids=CNT,E1,E2"); chk(x.status_code == 200 and x.content[:2] == b"PK", "xlsx de skus")
        ws = load_workbook(BytesIO(x.content))["SKUs con diferencia"]; chk(ws.max_row == 4 and ws["A2"].value in ("P1", "P2"), f"filas xlsx {ws.max_row}")
        x = (await c.get("/api/inventario/conteos/CNT/sociedades/skus.csv?ids=CNT,E1,E2")).json(); ls = x["csv"].lstrip("\ufeff").splitlines()
        chk(x["nombre"].endswith(".csv") and len(ls) == 4 and ls[0].startswith("SKU,Descripcion,Costo,ECOR (Odoo) contado") and ls[1].startswith("P1,"), f"csv de skus {ls[:2]}")
        # marcar el producto lo saca de pendiente
        await c.post("/api/inventario/conteos/CNT/sociedades/asignar", json={"sociedad": "TDK Machinery", "productos": "P1"})
        d = (await c.get("/api/inventario/consolidado/sociedades?ids=CNT,E1,E2")).json(); S = {x["sociedad"]: x for x in d["sociedades"]}
        chk("TDK Machinery" in S and PENDIENTE not in S, f"marcado sale de pendiente {set(S)}")
    # costos de la hoja
    filas, cols = parsea_externo("Numero de articulo\tDescripcion\tStock actualizado\tTotal fisico\tCosto promedio\tCosto total\nP1\tx\t5\t3\t99\t500\nP2\ty\t4\t1\t7.5\t30\n")
    chk("costo" in cols and {f["producto"]: f["costo"] for f in filas} == {"P1": 99.0, "P2": 7.5}, f"parsea costo {cols} {filas}")
    async with AsyncSessionLocal() as s:
        n = await guarda_costos_archivo(s, filas); await s.commit()
        cm = {r.producto: r.costo for r in (await s.execute(M.select(M.InvCosto)) ).scalars()} if hasattr(M, "select") else None
    async with AsyncSessionLocal() as s:
        cm = {r.producto: r.costo for r in (await s.execute(select(M.InvCosto))).scalars()}
    chk(n == 1 and cm["P1"] == 10.0 and cm["P2"] == 7.5, f"el costo de Odoo manda; el de la hoja llena lo que falta {n} {cm}")
    print("FALLAS:", ", ".join(FALLAS) or "ninguna")
asyncio.run(main())
