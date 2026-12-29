"""Permisos: matriz rol x endpoint, fuga entre canales (H1), costos (H2), segregacion de funciones (H3) y plan efectivo unico (H4).
Correr: python tests/test_forecast_permisos.py"""
import os, sys, asyncio
from datetime import datetime
BD = "/tmp/permisos_prueba.db"
if os.path.exists(BD):
    os.remove(BD)
os.environ.update(ACTUALIZACION_AUTOMATICA="0", DATABASE_URL=f"sqlite+aiosqlite:///{BD}", JWT_SECRET="x" * 32, ADMIN_USUARIOS="admin", ADMIN_PASSWORD_INICIAL="clave-segura-1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from forecast.db import Base, engine, AsyncSessionLocal
from forecast.models import ForecastCorrida, ForecastValor, Venta, Producto, Usuario, Ajuste
from forecast.auth import hashear
from forecast.services.util import ultimo_mes_cerrado, sumar_meses

fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c:
        fallas.append(m)

PER = ultimo_mes_cerrado()
FUT = sumar_meses(PER, 2)
from tests.fc_harness import app


async def main():
    async with app.router.lifespan_context(app):
        async with AsyncSessionLocal() as db:
            db.add(Producto(sku="S1", descripcion="Producto uno", precio=10.0, costo=6.0))
            db.add(ForecastCorrida(ultimo_mes_cerrado=PER, oficial=True, vigente=True, series=2)); await db.flush()
            for canal in ("A", "B"):
                db.add(ForecastValor(corrida_id=1, sku="S1", canal=canal, periodo=FUT, p10=80, p50=100, p90=120, metodo="tendencia"))
            db.add(Venta(erp_origen="ODOO", ref_origen="b1", fecha=datetime(2026, 1, 5).date(), periodo=PER, sku="S1", canal="B", cantidad=900, monto=9000.0))
            for u, rol, canales in (("planea", "planeacion", ""), ("planea2", "planeacion", ""), ("compra", "compras", ""), ("dir", "director", ""), ("gera", "gerente", "A"),
                                     ("gersin", "gerente", ""), ("consul", "consulta", ""), ("capt", "captura", ""), ("dira", "director", "A")):
                db.add(Usuario(usuario=u, password_hash=hashear("clave-larga-1"), rol=rol, canales=canales, activo=True))
            await db.commit()
            from sqlalchemy import select as _s
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
            async def entra(u, p="clave-larga-1"):
                r = await c.post("/api/fc/auth/login", json={"usuario": u, "password": p}); return {"Authorization": "Bearer " + r.json()["token"]}
            H = {u: await entra(u) for u in ("planea", "planea2", "compra", "dir", "gera", "gersin", "consul", "capt", "dira")}
            H["admin"] = await entra("admin", "clave-segura-1")
            EMPRESA = ["/api/fc/forecast/compras", "/api/fc/reportes/inventario", "/api/fc/reportes/abc-xyz", "/api/fc/reportes/margen", "/api/fc/reportes/abc-xyz/productos?celda=AX"]
            # H1: datos de toda la empresa solo para quien compra/planea/dirige sin limite de canal
            for u in ("admin", "planea", "compra", "dir"):
                for ep in EMPRESA:
                    r = await c.get(ep, headers=H[u]); ok(r.status_code in (200, 400), f"{u} ve {ep} ({r.status_code})")
            for u in ("gera", "gersin", "consul", "capt", "dira"):
                for ep in EMPRESA:
                    r = await c.get(ep, headers=H[u]); ok(r.status_code == 403, f"{u} NO ve {ep} ({r.status_code})")
            # tablero: sin semaforos de empresa para gerente
            t = (await c.get("/api/fc/tablero", headers=H["gera"])).json()
            ok(t.get("restringido") is True and t["estrellas_en_riesgo"] == [] and sum(t["semaforo"].values()) == 0, "tablero del gerente sin datos de la empresa")
            t = (await c.get("/api/fc/tablero", headers=H["planea"])).json(); ok(t.get("restringido") is False, "tablero de planeacion completo")
            # gerente sin canales = sin acceso (antes veia todo)
            r = (await c.get("/api/fc/forecast/plan", headers=H["gersin"])).json(); ok(r["filas"] == [], f"gerente sin canales no ve plan ({len(r['filas'])} filas)")
            r = (await c.get("/api/fc/forecast/plan", headers=H["gera"])).json(); ok({f["canal"] for f in r["filas"]} == {"A"}, "gerente A solo ve canal A")
            r = (await c.get("/api/fc/forecast/plan", headers=H["consul"])).json(); ok({f["canal"] for f in r["filas"]} == {"A", "B"}, "consulta sin limite ve todos los canales")
            r = await c.get("/api/fc/forecast/plan?canal=B", headers=H["gersin"]); ok(r.status_code == 403 or r.json()["filas"] == [], "gerente sin canales pidiendo canal B: nada")
            # H2: costo
            for u, ve in (("planea", True), ("compra", True), ("dir", True), ("admin", True), ("gera", False), ("consul", False), ("capt", False)):
                ps = (await c.get("/api/fc/admin/productos?q=S1", headers=H[u])).json()
                ok((ps[0]["costo"] is not None) == ve, f"costo {'visible' if ve else 'oculto'} para {u}")
            # alta de gerente sin canales
            r = await c.post("/api/fc/auth/usuarios", headers=H["admin"], json={"usuario": "nuevo", "rol": "gerente", "password": "clave-larga-1", "canales": []}); ok(r.status_code == 400, "alta de gerente sin canales rechazada")
            r = await c.post("/api/fc/auth/usuarios", headers=H["admin"], json={"usuario": "nuevo", "rol": "gerente", "password": "clave-larga-1", "canales": ["A"]}); ok(r.status_code == 200, "alta de gerente con canal")
            # H3: quien propone no aprueba lo suyo
            async def propone(u, cant):
                r = await c.post("/api/fc/ajustes", headers=H[u], json={"sku": "S1", "canal": "A", "periodo": FUT, "cantidad": cant, "motivo": "acuerdo en reunion", "categoria": "acuerdo_canal"}); return r.json()["id"]
            a1 = await propone("planea", 130)
            r = await c.post(f"/api/fc/ajustes/{a1}/resolver", headers=H["planea"], json={"decision": "aprobado"}); ok(r.status_code == 403, "planeacion no aprueba su propio ajuste")
            r = await c.post(f"/api/fc/ajustes/{a1}/resolver", headers=H["planea"], json={"decision": "rechazado"}); ok(r.status_code == 200, "pero si puede rechazarlo/retirarlo")
            a2 = await propone("planea", 130)
            r = await c.post(f"/api/fc/ajustes/{a2}/resolver", headers=H["admin"], json={"decision": "aprobado"}); ok(r.status_code == 200, "admin aprueba el de otro")
            a3 = await propone("admin", 140)
            r = await c.post(f"/api/fc/ajustes/{a3}/resolver", headers=H["admin"], json={"decision": "aprobado", "nota": "corta"}); ok(r.status_code == 403, "admin propio sin nota suficiente: rechazado")
            r = await c.post(f"/api/fc/ajustes/{a3}/resolver", headers=H["admin"], json={"decision": "aprobado", "nota": "Aprobado por urgencia, minuta FSGC-00 del 21/12"}); ok(r.status_code == 200, "admin propio con nota: permitido")
            a4 = await propone("planea", 150)
            r = await c.post(f"/api/fc/ajustes/{a4}/resolver", headers=H["dir"], json={"decision": "aprobado"}); ok(r.status_code == 200, "director aprueba el de planeacion")
            # catalogo de motivos
            r = await c.post("/api/fc/ajustes", headers=H["planea"], json={"sku": "S1", "canal": "A", "periodo": FUT, "cantidad": 1, "motivo": "acuerdo en reunion"}); ok(r.status_code == 400, "ajuste sin tipo de motivo rechazado")
            r = await c.post("/api/fc/ajustes", headers=H["planea"], json={"sku": "S1", "canal": "A", "periodo": FUT, "cantidad": 1, "motivo": "corto", "categoria": "otro"}); ok(r.status_code == 400, "«otro» exige detalle de 10 caracteres")
            r = await c.post("/api/fc/ajustes", headers=H["planea"], json={"sku": "S1", "canal": "A", "periodo": FUT, "cantidad": 1, "motivo": "ok", "categoria": "inventada"}); ok(r.status_code == 400, "categoria inexistente rechazada")
            ok(len((await c.get("/api/fc/ajustes/categorias", headers=H["planea"])).json()) == 10, "catalogo de 10 motivos")
            # valor agregado por motivo (mes cerrado: base 100, ajuste 130, real 900 en canal B)
            async with AsyncSessionLocal() as db:
                db.add(Ajuste(sku="S1", canal="B", periodo=PER, cantidad_base=100, cantidad=130, motivo="promo", categoria="promocion", estado="aprobado", creado_por="planea", resuelto_por="dir", resuelto_en=datetime.utcnow()))
                db.add(Ajuste(sku="S1", canal="A", periodo=PER, cantidad_base=0, cantidad=50, motivo="viejo", estado="aprobado", creado_por="planea", resuelto_por="dir", resuelto_en=datetime.utcnow()))
                await db.commit()
            m = (await c.get("/api/fc/reportes/ajustes-motivos?meses=3", headers=H["planea"])).json()
            pr = {x["categoria"]: x for x in m["categorias"]}
            ok(pr["promocion"]["mejora_pts"] > 0 and pr["promocion"]["pct_mejoran"] == 1.0 and "sin_clasificar" in pr, f"ajustes por motivo: {[(k, v['mejora_pts']) for k, v in pr.items()]}")
            mg = (await c.get("/api/fc/reportes/ajustes-motivos?meses=3", headers=H["gera"])).json(); ok({x["categoria"] for x in mg["categorias"]} == {"sin_clasificar"}, "gerente solo ve ajustes de su canal")
            # H4: una sola regla; el ultimo aprobado gana en plan, resumen y cumplimiento
            p = (await c.get(f"/api/fc/forecast/plan?canal=A&desde={FUT}&hasta={FUT}", headers=H["admin"])).json()["filas"][0]
            ok(p["plan"] == 150 and p["ajustado"], f"plan efectivo = ultimo aprobado ({p['plan']})")
            from forecast.services import forecast as F
            async with AsyncSessionLocal() as db:
                v = await F.ajustes_vigentes(db, periodo=FUT); ok(v[("S1", "A", FUT)].cantidad == 150, "ajustes_vigentes: gana el mas reciente")
                b = await F.ajustes_vigentes(db, estados=("borrador",)); ok(not b, "sin borradores pendientes")
            # resumen de inicio por perfil
            R = {u: await c.get("/api/fc/tablero/mi-resumen", headers=H[u]) for u in ("admin", "planea", "compra", "dir", "gera", "gersin", "consul", "capt", "dira")}
            ok(all(r.status_code == 200 for r in R.values()), "mi-resumen responde 200 para todos los roles: " + str({u: r.status_code for u, r in R.items() if r.status_code != 200}))
            J = {u: r.json() for u, r in R.items() if r.status_code == 200}
            ok(J["compra"]["perfil"] == "compras" and "compras" in J["compra"] and "cumplimiento" not in J["compra"], "inicio de compras: estado de la compra, sin cumplimiento")
            ok(J["gera"]["perfil"] == "canal" and "compras" not in J["gera"] and J["gera"]["alcance"] == "Tus canales: A", "inicio del gerente: su canal, sin bloque de compras")
            ok(all(set(i) <= {"sku", "descripcion", "semaforo", "disponible", "en_camino", "vendido_12m", "estrella"} for i in J["gera"]["quiebre"]["items"]), "inicio del gerente: sin costos ni montos")
            ok(J["gera"]["quiebre"]["items"] == [], "gerente A no ve quiebre de productos que solo vende B")
            ok(J["dir"]["perfil"] == "direccion" and "cumplimiento" in J["dir"] and "compras" not in J["dir"], "inicio de direccion: cumplimiento de la empresa")
            ok(J["dira"]["perfil"] == "canal" and J["dira"]["alcance"] == "Tus canales: A", "director con canales limitados: ve su canal")
            ok(J["planea"]["perfil"] == "planeacion" and "compras" in J["planea"] and "cumplimiento" in J["planea"], "inicio de planeacion: compras y cumplimiento")
            ok(J["gersin"]["alcance"].startswith("Tus canales") and J["gersin"]["quiebre"]["items"] == [], "gerente sin canales: nada de otros canales")
    print("\nFALLAS:", "; ".join(fallas) if fallas else "ninguna")
    sys.exit(1 if fallas else 0)

asyncio.run(main())
