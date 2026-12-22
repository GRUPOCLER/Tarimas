"""Conteo ciclico aleatorio y conteo rapido de una ubicacion.
Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_conteo_ciclico.py"""
import os, sys, asyncio, datetime as dt
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t"); os.environ.pop("ODOO_URL", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_rec, inventario_fin, inventario_cic
from services.permisos import usuario_actual

app = FastAPI()
for r in (inventario.router, inventario_rec.router, inventario_fin.router, inventario_cic.router): app.include_router(r, prefix="/api/inventario")
ACTOR = {"sub": "admin", "mod": "admin"}
async def fake(): return {"sub": ACTOR["sub"], "rol": "usuario", "modulos": {"inventario": ACTOR["mod"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)

async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        for u, rol in (("admin", "admin"), ("lider@x.com", "operador"), ("aud@x.com", "operador")): s.add(M.Usuario(usuario=u, password_hash="x", rol=rol, activo=True))
        await s.flush()
        s.add(M.UsuarioModulo(usuario="lider@x.com", modulo="inventario", rol="auditor_lider")); s.add(M.UsuarioModulo(usuario="aud@x.com", modulo="inventario", rol="auditor"))
        for i in range(40):
            cod = f"ADIS1R{i // 10 + 1}AC{i % 10:02d}N01"
            s.add(M.InvUbicacion(codigo=cod, bodega="ADIS", rack=str(i // 10 + 1), zona="ORO", capacidad=2, tipo="rack"))
            if i < 30:
                for k in range(2): s.add(M.InvExistencia(codigo=cod, producto=f"SKU{i % 15}{k}", producto_desc="p", cantidad=10, reservado=0))
        for i in range(15):   # familias: SKU0x..SKU4x forestal/motosierras, SKU5x..SKU9x bombeo, SKU10x..14x sin clasificar
            for k in range(2):
                if i < 5: s.add(M.CatalogoRefacciones(codigo_norm=f"SKU{i}{k}", codigo=f"SKU{i}{k}", division="FORESTAL", grupo="MOTOSIERRAS"))
                elif i < 10: s.add(M.CatalogoRefacciones(codigo_norm=f"SKU{i}{k}", codigo=f"SKU{i}{k}", division="BOMBEO", grupo="MOTOBOMBAS"))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
        B = "/api/inventario"
        # permisos
        ACTOR.update(sub="aud@x.com", mod="auditor")
        chk((await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 3})).status_code == 403, "auditor comun pudo sortear")
        chk((await c.post(B + "/conteos/rapido", json={"codigo": "ADIS1R1AC00N01"})).status_code == 403, "auditor comun pudo hacer rapido")
        chk((await c.get(B + "/yo")).json()["ciclico"] is False, "yo.ciclico auditor")
        # aleatorio de ubicaciones, reproducible por semilla
        ACTOR.update(sub="admin", mod="admin")
        r = await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 5, "semilla": 7}); chk(r.status_code == 200, f"aleatorio ub {r.status_code} {r.text[:150]}"); j = r.json()
        chk(len(j["sorteo"]["ubicaciones"]) == 5 and j["progreso"]["ubicaciones"] == 5, "no armo 5 ubicaciones")
        chk(all((int(x[6]) - 1) * 10 + int(x[9:11]) < 30 for x in j["sorteo"]["ubicaciones"]), "sorteo ubicaciones vacias sin pedirlas")
        r2 = await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 5, "semilla": 7, "dias_excluir": 0}); chk(r2.json()["sorteo"]["ubicaciones"] == j["sorteo"]["ubicaciones"], "misma semilla, distinto sorteo")
        # lo contado reciente no se vuelve a sortear: se cuenta una ubicacion y se excluye
        cid = j["id"]; cod = j["sorteo"]["ubicaciones"][0]
        det = (await c.get(f"{B}/conteos/{cid}/ubicacion/{cod}")).json()
        r = await c.post(f"{B}/conteos/{cid}/capturar", json={"codigo": cod, "lineas": [{"producto": l["producto"], "contado": 10} for l in det["lineas"]], "confirmar": True}); chk(r.status_code == 200, f"capturar {r.status_code}")
        r = await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 30, "semilla": 1}); j3 = r.json()
        chk(r.status_code == 200 and cod not in j3["sorteo"]["ubicaciones"], "sorteo repitio una ubicacion contada hace poco")
        chk(bool(j3["avisos"]) and len(j3["sorteo"]["ubicaciones"]) == 29, f"aviso/recorte: {len(j3['sorteo']['ubicaciones'])} {j3['avisos']}")
        # productos al azar: cubre todas las ubicaciones de esos SKUs
        r = await c.post(B + "/conteos/aleatorio", json={"n_productos": 3, "semilla": 5, "dias_excluir": 0}); j4 = r.json(); chk(r.status_code == 200, f"aleatorio sku {r.status_code} {r.text[:150]}")
        chk(len(j4["sorteo"]["productos"]) == 3, "no sorteo 3 productos")
        # por division / grupo: solo sortea productos de esa familia, y ubicaciones que los tienen
        r = await c.get(B + "/familias"); chk(r.status_code == 200 and set(r.json()["divisiones"]) == {"FORESTAL", "BOMBEO"} and {g["grupo"] for g in r.json()["grupos"]} == {"MOTOSIERRAS", "MOTOBOMBAS"}, f"familias {r.text[:150]}")
        r = await c.post(B + "/conteos/aleatorio", json={"n_productos": 4, "division": "forestal", "semilla": 3, "dias_excluir": 0}); jf = r.json(); chk(r.status_code == 200, f"aleatorio division {r.status_code} {r.text[:150]}")
        chk(jf["sorteo"]["productos"] and all(int(x[3:-1]) < 5 for x in jf["sorteo"]["productos"]), f"sorteo fuera de la division: {jf['sorteo']['productos']}")
        chk("division" in jf.get("alcance", "") or "division" in str(jf), "el alcance no dice la division")
        r = await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 5, "grupo": ["MOTOBOMBAS"], "semilla": 3, "dias_excluir": 0}); jg = r.json(); chk(r.status_code == 200, f"aleatorio grupo {r.status_code} {r.text[:150]}")
        ex_ = {}
        async with AsyncSessionLocal() as s_:
            for e in (await s_.execute(select(M.InvExistencia))).scalars(): ex_.setdefault(e.codigo, []).append(e.producto)
        chk(jg["sorteo"]["ubicaciones"] and all(any(5 <= int(p[3:-1]) < 10 for p in ex_.get(c_, [])) for c_ in jg["sorteo"]["ubicaciones"]), "ubicaciones sin producto del grupo")
        r = await c.post(B + "/conteos/aleatorio", json={"n_productos": 2, "division": "NOEXISTE", "dias_excluir": 0}); chk(r.status_code == 422, f"division inexistente deberia ser 422: {r.status_code}")
        # mixto
        r = await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 2, "n_productos": 2, "semilla": 9, "dias_excluir": 0}); j5 = r.json(); chk(r.status_code == 200, f"mixto {r.status_code} {r.text[:150]}")
        chk(j5["progreso"]["ubicaciones"] >= 2, "mixto sin ubicaciones")
        async with AsyncSessionLocal() as s:
            lg = [x.detalle for x in (await s.execute(select(M.InvLog).where(M.InvLog.accion == "CONTEO_CREADO"))).scalars()]
            chk(any("semilla=7" in x for x in lg), "la semilla no quedo en el registro")
            cn = await s.get(M.InvConteo, j5["id"]); chk(cn.tipo == "ubicacion", "mixto debe ser conteo por ubicacion")
        # todo contado reciente -> 422 claro
        r = await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 3, "bodega": "NOEXISTE"}); chk(r.status_code == 422, f"sin candidatas {r.status_code}")
        # rapido
        r = await c.post(B + "/conteos/rapido", json={"codigo": "ADIS1R4AC09N01"}); chk(r.status_code == 200 and r.json()["progreso"]["ubicaciones"] == 1, f"rapido (vacia) {r.status_code} {r.text[:120]}")
        chk((await c.post(B + "/conteos/rapido", json={"codigo": "NOEXISTE"})).status_code == 404, "rapido ubicacion inexistente")
        chk(len((await c.get(B + "/ubicaciones/buscar?q=r2ac0")).json()) > 0, "autocompletar vacio")
        # auditor lider: crea y queda asignado
        ACTOR.update(sub="lider@x.com", mod="auditor_lider")
        chk((await c.get(B + "/yo")).json()["ciclico"] is True, "yo.ciclico lider")
        r = await c.post(B + "/conteos/aleatorio", json={"n_ubicaciones": 3, "dias_excluir": 0}); chk(r.status_code == 200, f"lider sortea {r.status_code} {r.text[:150]}")
        lid = r.json()["id"]
        async with AsyncSessionLocal() as s:
            asg = {x.asignado_a for x in (await s.execute(select(M.InvConteoUbic).where(M.InvConteoUbic.id_conteo == lid))).scalars()}
            chk(asg == {"lider@x.com"}, f"asignacion al lider: {asg}")
        chk((await c.post(B + "/conteos", json={"nombre": "no debe"})).status_code == 403, "lider pudo crear conteo normal")
        chk((await c.post(f"{B}/conteos/{lid}/cerrar")).status_code == 403, "lider pudo cerrar")
    print("FALLAS:", "; ".join(FALLAS) if FALLAS else "ninguna")
asyncio.run(main())
