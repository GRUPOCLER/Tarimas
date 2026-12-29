import os, sys, asyncio, json
os.environ.update(ODOO_URL="http://odoo.test", ODOO_DB="db", ODOO_LOGIN="u", ODOO_API_KEY="k")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import httpx, io, openpyxl, datetime
from sqlalchemy import text
from main import app
from database import engine
import ventas_arnes as arnes
from ventas.services import odoo, ventas
fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c: fallas.append(m)
def handler(req):
    p = json.loads(req.content)["params"]
    if p["service"] == "common": return httpx.Response(200, json={"result": 7})
    model, method, args = p["args"][3], p["args"][4], p["args"][5]
    if model == "account.move" and method == "fields_get": return httpx.Response(200, json={"result": {"move_type": {}}})
    if model == "account.move":
        d = args[0]; per = next(c[2] for c in d if c[0] == "invoice_date" and c[1] == ">=")[:7]
        return httpx.Response(200, json={"result": [{"id": 1, "invoice_user_id": [9, "Edgar Murillo"], "partner_id": [100, "CLIENTE ODOO"], "move_type": "out_invoice"}] if per == "2026-11" else []})
    if model == "account.move.line": return httpx.Response(200, json={"result": [{"move_id": [1, "x"], "product_id": [1, "p"], "quantity": 1, "price_subtotal": 1000}]})
    if model == "product.product": return httpx.Response(200, json={"result": [{"id": i, "default_code": "A1"} for i in args[0]]})
    if model == "res.partner" and method == "search_read":
        return httpx.Response(200, json={"result": [{"id": 1, "name": "Cliente Ext 1 S.A. de C.V.", "user_id": [9, "Edgar Murillo"]}, {"id": 2, "name": "AGROINDUSTRIA RAIKER", "user_id": [10, "Luis Prado"]}, {"id": 3, "name": "Otro cliente", "user_id": [11, "Nadie"]}]})
    if model == "res.partner": return httpx.Response(200, json={"result": [{"id": i, "category_id": []} for i in args[0]]})
    return httpx.Response(200, json={"result": []})
odoo._TRANSPORT = httpx.MockTransport(handler)
def xlsx(filas):
    wb = openpyxl.Workbook(); ws = wb.active
    for f in filas: ws.append(f)
    b = io.BytesIO(); wb.save(b); return b.getvalue()
H = ["#", "SOCIEDAD", "COD_FACT", "COD_CLIENTE", "NOMBRE DE CLIENTE", "FECHA DE FACTURA", "COD_ARTICULO", "DESCRIPCION", "CANTIDAD", "TOTAL COSTO", "PRECIO TOTAL DE ARTICULO", "NOM_EMPLEADO", "FABRICANTE", "GRUPO", "Tipo Cliente", "Estado", "Ciudad"]
D = datetime.datetime
ROWS = [H,
  [1, "korei", 1, "C1", "CLIENTE EXT 1", D(2026, 11, 3), "X1", "d", 2, 100, 500, "Edgar Martin Murillo Ortiz", "HYUNDAI", "Ref. p/Motores", "CLIENTES NACIONALES", "JAL", "GDL"],
  [2, "korei", 2, "C2", "AGROINDUSTRIAS RAIKER", D(2026, 11, 4), "X2", "d", 10, 50, 200, "Intercompañías", "RAIKER", "Ref", "INTERCOMPAÑIAS", "MEX", "TLA"],
  [3, "tdk", 3, "C3", "CLIENTE EXT 3", D(2026, 11, 5), "X3", "d", 1, 900, 1500, "Energia y Potencia", "TDK", "Generador de luz", "CLIENTES NACIONALES", "NL", "MTY"],
  [4, "korei", 4, "C1", "CLIENTE EXT 1", D(2026, 11, 6), "X1", "d", -1, -50, -100, "Edgar Martin Murillo Ortiz", "HYUNDAI", "Ref. p/Motores", "CLIENTES NACIONALES", "JAL", "GDL"]]
