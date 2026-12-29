"""Rol visualizador: lee todo el modulo y no puede escribir. Uso: python3 tests/test_solo_lectura.py (necesita DATABASE_URL de pruebas)."""
import os, sys, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from services.solo_lectura import bloquea
from services.permisos import MODULOS, guardar_modulos
from services.auth import crear_token, hashear_password, huella_password
H0 = hashear_password("x")
from database import engine, Base, AsyncSessionLocal
from models.models import Usuario, UsuarioModulo
from sqlalchemy import delete

fallas = []
def ok(c, m):
    print(("OK    " if c else "FALLA ") + m)
    if not c: fallas.append(m)

# --- regla pura ---
V = {"embarques": "visualizador", "comercial": "visualizador"}
ok(bloquea("POST", "/api/entregas/", V) and bloquea("DELETE", "/api/entregas/1", V) and bloquea("PUT", "/api/comercial/precios", V), "visualizador no escribe en sus modulos")
ok(not bloquea("GET", "/api/entregas", V), "visualizador lee")
ok(not bloquea("POST", "/api/calculadora/calcular", {"calculadora": "visualizador"}) and not bloquea("POST", "/api/guias/ingesta", V), "POST que solo calculan o traen token siguen permitidos")
ok(bloquea("POST", "/api/odoo/algo", V), "ruta sin modulo: se bloquea si todos sus roles son de solo lectura")
M = {"embarques": "visualizador", "inventario": "operador"}
ok(bloquea("POST", "/api/entregas", M) and not bloquea("POST", "/api/inventario/conteos", M), "mixto: solo se bloquea el modulo en solo lectura")
ok(not bloquea("POST", "/api/entregas", {}), "sin roles no aplica (lo resuelven las rutas)")
ok(all("visualizador" in m["roles"] for m in MODULOS.values()), "todos los modulos admiten visualizador")

# --- integracion con el servidor completo ---
async def main():
    os.environ.setdefault("MEDIR", "0")
    import main as app_mod
    app = app_mod.app
    async with engine.begin() as c: await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        await db.execute(delete(UsuarioModulo).where(UsuarioModulo.usuario.in_(["t_vis", "t_op"])))
        await db.execute(delete(Usuario).where(Usuario.usuario.in_(["t_vis", "t_op"])))
        for n in ("t_vis", "t_op"):
            db.add(Usuario(usuario=n, password_hash=H0, rol="operador", activo=True, nombre_display=n))
        await db.flush()
        await guardar_modulos(db, "t_vis", {"embarques": "visualizador", "comercial": "visualizador", "calculadora": "visualizador"})
        await guardar_modulos(db, "t_op", {"embarques": "operador"})
        await db.commit()
    H = lambda u: {"Authorization": "Bearer " + crear_token({"sub": u, "nombre": u, "pv": huella_password(H0)})}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/auth/yo", headers=H("t_vis")); j = r.json()
        ok(r.status_code == 200 and sorted(j["solo_lectura"]) == ["calculadora", "comercial", "embarques"] and j["modulos"]["embarques"] == "admin", "/yo informa solo_lectura y le da lectura completa")
        r = await c.get("/api/entregas/", headers=H("t_vis")); ok(r.status_code == 200, f"visualizador lee entregas ({r.status_code})")
        r = await c.get("/api/comercial/ofertas", headers=H("t_vis")); ok(r.status_code == 200, f"visualizador lee ofertas ({r.status_code})")
        for m, p in (("POST", "/api/entregas/nueva"), ("DELETE", "/api/entregas/x"), ("PUT", "/api/comercial/config"), ("POST", "/api/comercial/venta"), ("POST", "/api/calculadora/unidades"), ("POST", "/api/catalogo/lo-que-sea")):
            r = await c.request(m, p, headers=H("t_vis"), json={})
            ok(r.status_code == 403 and "solo lectura" in r.text, f"visualizador no puede {m} {p} ({r.status_code})")
        r = await c.post("/api/calculadora/calcular", headers=H("t_vis"), json={"lineas": [{"codigo": "X", "cantidad": 1}]}); ok(r.status_code == 200, f"calcular sigue permitido ({r.status_code})")
        r = await c.post("/api/entregas/nueva", headers=H("t_op"), json={}); ok(r.status_code != 403 or "solo lectura" not in r.text, f"un operador no se ve afectado ({r.status_code})")
        r = await c.get("/api/admin/usuarios", headers=H("t_vis")); ok(r.status_code in (401, 403), "visualizador no administra usuarios")
    async with AsyncSessionLocal() as db:
        await db.execute(delete(UsuarioModulo).where(UsuarioModulo.usuario.in_(["t_vis", "t_op"])))
        await db.execute(delete(Usuario).where(Usuario.usuario.in_(["t_vis", "t_op"]))); await db.commit()
asyncio.run(main())
print("FALLAS:", fallas or "ninguna")
