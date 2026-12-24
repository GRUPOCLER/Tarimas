"""Mesa de Control E-commerce, fase 1. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_mesa.py"""
import os, sys, asyncio, datetime as dt, json
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import mesa
from services import mesa_core as C, mesa_odoo, odoo as _o
from services.permisos import usuario_actual

app = FastAPI(); app.include_router(mesa.router, prefix="/api/mesa")
YO = {"sub": "ana", "rol": "admin"}
async def fake(): return {"sub": YO["sub"], "rol": "usuario", "modulos": {"mesa_ecom": YO["rol"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
def como(u, rol): YO["sub"], YO["rol"] = u, rol
B = "/api/mesa"

async def main():
    # reglas puras
    chk(C.alerta_exc("RESGUARDADA", 3) == "" and C.alerta_exc("RESGUARDADA", 4) == "aviso" and C.alerta_exc("RESGUARDADA", 5) == "vencida" and C.alerta_exc("REPORTADA", 9) == "", "alertas dia 4 y 5")
    chk(C.notas_requeridas(True) == ["RAIKER", "ECOR"] and C.notas_requeridas(False) == ["ECOR"], "RN-14")
    chk(C.folio_exc(dt.datetime(2026, 12, 23), ["EXC-20261223-01", "EXC-20261223-07", "EXC-20261222-09"]) == "EXC-20261223-08", "folio")
    chk(C.nc_cubren([{"company_id": 2}], True, 2, 3) is False and C.nc_cubren([{"company_id": 2}, {"company_id": 3}], True, 2, 3) and C.nc_cubren([{"company_id": 2}], False, 2, 3), "nc_cubren")
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.MesaUsuarioPlat(usuario="pau", plataforma="Liverpool"))
        s.add(M.CatalogoItem(sku="HYPER12", descripcion="Hyper doce")); s.add(M.CatalogoItem(sku="HKEM3", descripcion="Kem tres"))
        s.add(M.InvUbicacion(codigo="PT-A1", bodega="B", zona="ORO", almacen_id=1, almacen="Paso del Toro (PT)")); s.add(M.InvUbicacion(codigo="ME-A1", bodega="B", zona="ORO", almacen_id=2, almacen="Merida"))
        s.add(M.InvUbicacion(codigo="DEV-01", bodega="B", zona="BRONCE", almacen_id=1, almacen="Paso del Toro (PT)"))
        s.add(M.InvExistencia(codigo="PT-A1", producto="HYPER12", cantidad=5, reservado=4)); s.add(M.InvExistencia(codigo="ME-A1", producto="HYPER12", cantidad=9, reservado=0))
        s.add(M.InvExistencia(codigo="PT-A1", producto="HKEM3", cantidad=7, reservado=0)); s.add(M.InvExistencia(codigo="ME-A1", producto="HKEM3", cantidad=7, reservado=0))
        s.add(M.MesaParametro(clave="prioridad_almacenes", valor="PT,Merida,Puebla,Monterrey"))
        s.add(M.GuiaEnvio(llave="V1|G1", orden="V1", orden_n="V1", guia="G1", paqueteria="Estafeta", bultos=1, estado="En ruta"))
        await s.commit()
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        base = {"plataforma": "Liverpool", "tanda_folio": "TND-20261223-01", "venta_folio": "V1", "sku": "HYPER12", "descripcion": "Equipo", "piezas": 1, "causa": "guia_sin_escaneo"}
        # permisos de reportar / resguardar
        como("emb", "embarques_ecom"); r = await c.post(B + "/excepciones", json=base); chk(r.status_code == 200 and r.json()["estado"] == "REPORTADA", f"embarques reporta {r.text[:150]}")
        e1 = r.json()["id"]; chk(e1.startswith("EXC-"), "folio")
        r = await c.post(B + f"/excepciones/{e1}/resguardar", json={"ubicacion": "X1"}); chk(r.status_code == 403, "embarques no resguarda")
        r = await c.post(B + "/excepciones", json={**base, "causa": "otra"}); chk(r.status_code == 422, "causa otra pide detalle")
        r = await c.post(B + "/excepciones", json={**base, "causa": "inventada"}); chk(r.status_code == 422, "causa invalida")
        r = await c.post(B + "/excepciones", json={**base, "fecha_no_envio": "2099-01-01"}); chk(r.status_code == 422, "fecha futura")
        r = await c.post(B + "/excepciones", json={**base, "fecha_no_envio": "2026-01-01"}); chk(r.status_code == 200 and r.json()["extemporanea"], "extemporanea marcada")
        e_tarde = r.json()["id"]
        # coordinadora de plataforma solo ve la suya
        como("pau", "coord_plataforma")
        r = await c.post(B + "/excepciones", json={**base, "plataforma": "Coppel"}); chk(r.status_code == 403, "pau no reporta en Coppel")
        chk(len((await c.get(B + "/excepciones")).json()) == 2, "pau ve solo Liverpool")
        como("ana2", "coord_plataforma"); chk((await c.get(B + "/excepciones")).json() == [], "sin plataformas no ve nada")
        # resguardar (dev_op) y bandeja
        como("opa", "dev_op"); b = (await c.get(B + "/bandeja")).json(); chk(len(b["pendientes"]) == 2, "bandeja dev_op")
        r = await c.post(B + f"/excepciones/{e1}/resguardar", json={}); chk(r.status_code == 422, "pide ubicacion")
        r = await c.post(B + f"/excepciones/{e1}/resguardar", json={"ubicacion": "DEV-01", "evidencia": "foto1"}); chk(r.status_code == 200 and r.json()["estado"] == "RESGUARDADA" and r.json()["ubicacion_conocida"], f"resguarda {r.text[:100]}")
        # reutilizado de otros modulos
        chk([x["sku"] for x in (await c.get(B + "/catalogo", params={"q": "kem"})).json()] == ["HKEM3"], "catalogo")
        chk([x["codigo"] for x in (await c.get(B + "/ubicaciones", params={"q": "dev"})).json()] == ["DEV-01"], "ubicaciones del plano")
        chk((await c.get(B + "/guias", params={"venta": "v1"})).json()[0]["guia"] == "G1", "guias de Embarques")
        from PIL import Image; import io
        im = io.BytesIO(); Image.new("RGB", (300, 200), (200, 50, 50)).save(im, "JPEG")
        r = await c.post(B + f"/excepciones/{e1}/fotos", files={"archivo": ("a.jpg", im.getvalue(), "image/jpeg")}, data={"nota": "caja"}); chk(r.status_code == 200, f"foto sube {r.text[:120]}")
        fl = (await c.get(B + f"/excepciones/{e1}/fotos")).json(); chk(len(fl) == 1, "foto lista")
        v = await c.get(B + f"/fotos/{fl[0]['id']}", params={"mini": True}); chk(v.status_code == 200 and v.headers["content-type"] == "image/jpeg", "foto se ve")
        como("emb", "embarques_ecom"); chk((await c.delete(B + f"/fotos/{fl[0]['id']}")).status_code == 403, "embarques no borra fotos"); como("opa", "dev_op")
        r = await c.post(B + "/almacenes/sugerir", json={"items": [{"sku": "HYPER12", "piezas": 3}, {"sku": "HKEM3", "piezas": 2}]})
        j = r.json(); chk(j["sugerido"] == "Merida" and not j["almacenes"][0]["cubre"] and j["almacenes"][0]["faltan"][0]["sku"] == "HYPER12" and j["almacenes"][0]["faltan"][0]["disponible"] == 1, f"almacen sugerido {j}")
        j = (await c.post(B + "/almacenes/sugerir", json={"items": [{"sku": "HKEM3", "piezas": 2}]})).json(); chk(j["sugerido"] == "PT", f"respeta prioridad {j['sugerido']}")
        j = (await c.post(B + "/almacenes/sugerir", json={"items": [{"sku": "HYPER12", "piezas": 99}]})).json(); chk(j["sugerido"] is None and "Ningun almacen" in j["nota"], "ninguno cubre")
        r = await c.post(B + f"/excepciones/{e1}/resguardar", json={"ubicacion": "DEV-01"}); chk(r.status_code == 409, "no resguarda dos veces")
        r = await c.post(B + f"/excepciones/{e_tarde}/resguardar", json={"ubicacion": "DEV-02"}); chk(r.status_code == 200, "resguarda la 2")
        # la segunda es mas reciente; la primera la hacemos mas antigua (hace 6 dias)
        async with AsyncSessionLocal() as s:
            x = await s.get(M.MesaExcepcion, e1); x.fecha_resguardo = C.ahora_mx() - dt.timedelta(days=6)
            y = await s.get(M.MesaExcepcion, e_tarde); y.fecha_resguardo = C.ahora_mx() - dt.timedelta(days=4); await s.commit()
        como("adm", "dev_adm"); b = (await c.get(B + "/bandeja")).json()
        chk([p["id"] for p in b["pendientes"]] == [e1, e_tarde] and b["vencidas"] == 1 and b["avisos"] == 1, f"bandeja dev_adm vencida primero {[ (p['id'],p['alerta']) for p in b['pendientes']]}")
        ru = (await c.get(B + "/excepciones/reutilizables", params={"sku": "hyper-12"})).json(); chk([x["id"] for x in ru] == [e1, e_tarde], "FIFO en reutilizables y SKU normalizado")
        r = await c.post(B + f"/excepciones/{e_tarde}/reutilizar", json={"venta_nueva": "V9"}); chk(r.status_code == 409 and "FIFO" in r.text, f"FIFO bloquea {r.text[:120]}")
        r = await c.post(B + f"/excepciones/{e_tarde}/reutilizar", json={"venta_nueva": "V9", "motivo_fifo": "la otra esta danada"}); chk(r.status_code == 200 and r.json()["estado"] == "REUTILIZADA", "FIFO con motivo")
        r = await c.post(B + f"/excepciones/{e1}/reutilizar", json={}); chk(r.status_code == 422, "pide venta nueva")
        como("opa", "dev_op"); r = await c.post(B + f"/excepciones/{e1}/devolucion", json={}); chk(r.status_code == 403, "dev_op no decide")
        como("adm", "dev_adm"); r = await c.post(B + f"/excepciones/{e1}/devolucion", json={"motivo": "dia 5", "tiene_factura_raiker": True}); chk(r.status_code == 200 and r.json()["estado"] == "DEVOLUCION", "devolucion")
        ref = (await c.get(B + f"/excepciones/{e1}/referencia-nc")).json(); chk(ref["referencia"] == e1 and ref["notas"] == 2, f"referencia 2 notas {ref}")
        como("fac", "facturista"); chk(len((await c.get(B + "/bandeja")).json()["pendientes"]) == 1, "bandeja facturista")
        # sincronizacion: una sola nota no cierra (falta Raiker); con las dos si
        async with AsyncSessionLocal() as s:
            p = {"company_ecor_id": "2", "company_raiker_id": "3"}
            for k, v in p.items(): s.add(M.MesaParametro(clave=k, valor=v))
            await s.commit()
        async def leer1(fol): return {fol[0]: [{"name": "NC-1", "company_id": 2, "compania": "ECOR"}]}
        async def leer2(fol): return {fol[0]: [{"name": "NC-1", "company_id": 2, "compania": "ECOR"}, {"name": "NC-2", "company_id": 3, "compania": "Raiker"}]}
        async with AsyncSessionLocal() as s:
            r1 = await mesa.sincronizar_excepciones(s, "sistema", leer1); chk(r1["cerradas"] == [] , f"una nota no cierra {r1}")
            r2 = await mesa.sincronizar_excepciones(s, "sistema", leer2); chk(r2["cerradas"] == [e1], f"dos notas cierran {r2}")
        d = (await c.get(B + f"/excepciones/{e1}")).json(); chk(d["estado"] == "CERRADA" and [h["accion"] for h in d["historial"]] == ["REPORTADA", "RESGUARDADA", "FOTO", "DEVOLUCION", "CERRADA"], f"historial {[h['accion'] for h in d['historial']]}")
        chk(d["historial"][-1]["usuario"] == "sistema", "cierre por sistema en la bitacora")
        como("fac", "facturista"); r = await c.post(B + "/sincronizar"); chk(r.status_code in (200, 502), "facturista puede sincronizar")
        como("emb", "embarques_ecom"); r = await c.post(B + "/sincronizar"); chk(r.status_code == 403, "embarques no sincroniza")
        # resumen y bitacora
        como("ger", "gerente"); rs = (await c.get(B + "/excepciones/resumen")).json(); chk(rs["por_estado"]["CERRADA"] == 1 and rs["por_estado"]["REUTILIZADA"] == 1, f"resumen {rs}")
        chk(len((await c.get(B + "/bitacora", params={"folio": e1})).json()) == 5, "gerente ve bitacora")
        como("opa", "dev_op"); chk((await c.get(B + "/bitacora")).status_code == 403, "dev_op no ve bitacora")
        # parametros
        como("ger", "gerente"); chk((await c.get(B + "/parametros")).status_code == 200, "gerente ve parametros"); r = await c.put(B + "/parametros", json={"cortes": "08:00"}); chk(r.status_code == 403, "gerente no edita")
        como("root", "admin")
        r = await c.put(B + "/parametros", json={"cortes": "08:00,12:00", "tolerancia_importe": "2.50"}); chk(r.status_code == 200 and r.json()["cambiados"] == 2, f"admin edita {r.text}")
        chk((await c.put(B + "/parametros", json={"inventado": "1"})).status_code == 422, "parametro desconocido")
        chk((await c.put(B + "/parametros", json={"mapa_almacenes": "{mal"})).status_code == 422, "json invalido")
        chk((await c.put(B + "/parametros", json={"min_validada": "abc"})).status_code == 422, "entero invalido")
        chk((await c.put(B + "/parametros", json={"dias_aviso_exc": "7"})).status_code == 422, "aviso > vence")
        b = (await c.get(B + "/bitacora", params={"entidad": "PARAMETRO"})).json(); chk(len(b) == 2 and "08:00" in b[0]["detalle"] + b[1]["detalle"], "cambios de parametros en bitacora")
        r = await c.put(B + "/usuarios-plataformas", json={"usuario": "pau", "plataformas": ["Liverpool", "Coppel"]}); chk(r.status_code == 200, "asigna plataformas")
        como("pau", "coord_plataforma"); chk((await c.post(B + "/excepciones", json={**base, "plataforma": "Coppel"})).status_code == 200, "ahora si reporta en Coppel")
        como("opa", "dev_op"); chk((await c.get(B + "/usuarios-plataformas")).status_code == 403, "solo admin ve asignaciones")
        yo = (await c.get(B + "/yo")).json(); chk(yo["permisos"]["resguardar_exc"] and not yo["permisos"]["decidir_exc"], "permisos en /yo")
        # diagnostico de Odoo con Odoo simulado
        campos = {"sale.order": ["name", "state", "amount_total", "company_id"], "account.move": ["name", "state", "amount_total", "invoice_origin", "ref", "move_type", "company_id"]}
        async def f_fields(m): return {k: {} for k in campos.get(m, [])} if m in campos else {}
        async def f_rpc(m, meth, args, kw=None, **k):
            return [{"id": 1, "name": "ECOR"}] if m == "res.company" else [{"id": 5, "name": "PT", "code": "PT", "company_id": [1, "ECOR"]}]
        _o_f, _o_r = _o._fields, _o._rpc; _o._fields, _o._rpc = f_fields, f_rpc
        como("root", "admin"); d = (await c.get(B + "/odoo/diagnostico")).json(); _o._fields, _o._rpc = _o_f, _o_r
        mm = {m["modelo"]: m for m in d["modelos"]}
        chk(mm["sale.order"]["existe"] and mm["sale.order"]["faltan"] == [] and not mm["stock.quant"]["existe"] and any("UUID" in x for x in mm["account.move"]["faltan"]), f"diagnostico {mm}")
        chk(d["companias"][0]["nombre"] == "ECOR" and d["almacenes"][0]["codigo"] == "PT" and d["ok"] is False, "companias y almacenes")
        como("emb", "embarques_ecom"); chk((await c.get(B + "/odoo/diagnostico")).status_code == 403, "solo admin diagnostica")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
