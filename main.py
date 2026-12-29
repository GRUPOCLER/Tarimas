from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import asyncio, os
# CLER Forecast solo se carga si FORECAST_ACTIVO=1, y si no puede cargar (p. ej. falta una dependencia) Tarimas arranca igual.
fc = None
if os.getenv("FORECAST_ACTIVO", "0") == "1":
    try:
        from forecast import app as fc
    except Exception as _e:
        print(f"[forecast] no se cargo: {type(_e).__name__}: {_e}")
        fc = None
vt = None
try:
    from ventas import app as vt
    if not vt.ACTIVO:
        vt = None
except Exception as _e:
    print(f"[ventas] no se cargo: {type(_e).__name__}: {_e}")
    vt = None
from dotenv import load_dotenv
from sqlalchemy import text

load_dotenv()

from database import engine, Base
from services import medicion
from services.medicion import Medidor
import models.mfa  # noqa: F401  (registra la tabla del segundo factor)
from routers import correo, induccion, gastos, syg_compras, mesa, calculadora, comercial, comercial_venta, auth, entregas, catalogo, dashboard, setup, odoo, admin, reimpresiones, analisis, ov, inventario, inventario_rec, inventario_fin, inventario_cic, inventario_xlsx, inventario_cons, inventario_resp, inventario_hist, inventario_desemp, inventario_agr, inventario_otros, inventario_soc, mov_odoo, seguimiento, acomodo, recepcion, ov_reportes, guias, rehab, ov_cuadrillas, ov_alertas, portal_ov, incidencias

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Crear tablas al iniciar
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("ALTER TABLE inv_incidencias ADD COLUMN IF NOT EXISTS almacen_virtual VARCHAR(120)"))
        await conn.execute(text("ALTER TABLE inv_incidencias ADD COLUMN IF NOT EXISTS validacion_odoo VARCHAR(16)"))
        await conn.execute(text("ALTER TABLE inv_incidencias ADD COLUMN IF NOT EXISTS odoo_cantidad DOUBLE PRECISION"))
        await conn.execute(text("ALTER TABLE inv_incidencias ADD COLUMN IF NOT EXISTS odoo_reservado DOUBLE PRECISION"))
        await conn.execute(text("ALTER TABLE inv_incidencias ADD COLUMN IF NOT EXISTS odoo_fecha TIMESTAMP"))
        await conn.execute(text("ALTER TABLE inv_incidencias ADD COLUMN IF NOT EXISTS pasada_fecha TIMESTAMP"))
        await conn.execute(text("ALTER TABLE inv_incidencias ADD COLUMN IF NOT EXISTS pasada_por VARCHAR(120)"))
        await conn.execute(text("ALTER TABLE inv_conteo_lineas ADD COLUMN IF NOT EXISTS id_origen VARCHAR(20)"))
        for ddl in ("origenes TEXT", "sociedad VARCHAR(60)", "oculto BOOLEAN DEFAULT FALSE", "oculto_por VARCHAR(120)", "oculto_fecha TIMESTAMP", "oculto_motivo VARCHAR(300)"):
            await conn.execute(text("ALTER TABLE inv_conteos ADD COLUMN IF NOT EXISTS " + ddl))
        await conn.execute(text("ALTER TABLE catalogo ADD COLUMN IF NOT EXISTS valores_hoja TEXT"))
        await conn.execute(text("ALTER TABLE catalogo ADD COLUMN IF NOT EXISTS linea VARCHAR(12)"))
        await conn.execute(text("ALTER TABLE catalogo ADD COLUMN IF NOT EXISTS fuentes TEXT"))
        await conn.execute(text("ALTER TABLE catalogo_refacciones ADD COLUMN IF NOT EXISTS ubicacion VARCHAR(60)"))
        await conn.execute(text("ALTER TABLE prod_clase ADD COLUMN IF NOT EXISTS piezas_tarima INTEGER"))
        await conn.execute(text("ALTER TABLE rehab_costos ADD COLUMN IF NOT EXISTS iva FLOAT"))
        await conn.execute(text("ALTER TABLE syg_or ADD COLUMN IF NOT EXISTS cliente VARCHAR(160)"))
        await conn.execute(text("ALTER TABLE syg_or ADD COLUMN IF NOT EXISTS estado_origen VARCHAR(60)"))
        await conn.execute(text("ALTER TABLE syg_or ADD COLUMN IF NOT EXISTS resolucion TEXT"))
        await conn.execute(text("ALTER TABLE syg_linea ADD COLUMN IF NOT EXISTS alerta VARCHAR(60)"))
        await conn.execute(text("ALTER TABLE syg_or ADD COLUMN IF NOT EXISTS ticket VARCHAR(12)"))
        await conn.execute(text("ALTER TABLE syg_or ADD COLUMN IF NOT EXISTS origen VARCHAR(60)"))
        await conn.execute(text("ALTER TABLE inv_ubicaciones ADD COLUMN IF NOT EXISTS almacen_id INTEGER"))
        await conn.execute(text("ALTER TABLE inv_ubicaciones ADD COLUMN IF NOT EXISTS almacen VARCHAR(120)"))
        await conn.execute(text("ALTER TABLE ov_cajas ADD COLUMN IF NOT EXISTS reimpresion_libre BOOLEAN DEFAULT false"))
        await conn.execute(text("ALTER TABLE rehab_equipos ADD COLUMN IF NOT EXISTS ubicacion_prevista VARCHAR(60)"))
        await conn.execute(text("ALTER TABLE rehab_equipos ADD COLUMN IF NOT EXISTS id_carga VARCHAR(90)"))
        for col, tipo in (("apartado_por", "VARCHAR(120)"), ("apartado_cliente", "VARCHAR(120)"), ("apartado_hasta", "TIMESTAMP"), ("apartado_en", "TIMESTAMP"), ("entregado_en", "TIMESTAMP"), ("entregado_por", "VARCHAR(120)")):
            await conn.execute(text(f"ALTER TABLE rehab_equipos ADD COLUMN IF NOT EXISTS {col} {tipo}"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_rehab_equipos_id_carga ON rehab_equipos (id_carga)"))
        for col, tipo in (("origen_tipo", "VARCHAR(20)"), ("origen_folio", "VARCHAR(80)"), ("unidad_negocio", "VARCHAR(60)"), ("salida_doc_id", "VARCHAR(12)"), ("salida_tipo", "VARCHAR(20)"), ("validacion", "VARCHAR(12)"), ("validado_por", "VARCHAR(60)"), ("validado_en", "TIMESTAMP"), ("validacion_nota", "VARCHAR(300)"), ("venta_precio_lista", "DOUBLE PRECISION"), ("venta_descuento", "DOUBLE PRECISION"), ("venta_precio", "DOUBLE PRECISION"), ("venta_cliente", "VARCHAR(120)")):
            await conn.execute(text(f"ALTER TABLE rehab_equipos ADD COLUMN IF NOT EXISTS {col} {tipo}"))
        # primer arranque del modulo Rehabilitados: la jefatura de Inventario pasa a ser jefe de almacen del modulo nuevo
        await conn.execute(text("INSERT INTO usuario_modulos (usuario, modulo, rol) SELECT usuario, 'rehab', 'almacen' FROM usuario_modulos WHERE modulo = 'inventario' AND rol = 'gerente' AND NOT EXISTS (SELECT 1 FROM usuario_modulos WHERE modulo = 'rehab')"))
        await conn.execute(text("ALTER TABLE catalogo ADD COLUMN IF NOT EXISTS campos_manuales TEXT"))
        await conn.execute(text("ALTER TABLE catalogo ADD COLUMN IF NOT EXISTS origen VARCHAR(12) DEFAULT 'hoja'"))
        await conn.execute(text("ALTER TABLE catalogo ADD COLUMN IF NOT EXISTS editado_por VARCHAR(50)"))
        await conn.execute(text("ALTER TABLE catalogo ADD COLUMN IF NOT EXISTS editado_en TIMESTAMP"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS prep_cuadrilla_id INTEGER"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ordenes_venta_prep_cuadrilla_id ON ordenes_venta (prep_cuadrilla_id)"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS cuadrilla_id INTEGER"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ordenes_venta_cuadrilla_id ON ordenes_venta (cuadrilla_id)"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS complemento_de VARCHAR(30)"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_ordenes_venta_complemento_de ON ordenes_venta (complemento_de)"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS asig_surtido VARCHAR(50)"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS asig_surtido_en TIMESTAMP"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS asig_surtido_por VARCHAR(50)"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS asig_prep VARCHAR(50)"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS asig_prep_en TIMESTAMP"))
        await conn.execute(text("ALTER TABLE ordenes_venta ADD COLUMN IF NOT EXISTS asig_prep_por VARCHAR(50)"))
        # Migracion ligera: agregar columnas nuevas si no existen
        await conn.execute(text(
            "ALTER TABLE productos ADD COLUMN IF NOT EXISTS cantidad_asignada INTEGER DEFAULT 0"
        ))
        await conn.execute(text(
            "ALTER TABLE productos ADD COLUMN IF NOT EXISTS cantidad_pendiente INTEGER DEFAULT 0"
        ))
        # Backfill: productos sin asignaciones previas quedan con pendiente = total
        await conn.execute(text(
            "UPDATE productos SET cantidad_pendiente = cantidad_total "
            "WHERE cantidad_asignada = 0 AND (cantidad_pendiente IS NULL OR cantidad_pendiente = 0)"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS peso_palet_kg FLOAT DEFAULT 0"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS largo_cm FLOAT DEFAULT 0"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS ancho_cm FLOAT DEFAULT 0"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS alto_cm FLOAT DEFAULT 0"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS tipo_bulto VARCHAR(10) DEFAULT 'tarima'"
        ))
        await conn.execute(text(
            "ALTER TABLE log_accesos ADD COLUMN IF NOT EXISTS fecha_local TIMESTAMP "
            "DEFAULT (now() AT TIME ZONE 'America/Mexico_City')"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS ultima_impresion_en TIMESTAMP"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS ultima_impresion_por VARCHAR(50)"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS sueltas_primera_en TIMESTAMP"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS sueltas_ultima_en TIMESTAMP"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS sueltas_ultima_por VARCHAR(50)"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS packing_primera_en TIMESTAMP"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS packing_ultima_en TIMESTAMP"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS packing_ultima_por VARCHAR(50)"
        ))
        await conn.execute(text(
            "ALTER TABLE solicitudes_reimpresion ADD COLUMN IF NOT EXISTS datos_json TEXT"
        ))
        await conn.execute(text(
            "ALTER TABLE solicitudes_reimpresion ADD COLUMN IF NOT EXISTS fecha_solicitud_local TIMESTAMP "
            "DEFAULT (now() AT TIME ZONE 'America/Mexico_City')"
        ))
        await conn.execute(text(
            "ALTER TABLE solicitudes_cambio_sistema ADD COLUMN IF NOT EXISTS fecha_solicitud_local TIMESTAMP "
            "DEFAULT (now() AT TIME ZONE 'America/Mexico_City')"
        ))
        await conn.execute(text(
            "ALTER TABLE almacenes_traspaso ADD COLUMN IF NOT EXISTS tipo VARCHAR(10) DEFAULT 'destino'"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS ids_entregas_fusionadas TEXT"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS impresa_veces INTEGER DEFAULT 0"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS primera_impresion_en TIMESTAMP"
        ))
        await conn.execute(text(
            "ALTER TABLE tarimas ADD COLUMN IF NOT EXISTS primera_impresion_por VARCHAR(50)"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS etiquetas_sueltas_impresas_veces INTEGER DEFAULT 0"
        ))
        await conn.execute(text(
            "ALTER TABLE entregas ADD COLUMN IF NOT EXISTS packing_impreso_veces INTEGER DEFAULT 0"
        ))

    # Convertir columnas enum de entregas a texto simple — en transacciones
    # independientes para que un fallo no aborte la migracion principal
    for stmt in [
        "ALTER TABLE entregas ALTER COLUMN sistema DROP DEFAULT",
        "ALTER TABLE entregas ALTER COLUMN sistema TYPE VARCHAR(20) USING sistema::text",
        "UPDATE entregas SET sistema = 'TAR' WHERE sistema = 'tarimas'",
        "UPDATE entregas SET sistema = 'CS'  WHERE sistema = 'carga_suelta'",
        "UPDATE entregas SET sistema = 'MIX' WHERE sistema = 'mixta'",
        "ALTER TABLE entregas ALTER COLUMN estatus DROP DEFAULT",
        "ALTER TABLE entregas ALTER COLUMN estatus TYPE VARCHAR(20) USING estatus::text",
        "ALTER TABLE entregas ALTER COLUMN estatus SET DEFAULT 'pendiente'",
        "DROP TYPE IF EXISTS sistemaenum",
        "DROP TYPE IF EXISTS estatusentrega",
        "ALTER TABLE usuarios ALTER COLUMN rol DROP DEFAULT",
        "ALTER TABLE usuarios ALTER COLUMN rol TYPE VARCHAR(20) USING rol::text",
        "ALTER TABLE usuarios ALTER COLUMN rol SET DEFAULT 'operador'",
        "UPDATE usuarios SET rol = 'operador' WHERE rol = 'editor'",
        "DROP TYPE IF EXISTS rolenum",
        "ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS email VARCHAR(120)",
        "ALTER TABLE inv_conteos ADD COLUMN IF NOT EXISTS sync_base TIMESTAMP",
    ]:
        try:
            async with engine.begin() as conn2:
                await conn2.execute(text(stmt))
            print(f"[migracion] OK: {stmt}")
        except Exception as e:
            print(f"[migracion] omitida ({stmt}): {type(e).__name__}: {e}")
    await _migrar_accesos_por_modulo()
    try:
        await _migrar_seguimiento()
    except Exception as e:
        print(f"[migracion] seguimiento omitida: {type(e).__name__}: {e}")
    try:
        await _migrar_catalogo()
    except Exception as e:
        print(f"[migracion] catalogo omitida: {type(e).__name__}: {e}")
    await _asegurar_admins()
    tarea_sync = None
    if inventario.INTERVALO_MIN and os.getenv("ODOO_URL"):
        tarea_sync = asyncio.create_task(inventario.bucle_sync())
    tarea_mesa = asyncio.create_task(mesa.bucle_sync()) if os.getenv("ODOO_URL") and os.getenv("MESA_SYNC_MIN", "5") != "0" else None
    if fc:
        try:
            await fc.iniciar()
        except Exception as e:
            print(f"[forecast] no arranco: {type(e).__name__}: {e}")
    if vt:
        try:
            await vt.iniciar()
        except Exception as e:
            print(f"[ventas] no arranco: {type(e).__name__}: {e}")
    yield
    if fc:
        await fc.detener()
    if tarea_sync:
        tarea_sync.cancel()
    if tarea_mesa:
        tarea_mesa.cancel()

async def _migrar_seguimiento():
    """Una sola vez: OV y guias pasan de Ventas al modulo Seguimiento de OV y guias (portal_ov). Quien las usaba conserva el acceso:
    comercial y gerente_comercial -> seguimiento; vendedor y garantias -> vendedor. No toca a quien ya tiene portal_ov."""
    from sqlalchemy import select
    from database import AsyncSessionLocal
    from models.models import UsuarioModulo, RehabConfig
    async with AsyncSessionLocal() as db:
        if await db.get(RehabConfig, "migr_seguimiento"):
            return
        con_portal = {m.usuario for m in (await db.execute(select(UsuarioModulo).where(UsuarioModulo.modulo == "portal_ov"))).scalars()}
        n = 0
        for m in (await db.execute(select(UsuarioModulo).where(UsuarioModulo.modulo == "comercial"))).scalars().all():
            if m.usuario in con_portal:
                continue
            rol = "seguimiento" if m.rol in ("comercial", "gerente_comercial") else "vendedor" if m.rol in ("vendedor", "garantias") else None
            if rol:
                db.add(UsuarioModulo(usuario=m.usuario, modulo="portal_ov", rol=rol)); n += 1
        db.add(RehabConfig(clave="migr_seguimiento", valor=1))
        await db.commit()
        print(f"[migracion] Seguimiento de OV y guias: {n} usuarios")


async def _migrar_catalogo():
    """Una sola vez: el Catalogo de Pesos y Medidas pasa a ser modulo propio. Quien lo usaba desde Embarques o Refacciones
    lo conserva (gerente si era gerente; solo lectura si todos sus roles eran de solo lectura; operador en los demas)."""
    from sqlalchemy import select, func
    from database import AsyncSessionLocal
    from models.models import UsuarioModulo, CatalogoEditor
    async with AsyncSessionLocal() as db:
        if (await db.execute(select(func.count()).select_from(UsuarioModulo).where(UsuarioModulo.modulo == "catalogo"))).scalar():
            return
        filas = (await db.execute(select(UsuarioModulo).where(UsuarioModulo.modulo.in_(("embarques", "refacciones"))))).scalars().all()
        roles = {}
        for f in filas:
            roles.setdefault(f.usuario, []).append(f.rol)
        for e in (await db.execute(select(CatalogoEditor))).scalars():
            roles.setdefault(e.usuario, ["operador"])
        for u, rs in roles.items():
            rol = "gerente" if "gerente" in rs else "visualizador" if all(r == "visualizador" for r in rs) else "operador"
            db.add(UsuarioModulo(usuario=u, modulo="catalogo", rol=rol))
        await db.commit()
        print(f"[migracion] Catalogo como modulo propio: {len(roles)} usuarios")


async def _migrar_accesos_por_modulo():
    """Una sola vez: pasa el rol global anterior a accesos por modulo.
    operador/gerente -> Embarques con ese rol; sap/facturacion -> Refacciones.
    Solo corre si usuario_modulos esta vacia (no vuelve a tocar lo que el admin ajuste)."""
    try:
        async with engine.begin() as conn:
            n = (await conn.execute(text("SELECT COUNT(*) FROM usuario_modulos"))).scalar() or 0
            if n:
                return
            rows = (await conn.execute(text("SELECT usuario, rol FROM usuarios WHERE rol <> 'admin'"))).all()
            for usuario, rol in rows:
                if rol in ("operador", "gerente"):
                    mod, r = "embarques", rol
                elif rol in ("sap", "facturacion"):
                    mod, r = "refacciones", rol
                else:
                    mod, r = "embarques", "operador"
                await conn.execute(text("INSERT INTO usuario_modulos (usuario, modulo, rol) VALUES (:u,:m,:r)"),
                                   {"u": usuario, "m": mod, "r": r})
            await conn.execute(text("UPDATE usuarios SET rol = 'usuario' WHERE rol <> 'admin'"))
            print(f"[migracion] accesos por modulo: {len(rows)} usuarios migrados")
    except Exception as e:
        print(f"[migracion] accesos por modulo omitida: {type(e).__name__}: {e}")

async def _asegurar_admins():
    """Recuperacion de acceso: los usuarios o correos listados en la variable ADMIN_USUARIOS
    (separados por coma, p. ej. "procesos,gestion@grupocler.com.mx") quedan como admin y activos
    cada vez que arranca el servidor. Si la variable no existe, no hace nada."""
    import os
    lista = [x.strip().lower() for x in os.getenv("ADMIN_USUARIOS", "").split(",") if x.strip()]
    if not lista:
        return
    try:
        async with engine.begin() as conn:
            for x in lista:
                r = await conn.execute(
                    text("UPDATE usuarios SET rol = 'admin', activo = true WHERE lower(usuario) = :x OR lower(email) = :x"),
                    {"x": x})
                print(f"[admin] {x}: {r.rowcount} usuario(s) dejados como admin")
    except Exception as e:
        print(f"[admin] ADMIN_USUARIOS omitido: {type(e).__name__}: {e}")

medicion.instalar(engine)
# La documentacion automatica (/docs, /openapi.json) lista las 480+ rutas: solo se publica si se pide con DOCS_ACTIVAS=1
_docs = os.getenv("DOCS_ACTIVAS") == "1"
app = FastAPI(
    title="Sistema Operativo GRUPO CLER",
    version="2.0.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs else None, redoc_url=None, openapi_url="/openapi.json" if _docs else None,
)

# Tope de tamano de lo que se sube (evita que un archivo enorme agote la memoria del servidor). MAX_SUBIDA_MB, 40 por omision.
_MAX_BYTES = int(float(os.getenv("MAX_SUBIDA_MB", "40")) * 1024 * 1024)

@app.middleware("http")
async def cabeceras_y_tope(request, call_next):
    from fastapi.responses import JSONResponse
    try:
        largo = int(request.headers.get("content-length") or 0)
    except ValueError:
        largo = 0
    if largo > _MAX_BYTES:
        return JSONResponse({"detail": f"El archivo es demasiado grande (maximo {_MAX_BYTES // 1048576} MB)."}, status_code=413)
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "no-referrer")
    h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    h.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
    if request.url.path.startswith("/api/") and "cache-control" not in h:
        h["Cache-Control"] = "no-store"      # las respuestas de la API llevan datos de la empresa: no se guardan en cache
    return resp

from services import solo_lectura
app.middleware("http")(solo_lectura.middleware)
app.add_middleware(Medidor)
# Origenes extra (p. ej. el front de pruebas) en la variable ORIGENES_PERMITIDOS, separados por coma
_origenes = ["https://cler-frontend-production.up.railway.app", "http://localhost:5173"]   # produccion y desarrollo local
_origenes += [o.strip().rstrip("/") for o in os.getenv("ORIGENES_PERMITIDOS", "").split(",") if o.strip().startswith("http")]
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(_origenes)),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.include_router(auth.router,      prefix="/api/auth",      tags=["auth"])
app.include_router(entregas.router,  prefix="/api/entregas",  tags=["entregas"])
app.include_router(catalogo.router,  prefix="/api/catalogo",  tags=["catalogo"])
app.include_router(dashboard.router, prefix="/api/dashboard", tags=["dashboard"])
app.include_router(setup.router,     prefix="/api/setup",     tags=["setup"])
app.include_router(odoo.router,      prefix="/api/odoo",      tags=["odoo"])
app.include_router(admin.router,     prefix="/api/admin",     tags=["admin"])
app.include_router(reimpresiones.router, prefix="/api/reimpresiones", tags=["reimpresiones"])
app.include_router(analisis.router, prefix="/api/analisis", tags=["analisis"])
app.include_router(portal_ov.router, prefix="/api/portal", tags=["portal"])
app.include_router(incidencias.router, prefix="/api/incidencias", tags=["incidencias"])
app.include_router(ov_alertas.router, prefix="/api/ov-alertas", tags=["ov-alertas"])
app.include_router(ov_cuadrillas.router, prefix="/api/ov-cuadrillas", tags=["ov-cuadrillas"])
app.include_router(ov.router, prefix="/api/ov", tags=["ov"])
app.include_router(ov_reportes.router, prefix="/api/ov-reportes", tags=["ov-reportes"])
app.include_router(seguimiento.router, prefix="/api/seguimiento", tags=["seguimiento"])
app.include_router(inventario.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_rec.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_fin.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_cic.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_xlsx.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_cons.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_resp.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_hist.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_desemp.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_agr.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_otros.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(inventario_soc.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(mov_odoo.router, prefix="/api/inventario", tags=["inventario"])
app.include_router(acomodo.router, prefix="/api/acomodo", tags=["acomodo"])
app.include_router(recepcion.router, prefix="/api/recepcion", tags=["recepcion"])
app.include_router(guias.router, prefix="/api/guias", tags=["guias"])
app.include_router(calculadora.router, prefix="/api/calculadora", tags=["calculadora"])
app.include_router(syg_compras.router, prefix="/api/syg-compras", tags=["syg-compras"])
app.include_router(mesa.router, prefix="/api/mesa", tags=["mesa-ecommerce"])
app.include_router(gastos.router, prefix="/api/gastos", tags=["gastos"])
app.include_router(induccion.router, prefix="/api/induccion", tags=["induccion"])
app.include_router(correo.router, prefix="/api/correo", tags=["correo"])
if vt:   # CLER Ventas (VENTAS_ACTIVO=0 lo apaga): rutas en /api/vt, tablas vt_*
    app.include_router(vt.router)
    app.middleware("http")(vt.interco)
if fc:   # CLER Forecast (FORECAST_ACTIVO=1): rutas en /api/fc, tablas fc_*
    app.include_router(fc.router)
    app.middleware("http")(fc.vaciar_cache)
app.include_router(comercial.router, prefix="/api/comercial", tags=["comercial"])
app.include_router(comercial_venta.router, prefix="/api/comercial", tags=["comercial"])
app.include_router(rehab.router, prefix="/api/rehab", tags=["rehab"])

@app.get("/")
def root():
    return {"sistema": "GRUPO CLER", "version": "2.0.0", "status": "ok"}
