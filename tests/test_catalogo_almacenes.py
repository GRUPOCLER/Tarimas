"""Catalogo de almacenes de Odoo (warehouses + ubicaciones raiz) y existencia por almacen. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_catalogo_almacenes.py"""
import os, sys, asyncio
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_agr
from services import inv_odoo as O
from services.permisos import usuario_actual

FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
LLAM = []
ODOO = {"on": True}
async def rpc(model, method, args, kwargs=None):
    if not ODOO["on"]: raise RuntimeError("Odoo caido")
    dom = args[0] if args else []; LLAM.append((model, dom))
    if model == "stock.warehouse":
        ws = [{"id": 1, "name": "ALMACEN PASO DEL TORO", "code": "ALM-PT", "active": True}, {"id": 2, "name": "MELI VIEJO", "code": "MV", "active": False}]
        nom = [c for c in dom if isinstance(c, list) and c[0] == "name"]
        return [w for w in ws if not nom or w["name"] == nom[0][2] or w["code"] == nom[0][2]]
    if model == "stock.location":
        if any(isinstance(c, list) and c[0] == "id" and c[1] == "in" for c in dom): return [{"id": 20, "barcode": "MER-A1", "complete_name": "ALM-MER/Stock/A1"}, {"id": 21, "barcode": False, "complete_name": "ALM-MER/Stock/SIN-CODIGO"}]
        if any(isinstance(c, list) and c[0] == "usage" and c[2] == "internal" for c in dom): return [{"id": 20, "barcode": "MER-A1", "complete_name": "ALM-MER/Stock/A1"}, {"id": 22, "barcode": "MER-V", "complete_name": "ALM-MER/Stock/V"}]
        raiz = [{"id": 10, "name": "MELI", "complete_name": "MELI", "active": True}, {"id": 11, "name": "ALM-PT", "complete_name": "ALM-PT", "active": True}, {"id": 12, "name": "FULL", "complete_name": "FULL", "active": True}]
        if any(isinstance(c, list) and c[0] == "usage" and c[2] == "view" for c in dom): return raiz
        nom = [c for c in dom if isinstance(c, list) and c[0] in ("complete_name", "name")]
        return [r for r in raiz if nom and r["name"] == nom[0][2]]
    if model == "product.product": return [{"id": 5, "default_code": "HKEM3"}]
    if model == "stock.quant":
        if any(isinstance(c, list) and c[0] == "quantity" for c in dom): return [{"product_id": [5, "HK"], "location_id": [20, "x"], "quantity": 4, "reserved_quantity": 1}, {"product_id": [5, "HK"], "location_id": [21, "y"], "quantity": 2, "reserved_quantity": 0}]
        return [{"product_id": [5, "x"], "quantity": 7, "reserved_quantity": 2}]
O.rpc = rpc

async def main():
    cat = await O.catalogo_almacenes()
    nombres = {a["nombre"]: a for a in cat}
    chk(set(nombres) == {"ALMACEN PASO DEL TORO", "MELI VIEJO", "MELI", "FULL"}, f"catalogo {list(nombres)}")   # ALM-PT raiz no se duplica: ya es el codigo del warehouse
    chk(nombres["FULL"]["tipo"] == "ubicacion" and nombres["ALMACEN PASO DEL TORO"]["tipo"] == "almacen", "tipos")
    chk(cat[-1]["activo"] is False or not nombres["MELI VIEJO"]["activo"], "archivados al final / marcados")
    LLAM.clear(); r = await O.existencia_en_almacen("ALM-PT", ["hkem3"]); q = [d for m, d in LLAM if m == "stock.quant"][0]
    chk(r["HKEM3"] == {"existe": True, "cantidad": 7.0, "reservado": 2.0} and ["location_id.warehouse_id", "=", 1] in q, f"por warehouse {r} {q}")
    LLAM.clear(); r = await O.existencia_en_almacen("FULL", ["HKEM3"]); q = [d for m, d in LLAM if m == "stock.quant"][0]
    chk(["location_id", "child_of", 12] in q, f"por ubicacion raiz {q}")
    try: await O.existencia_en_almacen("NO EXISTE", ["X"]); chk(False, "debe fallar")
    except ValueError: pass
    LLAM.clear(); e = await O.existencias_almacen("ALM-PT", incluir_vacias=True); q = [d for m, d in LLAM if m == "stock.quant"][0]
    chk({f["codigo"] for f in e["filas"]} == {"MER-A1", "ALM-MER/Stock/SIN-CODIGO"}, f"codigo = barras o nombre completo {e['filas']}")
    chk(["location_id.warehouse_id", "=", 1] in q and ["quantity", ">", 0] in q, f"dominio quants {q}")
    chk([v["codigo"] for v in e["vacias"]] == ["MER-V"], f"vacias {e['vacias']}")
    # endpoint: Odoo caido -> respaldo con almacenes conocidos y el motivo
    app = FastAPI(); app.include_router(inventario.router, prefix="/api/inventario"); app.include_router(inventario_agr.router, prefix="/api/inventario")
    async def fake(): return {"sub": "a@x.com", "rol": "usuario", "modulos": {"inventario": "auditor"}}
    app.dependency_overrides[usuario_actual] = fake
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.InvUbicacion(codigo="U1", almacen="ALMACEN PASO DEL TORO")); await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        ODOO["on"] = False; inventario_agr._alm.update({"t": 0, "lista": [], "error": ""})
        j = (await c.get("/api/inventario/almacenes-odoo")).json()
        chk(j["fuente"] == "local" and j["almacenes"][0]["nombre"] == "ALMACEN PASO DEL TORO" and "Odoo caido" in j["aviso"], f"respaldo {j}")
        ODOO["on"] = True
        j = (await c.get("/api/inventario/almacenes-odoo?refrescar=true")).json()
        chk(j["fuente"] == "odoo" and len(j["almacenes"]) == 4 and j["aviso"] == "", f"odoo {j['fuente']} {len(j['almacenes'])}")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
