"""Visita guiada: registro por persona, versiones, reinicio sin borrar evidencia, solo admin ve el registro. DATABASE_URL="postgresql://postgres@127.0.0.1:5544/tar_t" python3 tests/test_induccion.py"""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
import main
from sqlalchemy import select, text
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario, UsuarioModulo
from models.induccion import InduccionReg
from services.auth import hashear_password

fallas = []
def ok(c, m):
    if not c: fallas.append(m); print("FALLA:", m)

async def run():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        await c.execute(text("DELETE FROM induccion_registros WHERE usuario LIKE 't_ind%'"))
        await c.execute(text("DELETE FROM usuario_modulos WHERE usuario LIKE 't_ind%'"))
        await c.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_ind%'"))
    async with AsyncSessionLocal() as d:
        d.add(Usuario(usuario="t_ind_adm", password_hash=hashear_password("Clave1234"), rol="admin", activo=True, nombre_display="Adm"))
        d.add(Usuario(usuario="t_ind_a", password_hash=hashear_password("Clave1234"), rol="usuario", activo=True, nombre_display="A"))
        d.add(Usuario(usuario="t_ind_vis", password_hash=hashear_password("Clave1234"), rol="usuario", activo=True, nombre_display="Vis"))
        d.add(Usuario(usuario="t_ind_baja", password_hash=hashear_password("Clave1234"), rol="usuario", activo=False, nombre_display="Baja"))
        await d.commit()
        d.add(UsuarioModulo(usuario="t_ind_vis", modulo="embarques", rol="visualizador")); await d.commit()
    tr = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        async def H(u):
            r = await c.post("/api/auth/login", json={"usuario": u, "password": "Clave1234"}); return {"Authorization": "Bearer " + r.json()["token"]}
        adm, a, vis = await H("t_ind_adm"), await H("t_ind_a"), await H("t_ind_vis")
        r = await c.get("/api/induccion/mia"); ok(r.status_code in (401, 403), "sin sesion no entra")
        r = await c.get("/api/induccion/mia", headers=a); ok(r.status_code == 200 and r.json() == {"version_general": 0, "modulos": {}}, f"inicia en cero {r.text}")
        r = await c.post("/api/induccion/marcar", headers=a, json={"tipo": "general", "version": 1}); ok(r.status_code == 200, f"marcar general {r.text}")
        r = await c.post("/api/induccion/marcar", headers=a, json={"tipo": "modulo", "version": 1, "modulo": "embarques"}); ok(r.status_code == 200, "marcar modulo")
        r = await c.post("/api/induccion/marcar", headers=a, json={"tipo": "modulo", "version": 1}); ok(r.status_code == 400, "modulo sin nombre")
        r = await c.post("/api/induccion/marcar", headers=a, json={"tipo": "otro", "version": 1}); ok(r.status_code == 400, "tipo invalido")
        r = await c.post("/api/induccion/marcar", headers=a, json={"tipo": "general", "version": 0}); ok(r.status_code == 400, "version invalida")
        r = await c.post("/api/induccion/marcar", headers=a, json={"tipo": "general", "version": 2, "resultado": "omitida"}); ok(r.status_code == 200, "novedad omitida")
        r = await c.get("/api/induccion/mia", headers=a); j = r.json(); ok(j["version_general"] == 2 and j["modulos"] == {"embarques": 1}, f"estado {j}")
        r = await c.post("/api/induccion/marcar", headers=vis, json={"tipo": "general", "version": 1}); ok(r.status_code == 200, f"el visualizador tambien registra su visita {r.text}")
        r = await c.get("/api/induccion/registro?vigente=3", headers=a); ok(r.status_code == 403, "no admin no ve el registro")
        r = await c.get("/api/induccion/registro?vigente=3", headers=adm); j = r.json()
        fila = {x["usuario"]: x for x in j["personas"]}
        ok(r.status_code == 200 and "t_ind_baja" not in fila, "el registro solo lista personas activas")
        ok(fila["t_ind_a"]["version_vista"] == 2 and fila["t_ind_a"]["pendiente"] and fila["t_ind_a"]["modulos_vistos"] == 1 and fila["t_ind_a"]["resultado"] == "omitida", f"fila a {fila['t_ind_a']}")
        ok(fila["t_ind_adm"]["version_vista"] == 0 and fila["t_ind_adm"]["pendiente"], "admin sin visita aparece pendiente")
        r = await c.get("/api/induccion/registro?vigente=2", headers=adm); ok(not {x["usuario"]: x for x in r.json()["personas"]}["t_ind_a"]["pendiente"], "al dia con la version vigente")
        r = await c.delete("/api/induccion/t_ind_a", headers=a); ok(r.status_code == 403, "no admin no reinicia")
        r = await c.delete("/api/induccion/t_ind_a", headers=adm); ok(r.status_code == 200 and r.json()["anulados"] == 3, f"reinicio {r.text}")
        r = await c.get("/api/induccion/mia", headers=a); ok(r.json() == {"version_general": 0, "modulos": {}}, "tras reiniciar vuelve a ver la visita")
        async with AsyncSessionLocal() as d:
            n = (await d.execute(select(InduccionReg).where(InduccionReg.usuario == "t_ind_a"))).scalars().all()
            ok(len(n) == 3 and all(x.anulado for x in n), "la evidencia se conserva (anulada, no borrada)")
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM induccion_registros WHERE usuario LIKE 't_ind%'"))
        await c.execute(text("DELETE FROM usuario_modulos WHERE usuario LIKE 't_ind%'"))
        await c.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_ind%'"))
asyncio.run(run())
print("FALLAS:", ", ".join(fallas) if fallas else "ninguna")
