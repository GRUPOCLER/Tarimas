"""Seguridad: bcrypt con cambio desde el hash antiguo, bloqueo por intentos, cierre de sesiones al cambiar la clave, segundo factor (TOTP), cabeceras, tope de subida, docs apagadas."""
import asyncio, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
import main
from sqlalchemy import text, select
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario
from services.auth import hashear_password, sha256, verificar_password, es_hash_antiguo
from services import mfa as M

fallas = []
def ok(c, m):
    if not c: fallas.append(m); print("FALLA:", m)

async def run():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        await c.execute(text("DELETE FROM usuario_mfa WHERE usuario LIKE 't_seg%'")); await c.execute(text("DELETE FROM log_accesos WHERE usuario LIKE 't_seg%'"))
        await c.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_seg%'"))
    async with AsyncSessionLocal() as d:
        d.add(Usuario(usuario="t_seg_adm", password_hash=hashear_password("Clave1234"), rol="admin", activo=True, nombre_display="Adm"))
        d.add(Usuario(usuario="t_seg_viejo", password_hash=sha256("Clave1234"), rol="usuario", activo=True, nombre_display="Viejo"))
        d.add(Usuario(usuario="t_seg_a", password_hash=hashear_password("Clave1234"), rol="usuario", activo=True, nombre_display="A"))
        d.add(Usuario(usuario="t_seg_b", password_hash=hashear_password("Clave1234"), rol="usuario", activo=True, nombre_display="B"))
        d.add(Usuario(usuario="t_seg_c", password_hash=hashear_password("Clave1234"), rol="usuario", activo=True, nombre_display="C"))
        await d.commit()
    h = hashear_password("x" * 200)
    ok(h.startswith("$2") and verificar_password("x" * 200, h) and not verificar_password("x" * 199, h), "bcrypt, sin recorte a 72 bytes")
    ok(es_hash_antiguo(sha256("a")) and verificar_password("a", sha256("a")) and not verificar_password("b", sha256("a")), "hash antiguo se sigue aceptando")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as c:
        L = lambda u, p="Clave1234": c.post("/api/auth/login", json={"usuario": u, "password": p})
        # --- hash antiguo se cambia a bcrypt al entrar
        r = await L("t_seg_viejo"); ok(r.status_code == 200 and "token" in r.json(), "entra con hash antiguo")
        async with AsyncSessionLocal() as d:
            nuevo = (await d.execute(select(Usuario.password_hash).where(Usuario.usuario == "t_seg_viejo"))).scalar()
        ok(nuevo.startswith("$2") and len(nuevo) <= 64, f"queda en bcrypt y cabe en la columna ({len(nuevo)})")
        # --- bloqueo
        for i in range(5):
            r = await L("t_seg_a", "mala" + str(i)); ok(r.status_code == 401, f"intento {i} fallido = 401")
        r = await L("t_seg_a"); ok(r.status_code == 429, f"con 5 fallas queda bloqueada aun con la clave buena ({r.status_code})")
        r = await L("t_seg_b"); ok(r.status_code == 200, "otra cuenta no se afecta")
        r = await L("fantasma", "x"); ok(r.status_code == 401 and r.json()["detail"] == (await L("t_seg_b", "mala")).json()["detail"], "mismo mensaje exista o no el usuario")
        # --- sesiones se cierran al cambiar la clave
        tok = (await L("t_seg_c")).json()["token"]; H = {"Authorization": "Bearer " + tok}
        ok((await c.get("/api/auth/yo", headers=H)).status_code == 200, "sesion vale")
        adm = {"Authorization": "Bearer " + (await L("t_seg_adm")).json()["token"]}
        r = await c.patch("/api/admin/usuarios/t_seg_c", headers=adm, json={"password": "corta"}); ok(r.status_code == 422, "admin no puede poner clave debil")
        r = await c.patch("/api/admin/usuarios/t_seg_c", headers=adm, json={"password": "Nueva12345"}); ok(r.status_code == 200, f"admin cambia clave {r.text}")
        ok((await c.get("/api/auth/yo", headers=H)).status_code == 401, "la sesion anterior se cierra al cambiar la clave")
        r = await c.post("/api/admin/usuarios", headers=adm, json={"usuario": "t_seg_n", "password": "abc", "es_admin": False, "modulos": {}}); ok(r.status_code == 422, "alta con clave debil se rechaza")
        # --- retos no son sesion
        from services.auth import crear_reto
        ok((await c.get("/api/auth/yo", headers={"Authorization": "Bearer " + crear_reto("t_seg_adm", "mfa")})).status_code == 401, "un reto no sirve como sesion")
        # --- segundo factor
        tb = (await L("t_seg_b")).json()["token"]; HB = {"Authorization": "Bearer " + tb}
        ok((await c.get("/api/auth/mfa", headers=HB)).json()["activo"] is False, "inicia sin segundo factor")
        ini = (await c.post("/api/auth/mfa/iniciar", headers=HB, json={})).json(); ok(ini["uri"].startswith("otpauth://totp/") and ini["secreto"], "genera semilla y enlace QR")
        sec = ini["secreto"]
        ok((await c.post("/api/auth/mfa/activar", headers=HB, json={"codigo": "000000"})).status_code == 422, "codigo malo no activa")
        paso = int(time.time() // 30); cod = M._codigo(sec, paso)
        r = await c.post("/api/auth/mfa/activar", headers=HB, json={"codigo": cod}); ok(r.status_code == 200 and len(r.json()["codigos_recuperacion"]) == 8, f"activa y da 8 codigos {r.text}")
        rec = r.json()["codigos_recuperacion"]
        async with AsyncSessionLocal() as d:
            sc = (await d.execute(text("SELECT secreto_cifrado, recuperacion FROM usuario_mfa WHERE usuario='t_seg_b'"))).first()
        ok(sec not in sc[0] and rec[0] not in sc[1], "semilla cifrada y codigos de recuperacion solo como huella")
        r = await L("t_seg_b"); ok(r.status_code == 200 and r.json().get("mfa_requerido") and "token" not in r.json(), "ahora el login pide el segundo factor y no da sesion")
        reto = r.json()["reto"]
        r = await c.post("/api/auth/login-mfa", json={"reto": reto, "codigo": cod}); ok(r.status_code == 401, "el mismo codigo no se puede usar dos veces")
        cod2 = M._codigo(sec, paso + 1)
        r = await c.post("/api/auth/login-mfa", json={"reto": reto, "codigo": cod2}); ok(r.status_code == 200 and "token" in r.json(), f"codigo nuevo entra {r.text}")
        r = await L("t_seg_b"); reto = r.json()["reto"]
        r = await c.post("/api/auth/login-mfa", json={"reto": reto, "codigo": rec[0]}); ok(r.status_code == 200, "codigo de recuperacion entra")
        r = await L("t_seg_b"); reto = r.json()["reto"]
        r = await c.post("/api/auth/login-mfa", json={"reto": reto, "codigo": rec[0]}); ok(r.status_code == 401, "codigo de recuperacion es de un solo uso")
        ok((await c.post("/api/auth/login-mfa", json={"reto": "basura", "codigo": "123456"})).status_code == 401, "reto falso")
        ok((await c.post("/api/auth/login-mfa", json={"reto": tb, "codigo": "123456"})).status_code == 401, "una sesion no sirve como reto")
        for i in range(5): await c.post("/api/auth/login-mfa", json={"reto": reto, "codigo": "11111" + str(i)})
        r = await c.post("/api/auth/login-mfa", json={"reto": reto, "codigo": M._codigo(sec, paso + 2)}); ok(r.status_code == 429, "adivinar codigos se bloquea")
        r = await c.delete("/api/auth/mfa/t_seg_b", headers=HB); ok(r.status_code == 403, "una persona normal no reinicia el factor de otra")
        r = await c.delete("/api/auth/mfa/t_seg_b", headers=adm); ok(r.status_code == 200, "el admin quita el factor de quien perdio el telefono")
        async with engine.begin() as cn:
            await cn.execute(text("DELETE FROM log_accesos WHERE usuario='t_seg_b'"))
        ok((await L("t_seg_b")).json().get("token"), "sin factor vuelve a entrar normal")
        # --- obligatorio para admin
        os.environ["MFA_OBLIGATORIO"] = "admin"
        r = await L("t_seg_adm"); j = r.json(); ok(j.get("mfa_enrolar") and "token" not in j, "admin sin factor: debe enrolarse antes de entrar")
        ini = (await c.post("/api/auth/mfa/iniciar", json={"reto": j["reto"]})).json()
        r = await c.post("/api/auth/mfa/activar", json={"reto": j["reto"], "codigo": M._codigo(ini["secreto"], int(time.time() // 30))})
        ok(r.status_code == 200 and r.json()["sesion"]["token"], f"enrola con el pase y entra {r.text}")
        ok((await L("t_seg_a2" if False else "t_seg_b")).json().get("token"), "usuario normal no se ve obligado")
        os.environ.pop("MFA_OBLIGATORIO")
        # --- cabeceras, docs, tope de subida, estado de Odoo
        r = await c.get("/")
        ok(r.headers.get("x-content-type-options") == "nosniff" and r.headers.get("x-frame-options") == "DENY" and "strict-transport-security" in r.headers, "cabeceras de seguridad")
        ok((await c.get("/docs")).status_code == 404 and (await c.get("/openapi.json")).status_code == 404, "docs y openapi apagadas")
        ok((await c.get("/api/auth/yo", headers=HB)).headers.get("cache-control") == "no-store", "la API no se guarda en cache")
        r = await c.post("/api/catalogo/cargar", headers={**HB, "content-length": str(90 * 1024 * 1024)}, content=b"x"); ok(r.status_code == 413, f"subida enorme = 413 ({r.status_code})")
        ok((await c.get("/api/vt/odoo/estado")).status_code in (401, 403), "estado de Odoo de Ventas ya no es publico")
    async with engine.begin() as cn:
        await cn.execute(text("DELETE FROM usuario_mfa WHERE usuario LIKE 't_seg%'")); await cn.execute(text("DELETE FROM log_accesos WHERE usuario LIKE 't_seg%'")); await cn.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_seg%'"))
    print("FALLAS:", "; ".join(fallas) if fallas else "ninguna")
asyncio.run(run())
