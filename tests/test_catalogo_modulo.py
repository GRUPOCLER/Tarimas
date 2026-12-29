"""Catalogo como modulo propio + productos por registrar. DATABASE_URL="postgresql://postgres@127.0.0.1:5544/tar_t" python3 tests/test_catalogo_modulo.py"""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
import main
from sqlalchemy import delete
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario, UsuarioModulo, CatalogoItem, CatalogoOdoo, CatalogoHistorial, Producto, Entrega, OVLinea, OrdenVenta
from services.auth import hashear_password
from services import odoo as odoo_srv

fallas = []
def ok(c, m):
    if not c: fallas.append(m); print("FALLA:", m)

SKUS = ("ZZNUEVO1", "ZZNUEVO2", "ZZVACIO", "ZZOK")

async def leer_falso(skus):
    d = {}
    for s in skus:
        if s == "ZZNUEVO1":
            d[s] = {"encontrado": True, "odoo_id": 1, "nombre": "Producto nuevo con datos", "peso_unit": 2.5, "lr_unit": 10, "an_unit": 5, "al_unit": 4,
                    "m3_unit": 0.0002, "cm_cant": 12, "cm_lr": 40, "cm_an": 30, "cm_al": 20}
        elif s == "ZZNUEVO2":
            d[s] = {"encontrado": True, "odoo_id": 2, "nombre": "Producto sin datos en Odoo", "peso_unit": 0, "lr_unit": 0, "an_unit": 0, "al_unit": 0, "m3_unit": 0, "cm_cant": 0}
        else:
            d[s] = {"encontrado": False}
    return d

async def limpiar():
    async with AsyncSessionLocal() as db:
        await db.execute(delete(CatalogoHistorial).where(CatalogoHistorial.sku.in_(SKUS)))
        await db.execute(delete(CatalogoOdoo).where(CatalogoOdoo.sku.in_(SKUS)))
        await db.execute(delete(CatalogoItem).where(CatalogoItem.sku.in_(SKUS)))
        await db.execute(delete(Producto).where(Producto.id_producto.like("ZZP%")))
        await db.execute(delete(Entrega).where(Entrega.id_entrega == "ZZ-ENT"))
        await db.execute(delete(UsuarioModulo).where(UsuarioModulo.usuario.in_(("t_gc", "t_op", "t_emb"))))
        await db.execute(delete(Usuario).where(Usuario.usuario.in_(("t_gc", "t_op", "t_emb"))))
        await db.commit()

async def run():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    await limpiar()
    odoo_srv.leer_catalogo_odoo = leer_falso
    import services.inv_odoo as io
    io.configurado = lambda: True
    async with AsyncSessionLocal() as db:
        for u in ("t_gc", "t_op", "t_emb"):
            db.add(Usuario(usuario=u, password_hash=hashear_password("Clave1234"), rol="operador", activo=True, nombre_display=u))
        db.add(UsuarioModulo(usuario="t_gc", modulo="catalogo", rol="gerente"))
        db.add(UsuarioModulo(usuario="t_op", modulo="catalogo", rol="operador"))
        db.add(UsuarioModulo(usuario="t_emb", modulo="embarques", rol="gerente"))      # sin modulo catalogo
        db.add(Entrega(id_entrega="ZZ-ENT", num_entrega="ZZ", sistema="TAR"))
        await db.flush()
        for i, s in enumerate(("ZZNUEVO1", "ZZNUEVO2", "ZZVACIO", "ZZOK")):
            db.add(Producto(id_producto=f"ZZP{i}", id_entrega="ZZ-ENT", clave=s, descripcion="d " + s, cantidad_total=1))
        db.add(CatalogoItem(sku="ZZVACIO", descripcion="Registrado sin datos", peso_unit=0, cm_cant=0))
        db.add(CatalogoItem(sku="ZZOK", descripcion="Completo", peso_unit=1.5, lr_unit=1, an_unit=1, al_unit=1, cm_cant=6))
        await db.commit()
    tr = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        async def H(u):
            r = await c.post("/api/auth/login", json={"usuario": u, "password": "Clave1234"}); return {"Authorization": "Bearer " + r.json()["token"]}
        Hg, Ho, He = await H("t_gc"), await H("t_op"), await H("t_emb")
        r = await c.get("/api/catalogo/pendientes", headers=Hg); j = r.json()
        sk = {x["sku"]: x for x in j["items"]}
        ok(r.status_code == 200, f"listar {r.text[:200]}")
        ok("ZZNUEVO1" in sk and sk["ZZNUEVO1"]["motivo"] == "nuevo", "nuevo detectado")
        ok("ZZVACIO" in sk and sk["ZZVACIO"]["motivo"] == "sin_datos", "registrado sin datos detectado")
        ok("ZZOK" not in sk, "completo no es pendiente")
        r = await c.get("/api/catalogo/pendientes/resumen", headers=Hg); n = r.json()["total"]; ok(n >= 2, f"resumen gerente {n}")
        r = await c.get("/api/catalogo/pendientes/resumen", headers=Ho); ok(r.json()["total"] == 0, "operador sin permiso de editar no recibe aviso")
        ok((await c.get("/api/catalogo/pendientes", headers=He)).status_code == 200, "usuario de Embarques consulta el catalogo")
        r = await c.post("/api/catalogo/pendientes/buscar", headers=Ho); ok(r.status_code == 403, "operador no busca")
        r = await c.post("/api/catalogo/pendientes/buscar", headers=He); ok(r.status_code == 403, "gerente de Embarques sin modulo Catalogo no edita")
        r = await c.post("/api/catalogo/pendientes/buscar", headers=Hg); ok(r.status_code == 200, f"buscar {r.text}")
        await asyncio.sleep(1.5)
        r = await c.get("/api/catalogo/pendientes", headers=Hg); j = r.json(); sk = {x["sku"]: x for x in j["items"]}
        ok(not j["buscando"] and not j["error"], f"termino {j['error']}")
        ok("ZZNUEVO1" not in sk, "alta automatica desde Odoo")
        ok("ZZNUEVO2" in sk and sk["ZZNUEVO2"]["odoo"] == "sin_datos" or "ZZNUEVO2" in sk, "sin datos en Odoo sigue pendiente")
        ok("ZZVACIO" in sk and sk["ZZVACIO"]["odoo"] == "sin_datos", "no encontrado en Odoo sigue pendiente")
        async with AsyncSessionLocal() as db:
            it = await db.get(CatalogoItem, "ZZNUEVO1")
            ok(it is not None and it.peso_unit == 2.5 and it.cm_cant == 12 and it.origen == "odoo", "item creado con peso y caja master de Odoo")
        # registrar propiedades a mano -> deja de ser pendiente
        r = await c.put("/api/catalogo/gestion/ZZVACIO", headers=Hg, json={"campos": {"peso_unit": 3, "lr_unit": 10, "an_unit": 10, "al_unit": 10}, "motivo": "alta"})
        ok(r.status_code == 200, f"editar {r.text[:200]}")
        r = await c.get("/api/catalogo/pendientes", headers=Hg); ok("ZZVACIO" not in {x["sku"] for x in r.json()["items"]}, "registrado a mano sale de la lista")
        r = await c.put("/api/catalogo/gestion/ZZOK", headers=He, json={"campos": {"peso_unit": 9}, "motivo": "x"}); ok(r.status_code == 403, "gerente de Embarques no edita sin modulo Catalogo")
    await limpiar()
    print("FALLAS:", fallas or "ninguna")

asyncio.run(run())
