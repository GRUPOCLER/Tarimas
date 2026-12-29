"""Correo de avisos: solo admin, la clave se guarda cifrada y no se devuelve, validaciones, prueba de envio y bitacora. DATABASE_URL=... python3 tests/test_correo.py"""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
import main
from sqlalchemy import text
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario
from services.auth import hashear_password
from services import correo as svc

fallas = []
def ok(c, m):
    if not c: fallas.append(m); print("FALLA:", m)

async def run():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        await c.execute(text("DELETE FROM correo_config")); await c.execute(text("DELETE FROM correo_envios"))
        await c.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_cor%'"))
    async with AsyncSessionLocal() as d:
        d.add(Usuario(usuario="t_cor_adm", password_hash=hashear_password("Clave1234"), rol="admin", activo=True, nombre_display="Adm"))
        d.add(Usuario(usuario="t_cor_u", password_hash=hashear_password("Clave1234"), rol="usuario", activo=True, nombre_display="U"))
        await d.commit()
    enviados = []
    def falso(c, para, asunto, texto, html):
        enviados.append((c, para, asunto))
        if c["servidor"] == "falla.test":
            raise RuntimeError("login rechazado con " + c["clave"])
    svc._enviar_sync = falso
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
        async def H(u):
            r = await c.post("/api/auth/login", json={"usuario": u, "password": "Clave1234"}); return {"Authorization": "Bearer " + r.json()["token"]}
        adm, u = await H("t_cor_adm"), await H("t_cor_u")
        ok((await c.get("/api/correo/config")).status_code in (401, 403), "sin sesion no entra")
        ok((await c.get("/api/correo/config", headers=u)).status_code == 403, "usuario normal no ve la configuracion")
        ok((await c.put("/api/correo/config", headers=u, json={})).status_code == 403, "usuario normal no la cambia")
        r = await c.get("/api/correo/config", headers=adm); ok(r.status_code == 200 and r.json()["activo"] is False and r.json()["tiene_clave"] is False, "inicia vacia")
        base = {"activo": True, "servidor": "smtp.office365.com", "puerto": 587, "seguridad": "starttls", "usuario": "avisos@grupocler.com.mx", "clave": "S3cr3to!", "remitente_correo": "avisos@grupocler.com.mx"}
        ok((await c.put("/api/correo/config", headers=adm, json={**base, "servidor": "https://smtp.x.com/"})).status_code == 400, "servidor con http:// se rechaza")
        ok((await c.put("/api/correo/config", headers=adm, json={**base, "remitente_correo": "no-es-correo"})).status_code == 400, "remitente invalido")
        ok((await c.put("/api/correo/config", headers=adm, json={**base, "seguridad": "ninguna"})).status_code == 400, "sin cifrado no se manda usuario y clave")
        ok((await c.put("/api/correo/config", headers=adm, json={**base, "puerto": 0})).status_code == 400, "puerto invalido")
        r = await c.put("/api/correo/config", headers=adm, json=base)
        ok(r.status_code == 200 and r.json()["tiene_clave"] is True and "S3cr3to" not in r.text, f"guarda y no devuelve la clave {r.text}")
        ok("S3cr3to" not in (await c.get("/api/correo/config", headers=adm)).text, "la clave no sale en GET")
        async with AsyncSessionLocal() as d:
            cif = (await d.execute(text("SELECT clave_cifrada FROM correo_config WHERE id=1"))).scalar()
        ok(cif and "S3cr3to" not in cif and svc.descifrar(cif) == "S3cr3to!", "en la base queda cifrada")
        r = await c.put("/api/correo/config", headers=adm, json={**base, "clave": "", "remitente_nombre": "Avisos"})
        ok(r.status_code == 200 and svc.descifrar((await svc.leer()).clave_cifrada) == "S3cr3to!", "clave vacia conserva la anterior")
        ok((await c.post("/api/correo/prueba", headers=u, json={"destino": "a@b.com"})).status_code == 403, "prueba solo admin")
        ok((await c.post("/api/correo/prueba", headers=adm, json={"destino": "x"})).status_code == 400, "destino invalido")
        r = await c.post("/api/correo/prueba", headers=adm, json={"destino": "yo@grupocler.com.mx"})
        ok(r.json().get("ok") is True and enviados and enviados[-1][1] == ["yo@grupocler.com.mx"] and enviados[-1][0]["clave"] == "S3cr3to!", f"prueba envia {r.text}")
        await c.put("/api/correo/config", headers=adm, json={**base, "servidor": "falla.test"})
        r = await c.post("/api/correo/prueba", headers=adm, json={"destino": "yo@grupocler.com.mx"})
        ok(r.json()["ok"] is False and "S3cr3to" not in r.text and "***" in r.json()["error"], f"el error no filtra la clave {r.text}")
        e = (await c.get("/api/correo/envios", headers=adm)).json()
        ok(len(e) == 2 and e[0]["ok"] is False and e[1]["ok"] is True, "bitacora de envios")
        await c.put("/api/correo/config", headers=adm, json={**base, "activo": False})
        r = await svc.enviar("a@b.com", "x", "y")
        ok(r["ok"] is False and "apagado" in r["error"], "apagado no envia")
        ok((await svc.enviar("malo", "x", "y"))["ok"] is False, "sin destinatario valido")
    async with engine.begin() as c:
        await c.execute(text("DELETE FROM correo_config")); await c.execute(text("DELETE FROM correo_envios")); await c.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_cor%'"))
    print("FALLAS:", "; ".join(fallas) if fallas else "ninguna")
asyncio.run(run())