async def main():
    await arnes.limpiar()
    async with engine.begin() as c:
        pass
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
            A = await arnes.tok(c, "t_vt_adm")
            bad = await c.post("/api/vt/importar/ventas", headers=A, files={"archivo": ("v.xlsx", xlsx([["SOCIEDAD", "COD_FACT"], ["korei", 1]]))})
            ok(bad.status_code == 400 and "Faltan columnas" in bad.text, "rechaza archivo sin columnas requeridas")
            r = await c.post("/api/vt/importar/ventas", headers=A, files={"archivo": ("v.xlsx", xlsx(ROWS))}); j = r.json()
            ok(r.status_code == 200 and j["lineas"] == 4 and j["monto"] == 2100, f"carga 4 lineas, monto 2100 ({j.get('lineas')}, {j.get('monto')})")
            ok({p["origen"] for p in j["pendientes"]} == {"Edgar Martin Murillo Ortiz", "Intercompañías", "Energia y Potencia"}, "pendientes: vendedores sin equivalencia")
            r2 = await c.post("/api/vt/importar/ventas", headers=A, files={"archivo": ("v.xlsx", xlsx(ROWS))}); j2 = r2.json()
            ok(j2["reemplazadas"] == 4, "resubir el mismo archivo reemplaza y no duplica")
            res = (await c.get("/api/vt/importar/resumen", headers=A)).json()
            ok(sum(x["lineas"] for x in res["cargas"]) == 4 and {x["sociedad"] for x in res["cargas"]} == {"korei", "tdk"}, "resumen por sociedad y mes")
            # sin equivalencias: todo SIN ASIGNAR, intercompania fuera
            cu = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=A)).json()
            v = {f["vendedor"]: f["venta"] for f in cu["filas"]}
            ok(v.get("Edgar Murillo") == 1000 and v.get("SIN ASIGNAR") == 400 + 1500 - 0 + 0 - 0 or v.get("SIN ASIGNAR") == 1900, f"sin equivalencias: Odoo 1000 y SIN ASIGNAR 1900 sin interco ({v})")
            ci = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&interco=1", headers=A)).json()
            vi = {f["vendedor"]: f["venta"] for f in ci["filas"]}
            ok(sum(vi.values()) == 1000 + 2100 and sum(v.values()) == 1000 + 1900, f"interruptor interco suma 200 mas ({sum(v.values())} -> {sum(vi.values())})")
            # equivalencias
            for o, ve, eq in (("Edgar Martin Murillo Ortiz", "Edgar Murillo", "Equipo Norte"), ("Energia y Potencia", "Energia y Potencia", "Canal Potencia"), ("Intercompañías", "Intercompañías", "Interno")):
                await c.put("/api/vt/importar/vendedores", headers=A, json={"origen": o, "vendedor": ve, "equipo": eq})
            e = (await c.get("/api/vt/importar/vendedores", headers=A)).json()
            ok(len(e["equivalencias"]) == 3 and e["pendientes"] == [], "equivalencias guardadas, sin pendientes")
            cu = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=A)).json()
            v = {f["vendedor"]: f["venta"] for f in cu["filas"]}
            ok(v == {"Edgar Murillo": 1000 + 500 - 100, "Energia y Potencia": 1500}, f"Edgar suma Odoo + otro ERP (nota de credito resta): {v}")
            eqs = {x["equipo"] for x in cu["equipos"]}
            ok("Equipo Norte" in eqs and "Canal Potencia" in eqs, f"equipos desde equivalencias {sorted(eqs)}")
            ca = (await c.get("/api/vt/reportes/categorias?periodo_a=2026-10&periodo_b=2026-11&interco=1", headers=A)).json()
            ok(any(m["nombre"] in ("HYUNDAI", "TDK") for m in ca["marcas"]), "marca del otro ERP se usa cuando el catalogo no la tiene")
            sn = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&notas_credito=false", headers=A)).json()
            ok({f["vendedor"]: f["venta"] for f in sn["filas"]}["Edgar Murillo"] == 1500, "sin restar notas de credito: no resta la linea negativa")
            # ---- cartera de clientes
            cl = (await c.get("/api/vt/importar/clientes", headers=A)).json()
            ok(cl["total"] == 3 and cl["sin_asignar"] == 3, f"cartera: 3 clientes sin asignar ({cl['total']}, {cl['sin_asignar']})")
            pl = await c.get("/api/vt/importar/ventas/plantilla", headers=A)
            wbp = openpyxl.load_workbook(io.BytesIO(pl.content)); ok(pl.status_code == 200 and [x.value for x in wbp["Ventas"][1]][:3] == ["SOCIEDAD", "COD_FACT", "COD_CLIENTE"], "plantilla de ventas descargable")
            ok((await c.post("/api/vt/importar/ventas", headers=A, files={"archivo": ("p.xlsx", pl.content)})).status_code == 400, "la plantilla vacia no se puede cargar (no mete datos de ejemplo)")
            pc = await c.get("/api/vt/importar/clientes/plantilla", headers=A); wbc = openpyxl.load_workbook(io.BytesIO(pc.content))
            ok(pc.status_code == 200 and wbc["Clientes"].max_row == 4, f"plantilla de clientes con 3 clientes (filas con encabezado: {wbc['Clientes'].max_row})")
            sg = (await c.post("/api/vt/importar/clientes/sugerir", headers=A)).json()
            tipos = {x["cliente"]: (x["tipo"], x["vendedor"]) for x in sg["sugerencias"]}
            ok(tipos.get("CLIENTE EXT 1") == ("exacta", "Edgar Murillo") and tipos.get("AGROINDUSTRIAS RAIKER", ("", ""))[0] == "parecida" and "CLIENTE EXT 3" not in tipos and sg["sin_coincidencia"] == 1, f"sugerencias desde Odoo: {tipos}, sin coincidencia {sg['sin_coincidencia']}")
            ap = await c.put("/api/vt/importar/clientes/lote", headers=A, json={"items": [{"cliente": "CLIENTE EXT 3", "vendedor": "Ana Lopez", "equipo": "", "origen": "odoo"}]})
            cu = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=A)).json(); v = {f["vendedor"]: f["venta"] for f in cu["filas"]}
            ok(ap.json()["guardados"] == 1 and v == {"Edgar Murillo": 1400, "Ana Lopez": 1500}, f"la cartera manda sobre el vendedor del archivo: {v}")
            fx = xlsx([["CLIENTE", "VENDEDOR", "EQUIPO"], ["cliente ext 1", "Luis Prado", "Equipo Sur"], ["No existe SA", "Alguien", ""], ["CLIENTE EXT 3", "", ""]])
            rc = (await c.post("/api/vt/importar/clientes/cargar", headers=A, files={"archivo": ("c.xlsx", fx)})).json()
            cu = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=A)).json(); v = {f["vendedor"]: f["venta"] for f in cu["filas"]}
            ok(rc["guardados"] == 2 and rc["no_estan_en_ventas"] == ["No existe SA"] and v.get("Luis Prado") == 400 and "Equipo Sur" in {x["equipo"] for x in cu["equipos"]}, f"cartera por archivo (mayusculas/minusculas no importan; fila sin vendedor no cambia nada): {v}")
            ok(v.get("Ana Lopez") == 1500, "fila con VENDEDOR vacio no borra la asignacion existente")
            await c.put("/api/vt/importar/clientes", headers=A, json={"cliente": "Cliente Ext 1", "vendedor": ""})
            cu = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=A)).json(); v = {f["vendedor"]: f["venta"] for f in cu["filas"]}
            ok(v.get("Edgar Murillo") == 1400, f"quitar la asignacion regresa al vendedor del archivo: {v}")
            vend = (await arnes.persona(c, A, "ed", "vendedor_ventas", "Edgar Murillo"))
            V = await arnes.tok(c, "t_vt_ed")
            rv = await c.post("/api/vt/importar/ventas", headers=V, files={"archivo": ("v.xlsx", xlsx(ROWS))})
            ok(rv.status_code in (401, 403), "un vendedor no puede cargar")
            cv = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=V)).json()
            ok([f["vendedor"] for f in cv["filas"]] == ["Edgar Murillo"] and cv["filas"][0]["venta"] == 1400, "vendedor ve lo suyo incluyendo lo importado")
            d = (await c.delete("/api/vt/importar/ventas?sociedad=tdk&periodo=2026-11", headers=A)).json()
            ok(d["borradas"] == 1, "borrar una carga por sociedad y mes")
    print("FALLAS:", fallas or "ninguna")
asyncio.run(main())
