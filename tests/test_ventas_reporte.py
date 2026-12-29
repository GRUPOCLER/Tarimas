import os, sys, asyncio, json
os.environ.update(ODOO_URL="http://odoo.test", ODOO_DB="db", ODOO_LOGIN="u", ODOO_API_KEY="k")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import httpx
from sqlalchemy import text
from main import app
from database import engine
import ventas_arnes as arnes
from ventas.services import odoo, ventas
import io, openpyxl
fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c: fallas.append(m)
# (cliente_id, nombre, {mes: monto}); todo de Edgar, producto A1 (AGRICOLA/KOREI) o B1 (BOMBEO/HYUNDAI)
CLI = [(200, "CLIENTE P", {5: 30000, 6: 30000, 7: 30000, 8: 30000}),
       (201, "CLIENTE Q", {5: 40000, 6: 40000, 7: 40000, 8: 40000, 9: 40000, 10: 40000, 11: 200000}),
       (202, "CLIENTE N", {11: 25000}), (203, "CLIENTE R", {8: 20000, 11: 20000})]
MOVES, LINES, n = {}, [], 0
for cid, nom, mm in CLI:
    for mes, monto in mm.items():
        n += 1; per = f"2026-{mes:02d}"
        MOVES.setdefault(per, []).append({"id": n, "invoice_user_id": [10, "Edgar Murillo"], "partner_id": [cid, nom], "move_type": "out_invoice"})
        LINES.append((n, 1 if cid != 202 else 2, 1, monto))
n += 1   # nota de credito de Q en noviembre
MOVES["2026-11"].append({"id": n, "invoice_user_id": [10, "Edgar Murillo"], "partner_id": [201, "CLIENTE Q"], "move_type": "out_refund"}); LINES.append((n, 1, 1, 30000))
consultas = []
def handler(req):
    p = json.loads(req.content)["params"]
    if p["service"] == "common": return httpx.Response(200, json={"result": 7})
    model, method, args = p["args"][3], p["args"][4], p["args"][5]
    if model == "account.move":
        d = args[0]; consultas.append(d)
        desde = next(c[2] for c in d if c[0] == "invoice_date" and c[1] == ">=")[:7]
        tipos = next(c[2] for c in d if c[0] == "move_type")
        return httpx.Response(200, json={"result": [m for m in MOVES.get(desde, []) if m["move_type"] in tipos]})
    if model == "account.move.line":
        ids = args[0][0][2]
        return httpx.Response(200, json={"result": [{"move_id": [m, "x"], "product_id": [pr, "p"], "quantity": q, "price_subtotal": s} for m, pr, q, s in LINES if m in ids]})
    if model == "product.product": return httpx.Response(200, json={"result": [{"id": i, "default_code": {1: "A1", 2: "B1"}[i]} for i in args[0]]})
    if model == "res.partner": return httpx.Response(200, json={"result": [{"id": i, "category_id": [1]} for i in args[0]]})
    if model == "res.partner.category": return httpx.Response(200, json={"result": [{"id": 1, "name": "BAJIO"}]})
    return httpx.Response(200, json={"result": []})
odoo._TRANSPORT = httpx.MockTransport(handler)
def xlsx(filas):
    wb = openpyxl.Workbook(); ws = wb.active
    for f in filas: ws.append(f)
    b = io.BytesIO(); wb.save(b); return b.getvalue()
