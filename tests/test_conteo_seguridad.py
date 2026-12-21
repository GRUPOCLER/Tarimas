"""Conteo ciego: no filtra cantidades, no se recaptura, auditor sin existencias; sync previa y ventana de movimientos.
Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_conteo_seguridad.py"""
import os, sys, asyncio, datetime as dt, types
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_rec, inventario_fin
from services.permisos import usuario_actual
from services import inv_odoo as O, inv_analisis as A
from services.inv_core import motivo_cantidad

app = FastAPI()
for r in (inventario.router, inventario_rec.router, inventario_fin.router): app.include_router(r, prefix="/api/inventario")
ACTOR = {"sub": "admin", "mod": "admin"}
async def fake(): return {"sub": ACTOR["sub"], "rol": "usuario", "modulos": {"inventario": ACTOR["mod"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)

def quants(): return [{"barcode": f"ADIS1R1AC0{i}N01", "clave": "SKU1", "nombre": "p", "cantidad": 10, "reservado": 0} for i in range(3)]
ODOO = {"ok": True}
async def existencias(): 
    if not ODOO["ok"]: raise RuntimeError("Odoo caido")
    return quants()
O.configurado = lambda: True
O.existencias_odoo = existencias

async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.Usuario(usuario="admin", password_hash="x", rol="admin", activo=True)); s.add(M.Usuario(usuario="aud@x.com", password_hash="x", rol="operador", activo=True)); await s.flush()
        s.add(M.UsuarioModulo(usuario="aud@x.com", modulo="inventario", rol="auditor"))
        for i in range(3): s.add(M.InvUbicacion(codigo=f"ADIS1R1AC0{i}N01", bodega="ADIS", rack="1", zona="ORO", capacidad=2, tipo="rack"))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
        B = "/api/inventario"
        # sync previa al crear: el esperado sale de Odoo y queda la sync base
        r = await c.post(B + "/conteos", json={"nombre": "Prueba ciego"}); chk(r.status_code == 200, f"crear conteo {r.status_code} {r.text[:120]}"); cid = r.json()["id"]; P = f"{B}/conteos/{cid}"
        async with AsyncSessionLocal() as s:
            cn = await s.get(M.InvConteo, cid); chk(cn.sync_base is not None, "sync_base no se guardo")
            chk((await s.execute(select(M.InvExistencia))).scalars().first() is not None, "no sincronizo antes de crear")
        # aviso sin cantidad del sistema
        ACTOR.update(sub="aud@x.com", mod="auditor")
        cod = "ADIS1R1AC00N01"
        r = await c.post(P + "/capturar", json={"codigo": cod, "lineas": [{"producto": "SKU1", "contado": 100}]}); det = r.json().get("detail", "")
        chk(r.status_code == 409 and "CONFIRMAR" in det, "no pidio confirmar x10"); chk("(10)" not in det and "sistema" not in det.split("CONFIRMAR:")[1].split("\n\n")[0], "el aviso revela la cantidad del sistema: " + det[:120])
        r = await c.post(P + "/capturar", json={"codigo": cod, "lineas": [{"producto": "SKU1", "contado": 10}]}); chk(r.status_code == 200, f"captura ok {r.status_code}")
        # recaptura bloqueada para el auditor
        r = await c.post(P + "/capturar", json={"codigo": cod, "lineas": [{"producto": "SKU1", "contado": 999}], "confirmar": True}); chk(r.status_code == 409, f"recaptura permitida: {r.status_code}")
        # existencias ocultas al auditor con conteo ciego abierto
        for u in ("/listar", "/listar/csv", f"/ubicacion/{cod}", "/producto?q=SKU"):
            r = await c.get(B + u); chk(r.status_code == 403, f"auditor ve {u}: {r.status_code}")
        m = (await c.get(B + "/mapa")).json(); chk(all(i["s"] is None for i in (m["items"] if isinstance(m, dict) else m)), "mapa muestra cantidades al auditor")
        # el gestor si ve y puede recapturar dejando huella
        ACTOR.update(sub="admin", mod="admin")
        r = await c.get(B + "/listar"); chk(r.status_code == 200, "gestor no ve existencias")
        r = await c.post(P + "/capturar", json={"codigo": cod, "lineas": [{"producto": "SKU1", "contado": 9}], "confirmar": True}); chk(r.status_code == 200, f"gestor no pudo recapturar {r.status_code}")
        async with AsyncSessionLocal() as s:
            lg = [x.accion for x in (await s.execute(select(M.InvLog))).scalars()]; chk("RECAPTURA" in lg, "no quedo registro de la recaptura")
        # cerrado el conteo, el auditor vuelve a ver existencias
        r = await c.post(P + "/cerrar"); ACTOR.update(sub="aud@x.com", mod="auditor")
        r2 = await c.get(B + "/listar"); chk(r2.status_code == 200, f"cerrado el conteo sigue oculto ({r.status_code}/{r2.status_code})")
        # Odoo caido: sync vieja -> avisa; con forzar crea
        ACTOR.update(sub="admin", mod="admin"); ODOO["ok"] = False
        async with AsyncSessionLocal() as s:
            for x in (await s.execute(select(M.InvSync))).scalars(): x.fecha = x.fecha - dt.timedelta(hours=2)
            await s.commit()
        r = await c.post(B + "/conteos", json={"nombre": "Con Odoo caido"}); chk(r.status_code == 409 and r.json()["detail"].startswith("SYNC:"), f"no aviso sync vieja: {r.status_code} {r.text[:100]}")
        r = await c.post(B + "/conteos", json={"nombre": "Con Odoo caido", "forzar": True}); chk(r.status_code == 200, f"forzar no funciono {r.status_code}")
    # texto del aviso en conteo no ciego sigue igual
    chk("(10)" in motivo_cantidad(10, 100) , "aviso no ciego cambio")
    # ventana de movimientos: parte de la sync base, no de la creacion
    T = dt.datetime(2026, 12, 22, 10, 0)
    async def movs(codigos, desde, hasta):
        return [{"fecha": "2026-12-22 09:55:00", "producto": "EQ1", "descripcion": "x", "cantidad": 2, "origen": "UB1", "destino": "CLIENTE", "tipo": "OV", "ov": "S001", "picking": "P1", "cliente": "c"}]
    O.movimientos_odoo = movs
    async def al(c): return {"whIds": [], "porCodigo": {}}
    O.almacenes_de_ubicaciones = al
    ub = [types.SimpleNamespace(codigo="UB1", estado="contada")]
    li = [types.SimpleNamespace(codigo="UB1", producto="EQ1", producto_desc="x", esperado=5, contado=3, inesperado=False, origen="", fecha_conteo=T + dt.timedelta(minutes=30), contado_por="a")]
    syncs = [types.SimpleNamespace(fecha=T - dt.timedelta(minutes=8)), types.SimpleNamespace(fecha=T + dt.timedelta(minutes=2))]
    for etiqueta, sb in (("con sync_base", T - dt.timedelta(minutes=8)), ("conteo viejo sin sync_base", None)):
        C = types.SimpleNamespace(fecha=T, fecha_cierre=T + dt.timedelta(hours=3), id="C1", sync_base=sb)
        r = await A.analizar_movimientos(C, ub, li, {}, syncs); e = r["diferencias"][0]["estado"]
        chk(e == "explicada", f"ventana ({etiqueta}): {e}")
    print("FALLAS:", "; ".join(FALLAS) if FALLAS else "ninguna")
asyncio.run(main())
