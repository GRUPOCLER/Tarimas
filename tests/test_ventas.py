"""Reporte de ventas (CLER Ventas) dentro de Tarimas: YTD, metas, catalogo, roles y sesion unica, con Odoo simulado.
DATABASE_URL="postgresql://postgres@127.0.0.1:5544/tar_t" ODOO_URL=http://odoo.test ODOO_DB=db ODOO_LOGIN=u ODOO_API_KEY=k python3 tests/test_ventas.py"""
import os, sys, asyncio, json, io
os.environ.update(ODOO_URL="http://odoo.test", ODOO_DB="db", ODOO_LOGIN="u", ODOO_API_KEY="k")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx, openpyxl, datetime as dt
from sqlalchemy import text
import main
from main import app
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario, UsuarioModulo
from services.auth import hashear_password
from ventas.services import odoo, ventas
fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c: fallas.append(m)
LECT = {'product.product': 0, 'account.move': 0}
E, A = [10, "Edgar Murillo"], [11, "Ana Lopez"]
def mv(i, fecha, u, tipo="out_invoice"): return {"id": i, "invoice_user_id": u, "partner_id": [100, "CLIENTE UNO"], "move_type": tipo, "invoice_date": fecha}
MOVES = [mv(1, "2026-01-10", E), mv(2, "2026-02-05", E), mv(3, "2026-03-10", E), mv(4, "2026-03-20", E), mv(5, "2026-02-07", A),
         mv(6, "2025-01-15", E), mv(7, "2025-02-15", E), mv(8, "2025-03-12", E), mv(9, "2025-03-20", E), mv(10, "2025-12-05", E)]
MOVES += [mv(11, "2024-06-10", E), mv(12, "2026-03-05", [12, "Luis Ruiz"])]
IMP = {11: 5000, 12: 250, 1: 1000, 2: 2000, 3: 500, 4: 700, 5: 400, 6: 800, 7: 1500, 8: 300, 9: 900, 10: 100}
def handler(req):
    p = json.loads(req.content)["params"]
    if p["service"] == "common": return httpx.Response(200, json={"result": 7})
    model, method, args = p["args"][3], p["args"][4], p["args"][5]
    if method in ("read", "search_read") and model in LECT: LECT[model] += 1
    if model == "account.move" and method == "fields_get": return httpx.Response(200, json={"result": {}})
    if model == "account.move":
        d = args[0]; desde = next(c[2] for c in d if c[0] == "invoice_date" and c[1] == ">="); hasta = next(c[2] for c in d if c[0] == "invoice_date" and c[1] == "<=")
        ven = [c[2] for c in d if c[0] == "invoice_user_id.name"]
        return httpx.Response(200, json={"result": [m for m in MOVES if desde <= m["invoice_date"] <= hasta and (not ven or m["invoice_user_id"][1] == ven[0])]})
    if model == "account.move.line":
        ids = args[0][0][2]
        return httpx.Response(200, json={"result": [{"move_id": [i, "x"], "product_id": [1, "p"], "quantity": 1, "price_subtotal": float(IMP[i])} for i in ids]})
    if model == "product.product": return httpx.Response(200, json={"result": [{"id": i, "default_code": "A1"} for i in args[0]]})
    if model == "res.partner": return httpx.Response(200, json={"result": [{"id": i, "category_id": []} for i in args[0]]})
    return httpx.Response(200, json={"result": []})
odoo._TRANSPORT = httpx.MockTransport(handler)
def xlsx(filas):
    wb = openpyxl.Workbook(); ws = wb.active
    for f in filas: ws.append(f)
    b = io.BytesIO(); wb.save(b); return b.getvalue()
ok(ventas.corte_anterior(dt.date(2028, 2, 29)) == dt.date(2027, 2, 28), "29-feb compara contra 28-feb del anio anterior")
ok(ventas.corte_anterior(dt.date(2026, 3, 15)) == dt.date(2025, 3, 15), "mismo dia y mes del anio anterior")
async def preparar():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
        from ventas.db import Base as VB; await c.run_sync(VB.metadata.create_all)
        await c.execute(text("DELETE FROM usuario_mfa WHERE usuario LIKE 't_vt%'")); await c.execute(text("DELETE FROM log_accesos WHERE usuario LIKE 't_vt%'")); await c.execute(text("DELETE FROM usuario_modulos WHERE usuario LIKE 't_vt%'")); await c.execute(text("DELETE FROM usuarios WHERE usuario LIKE 't_vt%'"))
    async with AsyncSessionLocal() as d:
        for u, rol in (("t_vt_adm", "admin"), ("t_vt_jefe", "usuario"), ("t_vt_edgar", "usuario"), ("t_vt_vis", "usuario"), ("t_vt_sin", "usuario")):
            d.add(Usuario(usuario=u, password_hash=hashear_password("Clave1234"), rol=rol, activo=True, nombre_display=u))
        await d.commit()
        d.add(UsuarioModulo(usuario="t_vt_jefe", modulo="ventas", rol="jefe_ventas")); d.add(UsuarioModulo(usuario="t_vt_edgar", modulo="ventas", rol="vendedor_ventas"))
        d.add(UsuarioModulo(usuario="t_vt_vis", modulo="ventas", rol="visualizador")); await d.commit()
