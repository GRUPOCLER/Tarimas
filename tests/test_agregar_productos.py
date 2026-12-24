"""Agregar productos no contados al inicio (incidencia). Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_agregar_productos.py"""
import os, sys, asyncio, datetime as dt
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from io import BytesIO
from openpyxl import load_workbook
from routers import inventario, inventario_fin, inventario_agr, inventario_hist, inventario_xlsx
from services.permisos import usuario_actual

app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_agr.router, inventario_hist.router, inventario_xlsx.router): app.include_router(r, prefix="/api/inventario")
quien = {"rol": "auditor", "sub": "aud1@x.com"}
async def fake(): return {"sub": quien["sub"], "rol": "usuario", "modulos": {"inventario": quien["rol"]}}
app.dependency_overrides[usuario_actual] = fake
async def _alm(): return [{"codigo": "MELI", "nombre": "MERCADO LIBRE", "tipo": "almacen", "id": 1, "activo": True}, {"codigo": "ALM-PT", "nombre": "ALMACEN PASO DEL TORO", "tipo": "almacen", "id": 2, "activo": True}, {"codigo": "", "nombre": "FULL", "tipo": "ubicacion", "id": 9, "activo": True}]
inventario_agr.O.catalogo_almacenes = _alm
ODOO = {"on": True, "datos": {"OTRO2": {"existe": True, "cantidad": 2.0, "reservado": 1.0}, "HKEM3": {"existe": True, "cantidad": 20.0, "reservado": 0.0}}}
async def _ex(alm, claves):
    if not ODOO["on"]: raise RuntimeError("Odoo no responde")
    return {c.upper(): ODOO["datos"].get(c.upper(), {"existe": False, "cantidad": 0.0, "reservado": 0.0}) for c in claves}
inventario_agr.O.existencia_en_almacen = _ex
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
T = dt.datetime(2026, 12, 22, 10, 0)
URL = "/api/inventario/conteos/C1/incidencias/agregar-productos"