async def main():
    await arnes.limpiar()
    async with engine.begin() as c:
        pass
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
            A = await arnes.tok(c, "t_vt_adm")
            await c.post("/api/vt/catalogo/cargar", headers=A, files={"archivo": ("c.xlsx", xlsx([["CODIGO","DESCRIPCION","TIPO","MARCA","DIVISION","GRUPO"],["A1","a","X","KOREI","AGRICOLA","ASPERSORAS"],["B1","b","X","HYUNDAI","BOMBEO","MOTOBOMBAS"]]))})
            await c.post("/api/vt/metas/cargar", headers=A, files={"archivo": ("m.xlsx", xlsx([["VENDEDOR","PERIODO","META"],["Edgar Murillo","2026-10",100000],["Edgar Murillo","2026-11",150000]]))})
            q = "/api/vt/analitica/reporte?periodos=2026-10,2026-11&comparar=anterior,anio"
            r = (await c.get(q + "&audiencia=dg", headers=A)).json()
            k = {x["clave"]: x for x in r["kpis"]}
            ok(k["venta"]["valor"] == 255000, f"venta del conjunto oct+nov = {k['venta']['valor']}")
            ok(abs(k["venta"]["deltas"]["anterior"] - (255000 / 130000 - 1)) < 1e-3, f"variacion contra periodo anterior (ago+sep) {k['venta']['deltas']['anterior']}")
            ok(k["venta"]["deltas"]["anio"] is None, "sin datos del anio anterior: variacion vacia, no error")
            ok(abs(k["meta"]["valor"] - 255000 / 250000) < 1e-3, f"cumplimiento con meta de 2 meses {k['meta']['valor']}")
            ok(r["comparaciones"][0]["etiqueta"] == "ago a sep 2026" and r["etiqueta"] == "oct a nov 2026", f"etiquetas {r['etiqueta']} / {r['comparaciones'][0]['etiqueta']}")
            ok(r["titular"].startswith("Crecimos 96%"), f"titular con la conclusion primero: {r['titular']}")
            ok([m["id"] for m in r["mensajes"]][:3] == ["causa", "riesgo", "decision"], "DG: causa, riesgo, decision")
            ok(any("CLIENTE P" in a["que"] or "1 clientes" in a["que"] or "recuperación" in a["que"] for a in r["acciones"]), f"DG: accion de recuperacion {r['acciones']}")
            ok([x["cliente"] for x in r["tablas"]["perdidos"]] == ["CLIENTE P"] and [x["cliente"] for x in r["tablas"]["nuevos"]] == ["CLIENTE N"], "perdidos y nuevos contra el periodo anterior")
            ok(r["tablas"]["suben"][0]["cliente"] == "CLIENTE Q" and r["tablas"]["suben"][0]["delta"] == 130000, "cliente que mas crecio")
            pu = r["puente"]
            ok(pu["base"] == 130000 and pu["final"] == 255000 and abs(sum(p["delta"] for p in pu["pasos"]) - 125000) < 0.01, f"el puente cuadra: base+deltas=final ({pu['base']} + {sum(p['delta'] for p in pu['pasos'])})")
            ok([s["periodo"] for s in r["serie"]] == ["2026-10", "2026-11"] and r["serie"][1]["anterior"] == 40000 and r["serie"][1]["monto"] == 215000, "serie mensual alineada (nov vs sep)")
            dc = (await c.get(q + "&audiencia=dc", headers=A)).json()
            ok("su meta" in dc["titular"] and dc["mensajes"][0]["id"] == "equipos", f"DC: titular de cumplimiento ({dc['titular']})")
            ok(any(a["que"].startswith("Reactivar") for a in dc["acciones"]), "DC: acciones por vendedor")
            v = (await c.get(q + "&audiencia=vend&vendedor=Edgar%20Murillo", headers=A)).json()
            ok(v["titular"].startswith("Llevas") and "meta" in v["titular"], f"vendedor: titular personal ({v['titular']})")
            ok(any(m["id"] == "llamar" for m in v["mensajes"]) and v["puente"]["dimension"] == "cliente", "vendedor: a quien llamar y puente por cliente")
            solo = (await c.get("/api/vt/analitica/reporte?periodos=2026-11&comparar=anio", headers=A)).json()
            ok(solo["comparaciones"][0]["clave"] == "anio" and solo["serie"][0]["anio"] == 0, "solo comparacion contra anio anterior")
            sin = (await c.get("/api/vt/analitica/reporte?periodos=2026-11&comparar=", headers=A)).json()
            ok(sin["comparaciones"] == [] and sin["puente"] is None and sin["titular"].startswith("Vendimos"), "sin comparacion: titular sin variacion")
            sueltos = (await c.get("/api/vt/analitica/reporte?periodos=2026-05,2026-08,2026-11&comparar=anterior", headers=A)).json()
            ok(sueltos["etiqueta"] == "may 26, ago 26, nov 26" and sueltos["comparaciones"][0]["etiqueta"] == "oct 25, ene 26, abr 26", f"meses sueltos: {sueltos['etiqueta']} vs {sueltos['comparaciones'][0]['etiqueta']}")
            ok((await c.get("/api/vt/analitica/reporte?periodos=2026-13", headers=A)).status_code == 400, "periodo invalido")
            ok((await c.get("/api/vt/analitica/reporte?periodos=" + ",".join(f"2025-{m:02d}" for m in range(1, 13)) + ",2026-01", headers=A)).status_code == 400, "maximo 12 meses")
            ok((await c.get(q + "&audiencia=vend", headers=A)).status_code == 400, "reporte de vendedor exige elegir vendedor")
            V = await arnes.persona(c, A, "edgar", "vendedor_ventas", "Edgar Murillo")
            V = await arnes.tok(c, "t_vt_edgar")
            rv = (await c.get(q + "&audiencia=dg&vendedor=Otro", headers=V)).json()
            ok(rv["audiencia"] == "vend" and rv["alcance"] == "Edgar Murillo", "un vendedor siempre recibe su propio reporte")
    print("FALLAS:", fallas or "ninguna")
asyncio.run(main())
