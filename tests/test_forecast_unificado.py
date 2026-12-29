"""Sesion unica: Forecast acepta el token de Tarimas y toma el rol del modulo 'forecast'; canales por usuario; solo lectura; separacion de claves.
Correr: python tests/test_forecast_unificado.py"""
import os, sys, asyncio
BD = "/tmp/unificado_prueba.db"
if os.path.exists(BD):
    os.remove(BD)
os.environ.update(ACTUALIZACION_AUTOMATICA="0", DATABASE_URL=f"sqlite+aiosqlite:///{BD}", JWT_SECRET="u" * 32)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from forecast.db import engine, AsyncSessionLocal
from forecast.models import Usuario as FUsuario
from models.models import Usuario as TUsuario, UsuarioModulo
from services.auth import crear_token as token_tarimas, hashear_password, huella_password
H0 = hashear_password("x")
from forecast.auth import crear_token as token_propio
from services import solo_lectura

fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c:
        fallas.append(m)

from tests.fc_harness import app


async def main():
    async with app.router.lifespan_context(app):
        async with engine.begin() as cx:
            await cx.run_sync(lambda s: TUsuario.__table__.create(s, checkfirst=True))
            await cx.run_sync(lambda s: UsuarioModulo.__table__.create(s, checkfirst=True))
        async with AsyncSessionLocal() as db:
            for u, rol, mod in (("root", "admin", None), ("plan", "operador", "planeacion"), ("ger", "operador", "gerente"), ("lector", "operador", "visualizador"),
                                ("sinmod", "operador", None), ("capt", "operador", "captura"), ("baja", "operador", "planeacion")):
                db.add(TUsuario(usuario=u, password_hash=H0, rol=rol, activo=(u != "baja"), nombre_display=u.upper()))
                if mod:
                    db.add(UsuarioModulo(usuario=u, modulo="forecast", rol=mod))
            await db.commit()
        H = lambda u: {"Authorization": "Bearer " + token_tarimas({"sub": u, "pv": huella_password(H0)})}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/api/fc/auth/yo", headers=H("root")); ok(r.status_code == 200 and r.json()["rol"] == "admin", "admin de Tarimas entra a Forecast como admin")
            r = await c.get("/api/fc/auth/yo", headers=H("plan")); ok(r.status_code == 200 and r.json()["rol"] == "planeacion" and r.json()["nombre"] == "PLAN", "rol de Planeacion viene del modulo forecast")
            r = await c.get("/api/fc/auth/yo", headers=H("lector")); ok(r.json()["rol"] == "consulta", "visualizador entra como consulta")
            r = await c.get("/api/fc/auth/yo", headers=H("sinmod")); ok(r.status_code == 403, "usuario sin el modulo: 403")
            r = await c.get("/api/fc/auth/yo", headers=H("baja")); ok(r.status_code == 401, "usuario inactivo: 401")
            r = await c.get("/api/fc/auth/yo", headers=H("nadie")); ok(r.status_code == 401, "usuario que no existe: 401")
            r = await c.get("/api/fc/auth/yo"); ok(r.status_code == 401, "sin token: 401")
            # claves separadas: el token propio de Forecast no sirve en Tarimas ni al reves lo suplanta
            from services.auth import verificar_token
            ok(verificar_token(token_propio("root")) is None, "Tarimas rechaza un token propio de Forecast")
            # permisos por rol
            r = await c.get("/api/fc/forecast/corridas", headers=H("plan")); ok(r.status_code == 200, "planeacion lee")
            r = await c.post("/api/fc/forecast/correr", headers=H("ger")); ok(r.status_code == 403, "gerente no corre el forecast")
            r = await c.post("/api/fc/forecast/correr", headers=H("capt")); ok(r.status_code == 403, "captura no corre el forecast")
            r = await c.get("/api/fc/auth/usuarios", headers=H("plan")); ok(r.status_code == 403, "solo admin ve usuarios")
            # usuarios: vienen de Tarimas
            r = await c.get("/api/fc/auth/usuarios", headers=H("root")); us = {x["usuario"]: x for x in r.json()["usuarios"]}
            ok({"root", "plan", "ger", "lector", "capt", "baja"} <= set(us) and "sinmod" not in us, "lista = admins y usuarios con el modulo")
            ok(us["lector"]["rol"] == "consulta" and us["root"]["rol"] == "admin", "roles mostrados")
            # canales
            r = await c.post("/api/fc/auth/usuarios", headers=H("root"), json={"usuario": "ger", "canales": []}); ok(r.status_code == 400, "gerente sin canales rechazado")
            r = await c.post("/api/fc/auth/usuarios", headers=H("root"), json={"usuario": "ger", "canales": ["E-commerce"]}); ok(r.status_code == 200, "canal asignado")
            r = await c.get("/api/fc/auth/yo", headers=H("ger")); ok(r.json()["canales"] == ["E-commerce"], "el gerente ve sus canales")
            r = await c.post("/api/fc/auth/usuarios", headers=H("root"), json={"usuario": "sinmod", "canales": ["A"]}); ok(r.status_code == 400, "no se asignan canales a quien no tiene el modulo")
            r = await c.post("/api/fc/auth/usuarios", headers=H("root"), json={"usuario": "fantasma", "canales": ["A"]}); ok(r.status_code == 404, "usuario inexistente en Tarimas")
            r = await c.post("/api/fc/auth/clave", headers=H("plan"), json={"actual": "x", "nueva": "12345678"}); ok(r.status_code == 400, "la clave se cambia en Tarimas")
            # el login propio ya no entra con fichas de canales (clave inutilizable)
            r = await c.post("/api/fc/auth/login", json={"usuario": "ger", "password": "!"}); ok(r.status_code == 401, "ficha de canales no sirve para entrar con clave")
        # solo lectura (middleware de Tarimas)
        ok(solo_lectura.bloquea("POST", "/api/fc/forecast/correr", {"forecast": "visualizador"}), "visualizador: el middleware bloquea escribir en /api/fc")
        ok(not solo_lectura.bloquea("POST", "/api/fc/forecast/correr", {"forecast": "planeacion"}), "planeacion: no se bloquea")
        ok(solo_lectura.modulos_de_ruta("/api/fc/ajustes") == ["forecast"], "/api/fc pertenece al modulo forecast")
    print("\nFALLAS:", "ninguna" if not fallas else fallas)

asyncio.run(main())
