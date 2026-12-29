"""Seguimiento de OV y guias (portal_ov) + migracion desde Ventas. DATABASE_URL="postgresql://postgres@127.0.0.1:5544/tar_t" python3 tests/test_seguimiento.py"""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
import main
from sqlalchemy import delete
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario, UsuarioModulo, RehabConfig
from services.auth import hashear_password

fallas = []
def ok(c, m):
    if not c: fallas.append(m); print("FALLA:", m)

U = ("t_seg", "t_ven", "t_suc", "t_com", "t_gcom")

async def limpiar():
    async with AsyncSessionLocal() as db:
        await db.execute(delete(UsuarioModulo).where(UsuarioModulo.usuario.in_(U)))
        await db.execute(delete(Usuario).where(Usuario.usuario.in_(U)))
        await db.commit()

async def run():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    await limpiar()
    async with AsyncSessionLocal() as db:
        for u in U:
            db.add(Usuario(usuario=u, password_hash=hashear_password("Clave1234"), rol="operador", activo=True, nombre_display=u))
        db.add(UsuarioModulo(usuario="t_seg", modulo="portal_ov", rol="seguimiento"))
        db.add(UsuarioModulo(usuario="t_ven", modulo="portal_ov", rol="vendedor"))
        db.add(UsuarioModulo(usuario="t_suc", modulo="portal_ov", rol="sucursal"))
        db.add(UsuarioModulo(usuario="t_com", modulo="comercial", rol="comercial"))        # sin portal_ov: aun consulta guias
        db.add(UsuarioModulo(usuario="t_gcom", modulo="comercial", rol="gerente_comercial"))
        await db.commit()
    # migracion: con el marcador puesto no toca nada; sin el, da portal_ov a quien venia de comercial
    async with AsyncSessionLocal() as db:
        await db.execute(delete(RehabConfig).where(RehabConfig.clave == "migr_seguimiento")); await db.commit()
    await main._migrar_seguimiento()
    async with AsyncSessionLocal() as db:
        from sqlalchemy import select
        r = {m.usuario: m.rol for m in (await db.execute(select(UsuarioModulo).where(UsuarioModulo.modulo == "portal_ov", UsuarioModulo.usuario.in_(U)))).scalars()}
    ok(r.get("t_com") == "seguimiento" and r.get("t_gcom") == "seguimiento", f"migracion comercial -> seguimiento {r}")
    ok(r.get("t_ven") == "vendedor" and r.get("t_suc") == "sucursal" and r.get("t_seg") == "seguimiento", "no pisa a quien ya tenia portal_ov")
    await main._migrar_seguimiento()          # segunda vez: no duplica
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(UsuarioModulo).where(UsuarioModulo.modulo == "portal_ov", UsuarioModulo.usuario == "t_com"))).scalars().all()
    ok(len(n) == 1, "migracion idempotente")
    tr = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        async def H(u):
            r = await c.post("/api/auth/login", json={"usuario": u, "password": "Clave1234"}); return {"Authorization": "Bearer " + r.json()["token"]}
        Hs, Hv, Hsu = await H("t_seg"), await H("t_ven"), await H("t_suc")
        r = await c.get("/api/comercial/guias?dias=30", headers=Hs); ok(r.status_code == 200, f"seguimiento ve listado de guias {r.status_code} {r.text[:120]}")
        r = await c.get("/api/comercial/guias?dias=30", headers=Hv); ok(r.status_code == 403, "vendedor no ve el listado completo")
        r = await c.get("/api/comercial/guias/buscar?q=ABC123", headers=Hv); ok(r.status_code == 200, f"vendedor busca guia {r.status_code}")
        r = await c.get("/api/comercial/guias/buscar?q=ABC123", headers=Hsu); ok(r.status_code == 403, "sucursal no consulta guias")
        r = await c.get("/api/portal/ov/NOEXISTE1", headers=Hs); ok(r.status_code in (404, 400), f"seguimiento consulta OV (no existe -> 404) {r.status_code}")
        r = await c.get("/api/comercial/ov/NOEXISTE1", headers=Hs); ok(r.status_code in (404, 405), "ya no existe el rastreo duplicado en Ventas")
        r = await c.get("/api/admin/modulos", headers={"Authorization": "Bearer x"}); 
    await limpiar()
    async with AsyncSessionLocal() as db:
        await db.execute(delete(RehabConfig).where(RehabConfig.clave == "migr_seguimiento")); await db.commit()
    print("FALLAS:", fallas or "ninguna")

asyncio.run(run())