async def tok(c, u):
    return {"Authorization": "Bearer " + (await c.post("/api/auth/login", json={"usuario": u, "password": "Clave1234"})).json()["token"]}
async def main():
    await preparar()
    for t in ("vt_metas", "catalogo_refacciones", "vt_ventas_externas", "vt_reglas_exclusion"):
        async with engine.begin() as c: await c.execute(text(f"DELETE FROM {t}"))
    ventas.limpiar_cache() if hasattr(ventas, "limpiar_cache") else None
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
            H = await tok(c, "t_vt_adm"); J = await tok(c, "t_vt_jefe"); V = await tok(c, "t_vt_edgar"); VIS = await tok(c, "t_vt_vis"); SIN = await tok(c, "t_vt_sin")
            ok((await c.get("/api/vt/auth/yo", headers=SIN)).status_code == 403, "sin el modulo Ventas: 403")
            ok((await c.get("/api/vt/auth/yo")).status_code == 401, "sin sesion: 401")
            ok((await c.get("/api/vt/auth/yo", headers=J)).json()["rol"] == "jefe" and (await c.get("/api/vt/auth/yo", headers=H)).json()["rol"] == "admin", "roles: jefe_ventas = jefe, admin de Tarimas = admin")
            r = await c.post("/api/vt/auth/usuarios", headers=H, json={"usuario": "t_vt_edgar", "vendedor_odoo": ""}); ok(r.status_code == 400, "vendedor sin nombre de Odoo se rechaza")
            r = await c.post("/api/vt/auth/usuarios", headers=H, json={"usuario": "t_vt_sin", "vendedor_odoo": "X"}); ok(r.status_code == 404, "no se asigna a quien no tiene el modulo")
            r = await c.post("/api/vt/auth/usuarios", headers=H, json={"usuario": "t_vt_edgar", "vendedor_odoo": "Edgar Murillo"}); ok(r.status_code == 200, "se asigna el nombre de Odoo")
            ok((await c.get("/api/vt/auth/usuarios", headers=J)).status_code == 403, "el jefe no administra nombres de Odoo")
            ok({x["usuario"] for x in (await c.get("/api/vt/auth/usuarios", headers=H)).json()} >= {"t_vt_jefe", "t_vt_edgar", "t_vt_vis"}, "lista las personas con el modulo")
            ok((await c.post("/api/vt/metas/cargar", headers=V, files={"archivo": ("m.xlsx", b"x")})).status_code == 403, "vendedor no carga metas")
            ok((await c.post("/api/vt/metas/cargar", headers=VIS, files={"archivo": ("m.xlsx", b"x")})).status_code == 403, "visualizador no escribe (solo lectura)")
            await c.post("/api/vt/metas/cargar", headers=H, files={"archivo": ("m.xlsx", xlsx([["VENDEDOR","PERIODO","META"]] + [["Edgar Murillo", p, 1000] for p in ("2026-01","2026-02","2026-03","2026-12")]))})
            r = await c.get("/api/vt/reportes/ytd?corte=2026-03-15", headers=H); j = r.json()
            ok(r.status_code == 200, f"ytd responde {r.status_code} {str(j)[:120] if r.status_code != 200 else ''}")
            f = {x["vendedor"]: x for x in j["filas"]}; e = f["Edgar Murillo"]
            ok(e["venta_ytd"] == 3500, f"Edgar YTD = 1000+2000+500 (la factura del 20-mar queda fuera): {e['venta_ytd']}")
            ok(e["venta_ytd_anterior"] == 2600, f"Edgar YTD anterior = 800+1500+300 (la del 20-mar-25 fuera): {e['venta_ytd_anterior']}")
            ok(e["var"] == round(3500/2600 - 1, 4) and e["dif"] == 900, "variacion y diferencia")
            ok(abs(e["meta_ytd"] - (2000 + 1000*15/31)) < 0.01, f"meta YTD = 2 meses + marzo prorrateado 15/31: {e['meta_ytd']}")
            ok(e["meta_anual"] == 4000 and e["cumplimiento"] == round(3500/e["meta_ytd"], 4), "meta anual y cumplimiento sobre meta YTD")
            ok(e["metodo_proyeccion"] == "estacional" and abs(e["proyeccion"] - (3500 + 1000*3500/2600)) < 0.01, f"proyeccion estacional: {e['proyeccion']}")
            ok(e["mensual"][2]["actual"] == 500 and e["mensual"][2]["anterior"] == 1200 and e["mensual"][3]["actual"] is None, "grafica: mes del corte parcial; meses futuros sin dato; anterior completo")
            ok(f["Ana Lopez"]["venta_ytd"] == 400 and f["Ana Lopez"]["venta_ytd_anterior"] == 0 and f["Ana Lopez"]["var"] is None and f["Ana Lopez"]["metodo_proyeccion"] == "ritmo", "Ana: sin anio anterior no hay variacion y proyecta por ritmo")
            ok(j["total"]["venta_ytd"] == 4150 and j["total"]["venta_ytd_anterior"] == 2600, "totales")
            cat = xlsx([["CODIGO","DESCRIPCION","TIPO","MARCA","DIVISION","GRUPO"],["A1","pieza","REFACCIONES","KOREI","AGRICOLA","G"]])
            await c.post("/api/vt/catalogo/cargar", headers=H, files={"archivo": ("c.xlsx", cat)})
            d = (await c.get("/api/vt/reportes/ytd-detalle?agrupar=marca&corte=2026-03-15", headers=H)).json(); fm = {x["clave"]: x for x in d["filas"]}
            ok(len(fm) == 1 and fm["KOREI"]["v"] == [5000, 3600, 2600, 4150], f"detalle por marca: 2024 completo, 2025 completo, YTD 2025 y YTD 2026 {fm['KOREI']['v'] if 'KOREI' in fm else fm}")
            ok(fm["KOREI"]["total_v"] == 5000 + 3600 + 4150 and fm["KOREI"]["pct"] == 1.0 and fm["KOREI"]["pct_acum"] == 1.0, "total = 2024 + 2025 + YTD 2026; pareto 100 % con una sola marca")
            ok(fm["KOREI"]["inc_completo"] == round(3600/5000 - 1, 4) and fm["KOREI"]["inc_ytd"] == round(4150/2600 - 1, 4), "incrementos anio completo y YTD")
            for dim in ("mes", "codigo", "cliente", "tipo", "division", "grupo"):
                dd = (await c.get(f"/api/vt/reportes/ytd-detalle?agrupar={dim}&corte=2026-03-15", headers=H)).json()
                ok(dd["total"]["v"] == d["total"]["v"] and dd["total"]["u"] == d["total"]["u"], f"todas las vistas suman igual ({dim})")
            dm = (await c.get("/api/vt/reportes/ytd-detalle?agrupar=mes&corte=2026-03-15", headers=H)).json()
            ok([x["clave"] for x in dm["filas"]] == ["01", "02", "03", "06", "12"], f"por mes en orden de calendario {[x['clave'] for x in dm['filas']]}")
            ok((await c.get("/api/vt/reportes/ytd-detalle?agrupar=color", headers=H)).status_code == 400, "dimension invalida se rechaza")
            r2 = (await c.get("/api/vt/reportes/ytd?corte=2026-03-31", headers=H)).json()
            ok({x["vendedor"]: x for x in r2["filas"]}["Edgar Murillo"]["venta_ytd"] == 4200, "corte al fin de mes incluye toda la facturacion del mes")
            ok(LECT["product.product"] <= 2, f"los codigos de producto se leen de Odoo una vez (no una por mes): {LECT['product.product']} lectura(s)")
            antes = dict(LECT)
            await c.get("/api/vt/reportes/ytd?corte=2026-03-20", headers=H); await c.get("/api/vt/reportes/ytd?corte=2026-03-15&notas_credito=false", headers=H)
            ok(LECT == antes, "otra fecha de corte u otro filtro de notas no vuelve a leer Odoo")
            rv = (await c.get("/api/vt/reportes/ytd?corte=2026-03-15", headers=V)).json()
            ok([x["vendedor"] for x in rv["filas"]] == ["Edgar Murillo"], "el vendedor solo ve lo suyo")
            ok(LECT == antes, "el vendedor usa la misma lectura del mes (filtra en memoria)")
            ok((await c.get("/api/vt/reportes/ytd?corte=2999-01-01", headers=H)).status_code == 400, "corte futuro se rechaza")
            ok((await c.get("/api/vt/reportes/ytd?corte=hoy", headers=H)).status_code == 400, "corte mal escrito se rechaza")
asyncio.run(main())
print("\nFALLAS:", fallas or "ninguna")
sys.exit(1 if fallas else 0)
