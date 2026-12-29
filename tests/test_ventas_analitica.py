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
            r = (await c.get("/api/vt/analitica/monitoreo?periodo=2026-11", headers=A)).json()
            k = r["kpis"]
            ok(len(r["serie"]) == 7 and r["serie"][-1]["periodo"] == "2026-11", "serie de 7 meses termina en el periodo")
            ok(k["monto"] == 200000 + 25000 + 20000 - 30000, f"venta del periodo neta de notas ({k['monto']})")
            ok([x["cliente"] for x in r["perdidos"]] == ["CLIENTE P"] and r["perdidos"][0]["ultima_compra"] == "2026-08" and r["perdidos"][0]["meses_sin_compra"] == 3, f"perdido: solo P, ultima compra ago ({r['perdidos']})")
            ok([x["cliente"] for x in r["nuevos"]] == ["CLIENTE N"], "nuevo: N")
            ok([x["cliente"] for x in r["reactivados"]] == ["CLIENTE R"], "reactivado: R")
            tipos = {a["tipo"] for a in r["anomalias"]}
            ok({"venta_vendedor", "cliente_pico", "notas_credito"} <= tipos, f"anomalias detectadas {sorted(tipos)}")
            ok(r["anomalias"][0]["severidad"] == "alta", "ordenadas por severidad")
            n1 = len(consultas)
            await c.get("/api/vt/analitica/monitoreo?periodo=2026-11", headers=A)
            ok(len(consultas) == n1, f"segunda consulta usa cache (sin nuevas llamadas a Odoo: {len(consultas) - n1})")
            ok((await c.delete("/api/vt/analitica/cache", headers=A)).json()["entradas_borradas"] > 0, "cache se puede limpiar")
            f = (await c.get("/api/vt/analitica/flujo?periodo=2026-11&notas_credito=false", headers=A)).json()
            ids = {n["id"]: n for n in f["nodos"]}
            tot_v_div = sum(l["valor"] for l in f["enlaces"] if ids[l["source"]]["col"] == 0)
            tot_div_m = sum(l["valor"] for l in f["enlaces"] if ids[l["source"]]["col"] == 1)
            ok(abs(tot_v_div - 245000) < 0.01 and abs(tot_div_m - 245000) < 0.01 and f["total"] == 245000, f"sankey: flujos cuadran ({tot_v_div}, {tot_div_m})")
            ok({n["nombre"] for n in f["nodos"] if n["col"] == 2} == {"KOREI", "HYUNDAI"} and {n["nombre"] for n in f["nodos"] if n["col"] == 0} == {"Edgar Murillo"}, "sankey: nodos por columna")
            # vendedor solo ve lo suyo
            V = await arnes.persona(c, A, "edgar", "vendedor_ventas", "Edgar Murillo")
            V = await arnes.tok(c, "t_vt_edgar")
            rv = (await c.get("/api/vt/analitica/monitoreo?periodo=2026-11&vendedor=Otro", headers=V)).json()
            ok(rv["vendedor"] == "Edgar Murillo", "vendedor no puede consultar a otro")
            ok((await c.delete("/api/vt/analitica/cache", headers=V)).status_code == 403, "vendedor no limpia cache")
            ok((await c.get("/api/vt/analitica/monitoreo?periodo=2026-13", headers=A)).status_code == 400, "periodo invalido")
    print("FALLAS:", fallas or "ninguna")
asyncio.run(main())