async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.InvConteo(id="C1", nombre="N1", alcance="n", ciego=True, estatus="abierto", creado_por="admin", fecha=T, tipo="ubicacion"))
        for cod, est in (("U1", "contada"), ("U2", "pendiente"), ("U3", "reconteo")): s.add(M.InvConteoUbic(id_conteo="C1", codigo=cod, bodega="B", zona="ORO", estado=est, contada_por="otro@x.com", fecha_conteo=T, ronda=2 if est == "reconteo" else 1))
        s.add(M.InvConteoLinea(id_conteo="C1", codigo="U1", producto="HKEM3", producto_desc="HK", esperado=10, contado=10, contado_por="otro@x.com", fecha_conteo=T, veces=1))
        s.add(M.InvExistencia(codigo="U1", producto="HKEM3", cantidad=10)); s.add(M.InvExistencia(codigo="U9", producto="NUEVO1", cantidad=1)); s.add(M.InvCosto(producto="OTRO2", costo=5))
        await s.commit()
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        r = await c.post(URL, json={"codigo": "U1", "productos": [{"producto": "NUEVO1", "cantidad": 4}, {"producto": "otro2", "cantidad": 2}, {"producto": "nuevo1", "cantidad": 1}], "detalle": "estaban atras"})
        chk(r.status_code == 200 and r.json()["agregados"] == 2 and len(r.json()["incidencias"]) == 2, f"agregar {r.status_code} {r.text[:200]}")
        async with AsyncSessionLocal() as s:
            ls = {l.producto: l for l in (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.codigo == "U1"))).scalars().all()}
            chk(ls["NUEVO1"].contado == 5 and ls["NUEVO1"].inesperado and ls["NUEVO1"].contado_por == "aud1@x.com", f"linea NUEVO1 {ls.get('NUEVO1') and ls['NUEVO1'].contado}")
            chk("OTRO2" in ls and ls["OTRO2"].contado == 2, f"linea OTRO2 con clave del catalogo {list(ls)}")
            chk(ls["HKEM3"].contado == 10, "no toca lo ya contado")
            inc = (await s.execute(select(M.InvIncidencia))).scalars().all()
            chk(len(inc) == 2 and all(i.tipo == "productos_agregados" and i.codigo == "U1" for i in inc), "incidencias")
        # producto que ya tiene cuenta: pide confirmar, luego suma
        r = await c.post(URL, json={"codigo": "U1", "productos": [{"producto": "hkem3", "cantidad": 3}]}); chk(r.status_code == 409 and r.text.find("CONFIRMAR:") >= 0, f"confirma suma {r.status_code}")
        r = await c.post(URL, json={"codigo": "U1", "productos": [{"producto": "hkem3", "cantidad": 3}], "confirmar": True}); chk(r.status_code == 200, f"suma {r.text[:150]}")
        async with AsyncSessionLocal() as s:
            l = (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.producto == "HKEM3"))).scalar_one(); chk(l.contado == 13, f"suma 13 {l.contado}")
        # clave desconocida: pide confirmar
        r = await c.post(URL, json={"codigo": "U1", "productos": [{"producto": "XYZ999", "cantidad": 1}]}); chk(r.status_code == 409 and "CONFIRMAR" in r.text, f"clave desconocida {r.status_code}")
        # validaciones
        chk((await c.post(URL, json={"codigo": "U2", "productos": [{"producto": "A", "cantidad": 1}], "confirmar": True})).status_code == 409, "pendiente rechazada")
        chk((await c.post(URL, json={"codigo": "U3", "productos": [{"producto": "A", "cantidad": 1}], "confirmar": True})).status_code == 409, "reconteo rechazada")
        chk((await c.post(URL, json={"codigo": "NOEXISTE", "productos": [{"producto": "A", "cantidad": 1}]})).status_code == 404, "ubicacion ajena")
        chk((await c.post(URL, json={"codigo": "U1", "productos": [{"producto": "A", "cantidad": 0}]})).status_code == 422, "cantidad 0")
        chk((await c.post(URL, json={"codigo": "U1", "productos": []})).status_code == 422, "lista vacia")
        r = await c.post("/api/inventario/conteos/C1/incidencias", json={"tipo": "productos_agregados", "codigo": "U1", "producto": "A", "cantidad": 1}); chk(r.status_code == 422, "no por el alta normal")
        quien["rol"] = "operador"; chk((await c.post(URL, json={"codigo": "U1", "productos": [{"producto": "A", "cantidad": 1}], "confirmar": True})).status_code == 403, "operador sin permiso"); quien["rol"] = "auditor"
        # historial y listado de incidencias del auditor
        quien["rol"] = "admin"; quien["sub"] = "adm@x.com"
        H = (await c.get("/api/inventario/conteos/C1/historial")).json(); chk(any(x["accion"] == "AGREGA_PRODUCTOS" for x in H["filas"]), "historial")
        L = (await c.get("/api/inventario/conteos/C1/incidencias")).json(); chk(sum(1 for i in L if i["tipo"] == "productos_agregados") == 3, f"lista incidencias {len(L)}")
        # virtual en fisico: almacen de Odoo
        V = dict(codigo="U1", tipo="virtual_fisico")
        r = await c.get("/api/inventario/almacenes-odoo"); chk(r.status_code == 200 and len(r.json()["almacenes"]) == 3 and r.json()["fuente"] == "odoo", f"almacenes {r.text[:150]}")
        chk((await c.post(URL, json={**V, "productos": [{"producto": "OTRO2", "cantidad": 1}], "confirmar": True})).status_code == 422, "virtual sin almacen")
        chk((await c.post(URL, json={**V, "almacen_virtual": "NO EXISTE", "productos": [{"producto": "OTRO2", "cantidad": 1}], "confirmar": True})).status_code == 422, "almacen que no es de Odoo")
        r = await c.post(URL, json={**V, "almacen_virtual": "MELI", "productos": [{"producto": "OTRO2", "cantidad": 4}], "detalle": "apartado para despacho", "confirmar": True}); chk(r.status_code == 200, f"virtual nuevo {r.text[:200]}")
        async with AsyncSessionLocal() as s:
            l = (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.codigo == "U1", M.InvConteoLinea.producto == "OTRO2"))).scalar_one(); chk(l.contado == 6, f"suma al conteo de PT {l.contado}")
        # ya contado: solo marca, no suma
        r = await c.post(URL, json={**V, "almacen_virtual": "MERCADO LIBRE", "productos": [{"producto": "HKEM3", "cantidad": 5, "ya_contado": True}]}); chk(r.status_code == 200, f"ya contado {r.text[:200]}")
        async with AsyncSessionLocal() as s:
            l = (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.producto == "HKEM3"))).scalar_one(); chk(l.contado == 13, f"ya contado no suma {l.contado}")
        chk((await c.post(URL, json={**V, "almacen_virtual": "MELI", "productos": [{"producto": "HKEM3", "cantidad": 99, "ya_contado": True}]})).status_code == 422, "marca mas de lo contado")
        chk((await c.post(URL, json={**V, "almacen_virtual": "MELI", "productos": [{"producto": "SINCUENTA", "cantidad": 1, "ya_contado": True}]})).status_code == 422, "ya contado sin cuenta")
        VF = (await c.get("/api/inventario/conteos/C1/virtual-fisico")).json()
        chk(len(VF["filas"]) == 2 and VF["piezas"] == 9 and {g["almacen"] for g in VF["por_almacen"]} == {"MELI", "MERCADO LIBRE"}, f"virtual-fisico {VF['por_almacen']}")
        chk(abs(VF["valor"] - 20.0) < 1e-6, f"valor {VF['valor']}")   # OTRO2 costo 5 x 4
        x = await c.get("/api/inventario/conteos/C1/resultados.xlsx"); chk(x.status_code == 200 and "Virtual en fisico" in load_workbook(BytesIO(x.content)).sheetnames, "hoja Excel")
        H = (await c.get("/api/inventario/conteos/C1/historial")).json(); chk(any(f["accion"] == "VIRTUAL_EN_FISICO" for f in H["filas"]), "historial virtual")
        # validacion contra la existencia del almacen virtual en Odoo
        ODOO["datos"]["HKEM3"]["cantidad"] = 0.0
        r = await c.post(URL, json={**V, "almacen_virtual": "MELI", "productos": [{"producto": "HKEM3", "cantidad": 2, "ya_contado": True}]}); chk(r.status_code == 409 and "no tiene existencia en MELI" in r.text, f"avisa sin existencia {r.status_code} {r.text[:160]}")
        r = await c.post(URL, json={**V, "almacen_virtual": "MELI", "productos": [{"producto": "HKEM3", "cantidad": 2, "ya_contado": True}], "confirmar": True}); chk(r.status_code == 200, "confirmado pese al aviso")
        ODOO["datos"]["HKEM3"]["cantidad"] = 20.0
        r = await c.post(URL, json={**V, "almacen_virtual": "MELI", "productos": [{"producto": "HKEM3", "cantidad": 3, "ya_contado": True}]}); chk(r.status_code == 200, f"con existencia no pide confirmar {r.text[:120]}")
        VF = (await c.get("/api/inventario/conteos/C1/virtual-fisico")).json(); est = {(f["producto"], f["cantidad"]): f["validacion_odoo"] for f in VF["filas"]}
        chk(est.get(("HKEM3", 2.0)) == "sin_existencia" and est.get(("HKEM3", 3.0)) == "ok" and est.get(("OTRO2", 4.0)) == "parcial", f"estados {est}")
        chk(all(f["odoo_fecha"] for f in VF["filas"] if f["validacion_odoo"] != "sin_validar"), "fecha de validacion")
        ODOO["datos"]["HKEM3"]["cantidad"] = 4.0; ODOO["datos"]["OTRO2"]["cantidad"] = 10.0
        r = await c.post("/api/inventario/conteos/C1/virtual-fisico/validar"); chk(r.status_code == 200 and r.json()["validados"] == len(VF["filas"]), f"revalidar {r.text[:200]}")
        est = {(f["producto"], f["cantidad"]): f["validacion_odoo"] for f in r.json()["filas"]}
        chk(est[("HKEM3", 2.0)] == "ok" and est[("HKEM3", 5.0)] == "parcial" and est[("OTRO2", 4.0)] == "ok", f"estados tras revalidar {est}")
        ODOO["on"] = False
        r = await c.post("/api/inventario/conteos/C1/virtual-fisico/validar"); chk(r.status_code == 200 and r.json()["sin_respuesta_odoo"] == len(VF["filas"]) and r.json()["validados"] == 0, "Odoo caido: no cambia nada")
        r = await c.post(URL, json={**V, "almacen_virtual": "MELI", "productos": [{"producto": "HKEM3", "cantidad": 1, "ya_contado": True}]}); chk(r.status_code == 200, "Odoo caido no bloquea el registro")
        chk(any(f["validacion_odoo"] == "sin_validar" for f in (await c.get("/api/inventario/conteos/C1/virtual-fisico")).json()["filas"]), "queda sin validar")
        ODOO["on"] = True
        quien["rol"] = "auditor"; chk((await c.post("/api/inventario/conteos/C1/virtual-fisico/validar")).status_code == 403, "validar es del gestor"); quien["rol"] = "admin"
        # conteo cerrado
        async with AsyncSessionLocal() as s:
            cc = await s.get(M.InvConteo, "C1"); cc.estatus = "cerrado"; await s.commit()
        chk((await c.post(URL, json={"codigo": "U1", "productos": [{"producto": "A", "cantidad": 1}], "confirmar": True})).status_code == 409, "cerrado")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
