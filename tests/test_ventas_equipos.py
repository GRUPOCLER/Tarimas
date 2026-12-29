import os, sys, asyncio, json
os.environ.update(ODOO_URL="http://odoo.test", ODOO_DB="db", ODOO_LOGIN="u", ODOO_API_KEY="k")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import httpx, io, openpyxl
from sqlalchemy import text
from main import app
from database import engine
import ventas_arnes as arnes
from ventas.services import odoo, ventas
fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c: fallas.append(m)
TEAM = {"fields": True}
# Edgar y Luis -> Equipo Norte; Ana -> Equipo Centro. Edgar tambien vende una factura con Equipo Centro.
MOVES = [(1, 10, "Edgar Murillo", 100, "CLIENTE A", [1, "Equipo Norte"]), (2, 12, "Luis Prado", 101, "CLIENTE B", [1, "Equipo Norte"]),
         (3, 11, "Ana Lopez", 102, "CLIENTE C", [2, "Equipo Centro"]), (4, 10, "Edgar Murillo", 102, "CLIENTE C", [2, "Equipo Centro"])]
MONTO = {1: 1000, 2: 2000, 3: 4000, 4: 500}
def handler(req):
    p = json.loads(req.content)["params"]
    if p["service"] == "common": return httpx.Response(200, json={"result": 7})
    model, method, args = p["args"][3], p["args"][4], p["args"][5]
    if model == "account.move" and method == "fields_get":
        return httpx.Response(200, json={"result": {"team_id": {"string": "Equipo"}, "move_type": {}} if TEAM["fields"] else {"move_type": {}}})
    if model == "account.move":
        d = args[0]
        ven = [c[2] for c in d if c[0] == "invoice_user_id.name"]
        per = next(c[2] for c in d if c[0] == "invoice_date" and c[1] == ">=")[:7]
        r = []
        if per == "2026-11":
            for i, uid, un, cid, cn, tm in MOVES:
                if ven and ven[0] != un: continue
                m = {"id": i, "invoice_user_id": [uid, un], "partner_id": [cid, cn], "move_type": "out_invoice"}
                if TEAM["fields"]: m["team_id"] = tm
                r.append(m)
        return httpx.Response(200, json={"result": r})
    if model == "account.move.line":
        ids = args[0][0][2]
        return httpx.Response(200, json={"result": [{"move_id": [i, "x"], "product_id": [1, "p"], "quantity": 1, "price_subtotal": MONTO[i]} for i in ids]})
    if model == "product.product": return httpx.Response(200, json={"result": [{"id": i, "default_code": "A1"} for i in args[0]]})
    if model == "res.partner": return httpx.Response(200, json={"result": [{"id": i, "category_id": []} for i in args[0]]})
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
            await c.post("/api/vt/catalogo/cargar", headers=A, files={"archivo": ("c.xlsx", xlsx([["CODIGO","DESCRIPCION","TIPO","MARCA","DIVISION","GRUPO"],["A1","a","X","KOREI","AGRICOLA","G"]]))})
            await c.post("/api/vt/metas/cargar", headers=A, files={"archivo": ("m.xlsx", xlsx([["VENDEDOR","PERIODO","META"],["Edgar Murillo","2026-11",2000],["Luis Prado","2026-11",3000],["Ana Lopez","2026-11",5000]]))})
            r = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=A)).json()
            eq = {e["equipo"]: e for e in r["equipos"]}
            ok(set(eq) == {"Equipo Norte", "Equipo Centro"}, f"equipos en cumplimiento {sorted(eq)}")
            ok(eq["Equipo Norte"]["venta"] == 3000 and eq["Equipo Centro"]["venta"] == 4500, "venta por equipo: la factura de Edgar con Centro cuenta en Centro")
            ok(eq["Equipo Norte"]["meta"] == 5000 and eq["Equipo Centro"]["meta"] == 5000, f"meta del equipo = suma de metas de sus vendedores ({eq['Equipo Norte']['meta']}, {eq['Equipo Centro']['meta']})")
            ok({f["vendedor"] for f in eq["Equipo Norte"]["vendedores"]} == {"Edgar Murillo", "Luis Prado"}, "vendedores dentro del equipo (equipo principal)")
            ok(abs(sum(e["venta"] for e in r["equipos"]) - sum(f["venta"] for f in r["filas"])) < 0.01, "equipos y vendedores suman lo mismo")
            rn = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&equipo=Equipo%20Norte", headers=A)).json()
            ok(sorted(f["vendedor"] for f in rn["filas"]) == ["Edgar Murillo", "Luis Prado"] and sum(f["venta"] for f in rn["filas"]) == 3000, f"filtro por equipo ({[ (f['vendedor'], f['venta']) for f in rn['filas']]})")
            fl = (await c.get("/api/vt/reportes/filtros", headers=A)).json()
            ok([v["nombre"] for v in fl["vendedores"]] == ["Ana Lopez", "Edgar Murillo", "Luis Prado"] and fl["equipos"] == ["Equipo Centro", "Equipo Norte"], f"lista de filtros {fl['equipos']}")
            ok({v["nombre"]: v["equipo"] for v in fl["vendedores"]}["Edgar Murillo"] == "Equipo Norte", "equipo principal de Edgar = Norte (mas monto)")
            fe = (await c.get("/api/vt/analitica/flujo?periodo=2026-11&agrupar=equipo", headers=A)).json()
            ok(fe["columnas"][0] == "Equipo" and {n["nombre"] for n in fe["nodos"] if n["col"] == 0} == {"Equipo Norte", "Equipo Centro"} and fe["total"] == 7500, "sankey agrupado por equipo")
            mo = (await c.get("/api/vt/analitica/monitoreo?periodo=2026-11&equipo=Equipo%20Centro", headers=A)).json()
            ok(mo["kpis"]["monto"] == 4500, f"monitoreo filtrado por equipo ({mo['kpis']['monto']})")
            # Sin el campo team_id en Odoo todo cae en SIN EQUIPO y nada se rompe
            TEAM["fields"] = False; ventas._TIENE_EQUIPO.clear(); ventas.limpiar_cache()
            r2 = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=A)).json()
            ok([e["equipo"] for e in r2["equipos"]] == ["SIN EQUIPO"] and r2["equipos"][0]["venta"] == 7500, "sin campo de equipo en Odoo: todo en SIN EQUIPO")
            # vendedor: no puede ver otro equipo ni otro vendedor
            V = await arnes.persona(c, A, "ana", "vendedor_ventas", "Ana Lopez")
            V = await arnes.tok(c, "t_vt_ana")
            flv = (await c.get("/api/vt/reportes/filtros", headers=V)).json()
            ok(flv["vendedores"] == [{"nombre": "Ana Lopez", "equipo": ""}] and flv["equipos"] == [], "vendedor solo ve su propio nombre en filtros")
    print("FALLAS:", fallas or "ninguna")
asyncio.run(main())
