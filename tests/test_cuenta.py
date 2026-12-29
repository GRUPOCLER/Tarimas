"""Mi cuenta: ver y cambiar datos propios y contrasena. DATABASE_URL="postgresql://postgres@127.0.0.1:5544/tar_t" python3 tests/test_cuenta.py"""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
import main
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario
from services.auth import hashear_password

fallas = []
def ok(c, m):
    if not c: fallas.append(m); print("FALLA:", m)

async def run():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as d:
        for u in ("t_cta", "t_vis"):
            x = (await d.execute(Usuario.__table__.select().where(Usuario.usuario == u))).first()
            if x: await d.execute(Usuario.__table__.delete().where(Usuario.usuario == u))
        d.add(Usuario(usuario="t_cta", password_hash=hashear_password("Clave1234"), rol="admin", activo=True, nombre_display="Cta"))
        await d.commit()
    tr = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        async def login(p):
            r = await c.post("/api/auth/login", json={"usuario": "t_cta", "password": p}); return r
        r = await login("Clave1234"); ok(r.status_code == 200, "login inicial"); H = {"Authorization": "Bearer " + r.json()["token"]}
        r = await c.get("/api/auth/cuenta", headers=H); ok(r.status_code == 200 and r.json()["usuario"] == "t_cta" and r.json()["nombre"] == "Cta", f"ver cuenta {r.text}")
        r = await c.put("/api/auth/cuenta", headers=H, json={"nombre": "Nuevo Nombre", "email": "A@B.com"}); ok(r.status_code == 200 and r.json()["email"] == "a@b.com", f"guardar {r.text}")
        r = await c.put("/api/auth/cuenta", headers=H, json={"nombre": "X", "email": "mal"}); ok(r.status_code == 422, "correo invalido")
        r = await c.put("/api/auth/cuenta", headers=H, json={"nombre": " ", "email": ""}); ok(r.status_code == 422, "nombre vacio")
        r = await c.post("/api/auth/cambiar-password", headers=H, json={"actual": "mal", "nueva": "Otra12345"}); ok(r.status_code == 403, "actual incorrecta")
        r = await c.post("/api/auth/cambiar-password", headers=H, json={"actual": "Clave1234", "nueva": "corta1"}); ok(r.status_code == 422, "muy corta")
        r = await c.post("/api/auth/cambiar-password", headers=H, json={"actual": "Clave1234", "nueva": "sololetrasss"}); ok(r.status_code == 422, "sin numero")
        r = await c.post("/api/auth/cambiar-password", headers=H, json={"actual": "Clave1234", "nueva": "Clave1234"}); ok(r.status_code == 422, "igual a la actual")
        r = await c.post("/api/auth/cambiar-password", headers=H, json={"actual": "Clave1234", "nueva": "Otra12345"}); ok(r.status_code == 200, f"cambio {r.text}")
        ok((await login("Clave1234")).status_code == 401, "la vieja ya no entra")
        ok((await login("Otra12345")).status_code == 200, "la nueva entra")
        r = await c.get("/api/auth/cuenta"); ok(r.status_code in (401, 403), "sin sesion no ve cuenta")
        # un usuario en solo lectura TAMBIEN puede cambiar su propia contrasena
        async with AsyncSessionLocal() as d:
            d.add(Usuario(usuario="t_vis", password_hash=hashear_password("Vista1234"), rol="operador", activo=True, nombre_display="Vis")); await d.commit()
            from models.models import UsuarioModulo
            await d.execute(UsuarioModulo.__table__.delete().where(UsuarioModulo.usuario == "t_vis"))
            d.add(UsuarioModulo(usuario="t_vis", modulo="embarques", rol="visualizador")); await d.commit()
        r = await c.post("/api/auth/login", json={"usuario": "t_vis", "password": "Vista1234"}); Hv = {"Authorization": "Bearer " + r.json()["token"]}
        r = await c.post("/api/auth/cambiar-password", headers=Hv, json={"actual": "Vista1234", "nueva": "Vista98765"}); ok(r.status_code == 200, f"solo lectura cambia su clave {r.text}")
    async with AsyncSessionLocal() as d:
        await d.execute(Usuario.__table__.delete().where(Usuario.usuario.in_(("t_cta", "t_vis"))))
        from models.models import UsuarioModulo
        await d.execute(UsuarioModulo.__table__.delete().where(UsuarioModulo.usuario == "t_vis")); await d.commit()
    print("FALLAS:", fallas or "ninguna")

asyncio.run(run())
