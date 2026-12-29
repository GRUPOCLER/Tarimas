"""Apoyo de las pruebas del reporte de ventas dentro de Tarimas: usuarios de prueba con modulo ventas y limpieza de tablas vt_."""
from sqlalchemy import text
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario, UsuarioModulo
from services.auth import hashear_password
CLAVE = "Clave1234"


async def limpiar():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        from ventas.db import Base as VB
        await c.run_sync(VB.metadata.create_all)
        await c.execute(text("DELETE FROM usuario_mfa WHERE usuario LIKE 't_vt%'")); await c.execute(text("DELETE FROM log_accesos WHERE usuario LIKE 't_vt%'"))
        await c.execute(text("DELETE FROM usuario_modulos WHERE usuario LIKE 't_vt%'")); await c.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_vt%'"))
        for t in ("vt_metas", "catalogo_refacciones", "vt_ventas_externas", "vt_reglas_exclusion", "vt_lotes_importacion", "vt_equivalencias_vendedor", "vt_asignacion_cliente", "vt_usuarios", "vt_bitacora"):
            await c.execute(text(f"DELETE FROM {t}"))
    async with AsyncSessionLocal() as d:
        d.add(Usuario(usuario="t_vt_adm", password_hash=hashear_password(CLAVE), rol="admin", activo=True, nombre_display="Admin")); await d.commit()


async def tok(c, u):
    return {"Authorization": "Bearer " + (await c.post("/api/auth/login", json={"usuario": u, "password": CLAVE})).json()["token"]}


async def persona(c, A, usuario, rol_modulo, vendedor_odoo=None):
    """Crea la persona en Tarimas con el rol del modulo Ventas y, si es vendedor, su nombre de Odoo. Devuelve su cabecera de sesion."""
    u = "t_vt_" + usuario
    async with AsyncSessionLocal() as d:
        d.add(Usuario(usuario=u, password_hash=hashear_password(CLAVE), rol="usuario", activo=True, nombre_display=usuario)); await d.commit()
        d.add(UsuarioModulo(usuario=u, modulo="ventas", rol=rol_modulo)); await d.commit()
    if vendedor_odoo:
        await c.post("/api/vt/auth/usuarios", headers=A, json={"usuario": u, "vendedor_odoo": vendedor_odoo})
    return await tok(c, u)
