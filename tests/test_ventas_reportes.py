import os, sys, asyncio, json
os.environ.update(ODOO_URL="http://odoo.test", ODOO_DB="db", ODOO_LOGIN="u", ODOO_API_KEY="k")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import httpx
from sqlalchemy import text
from main import app
from database import engine
import ventas_arnes as arnes
from ventas.services import odoo
from ventas.routers.catalogo import leer_tabla
fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c: fallas.append(m)
dominios, metodos = [], []
# periodo B (nov-26): facturas 1,2 Edgar; 3 Ana; 4 nota de credito de Edgar. Periodo A (nov-25): factura 5 Edgar.
MOVES = {"2026-11": [
    {"id": 1, "invoice_user_id": [10, "Edgar Murillo"], "partner_id": [100, "CLIENTE UNO"], "move_type": "out_invoice"},
    {"id": 2, "invoice_user_id": [10, "Edgar Murillo"], "partner_id": [101, "AGROINDUSTRIAS RAIKER SA"], "move_type": "out_invoice"},
    {"id": 3, "invoice_user_id": [11, "Ana Lopez"], "partner_id": [100, "CLIENTE UNO"], "move_type": "out_invoice"},
    {"id": 4, "invoice_user_id": [10, "Edgar Murillo"], "partner_id": [100, "CLIENTE UNO"], "move_type": "out_refund"}],
    "2025-11": [{"id": 5, "invoice_user_id": [10, "Edgar Murillo"], "partner_id": [102, "CLIENTE DOS"], "move_type": "out_invoice"}]}
LINES = [
    (1, 1, 2, 1000.0), (1, 2, 1, 86.20),      # producto 1 (pieza normal) y 2 (flete FB1)
    (1, 3, 1, 500.0),                          # producto 3 EFCO -> excluido para Edgar
    (2, 1, 10, 9999.0),                        # cliente Raiker -> excluido para todos
    (3, 1, 3, 1500.0), (3, 3, 1, 700.0),       # Ana: EFCO si cuenta
    (4, 1, 1, 400.0),                          # nota de credito
    (5, 1, 4, 2000.0)]
PROD = {1: "A1", 2: "FB1", 3: "EF1"}
def handler(req):
    p = json.loads(req.content)["params"]
    if p["service"] == "common": return httpx.Response(200, json={"result": 7})
    model, method, args, kw = p["args"][3], p["args"][4], p["args"][5], p["args"][6]
    metodos.append(method)
    if model == "account.move" and method == "fields_get": return httpx.Response(200, json={"result": {}})
    if model == "account.move":
        dominios.append(args[0]); d = args[0]
        fd = [c[2] for c in d if c[0] == "invoice_date" and c[1] == ">="]
        tipos = next(c[2] for c in d if c[0] == "move_type"); tipos = tipos if isinstance(tipos, list) else [tipos]
        ven = [c[2] for c in d if c[0] == "invoice_user_id.name"]
        base = MOVES.get(fd[0][:7], []) if fd else [m for v in MOVES.values() for m in v]
        r = [m for m in base if m["move_type"] in tipos and (not ven or m["invoice_user_id"][1] == ven[0])]
        return httpx.Response(200, json={"result": r})
    if model == "account.move.line":
        ids = args[0][0][2]
        return httpx.Response(200, json={"result": [{"move_id": [m, "x"], "product_id": [pr, "p"], "quantity": q, "price_subtotal": s} for m, pr, q, s in LINES if m in ids]})
    if model == "product.product": return httpx.Response(200, json={"result": [{"id": i, "default_code": PROD[i]} for i in args[0]]})
    if model == "res.partner":
        ACT = {100: [11, "Ana Lopez"], 101: [10, "Edgar Murillo"], 102: False}
        return httpx.Response(200, json={"result": [{"id": i, "name": {100: "CLIENTE UNO", 101: "AGROINDUSTRIAS RAIKER SA", 102: "CLIENTE DOS"}[i], "user_id": ACT[i], "category_id": [1] if i in (100, 101) else []} for i in args[0]]})
    if model == "res.partner.category": return httpx.Response(200, json={"result": [{"id": 1, "name": "BAJIO"}]})
    return httpx.Response(200, json={"result": []})
odoo._TRANSPORT = httpx.MockTransport(handler)
import io, openpyxl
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
            V = await arnes.persona(c, A, "edgar", "vendedor_ventas", "Edgar Murillo")
            V = await arnes.tok(c, "t_vt_edgar")
            cat = xlsx([["CODIGO","DESCRIPCION","TIPO","MARCA","DIVISION","GRUPO"],["A1","pieza","REFACCIONES","KOREI","AGRICOLA","G"],["FB1","fleje","OTROS","- Ningún fabricante -","NO APLICA","FLETE"],["EF1","efco","MAQUINARIA","EFCO","CONSTRUCCION","G"]])
            await c.post("/api/vt/catalogo/cargar", headers=A, files={"archivo": ("c.xlsx", cat)})
            await c.post("/api/vt/metas/cargar", headers=A, files={"archivo": ("m.xlsx", xlsx([["VENDEDOR","PERIODO","META"],["Edgar Murillo","2026-11",1200],["Ana Lopez","2026-11",3000]]))})
            for r in ({"vendedor":"*","tipo":"cliente","valor":"Agroindustrias Raiker"},{"vendedor":"Edgar Murillo","tipo":"marca","valor":"EFCO"},{"vendedor":"*","tipo":"codigo","valor":"FB1","efecto":"piezas"}):
                await c.post("/api/vt/reglas", headers=A, json=r)
            r = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&notas_credito=false", headers=A)).json(); f = {x["vendedor"]: x for x in r["filas"]}
            # Edgar: A1 1000 + FB1 86.20 (EFCO y Raiker fuera) = 1086.20; piezas solo A1 = 2
            ok(f["Edgar Murillo"]["venta"] == 1086.2 and f["Edgar Murillo"]["piezas"] == 2, f"Edgar: monto 1086.20 y 2 piezas {f['Edgar Murillo']}")
            ok(f["Edgar Murillo"]["monto_marcado"] == 86.2 and f["Edgar Murillo"]["cumplimiento_sin_marcado"] == round(1000/1200, 4), "flete cuenta monto pero no piezas; cumplimiento sin flete")
            ok(f["Ana Lopez"]["venta"] == 2200 + 0 and f["Ana Lopez"]["cumplimiento"] == round(2200/3000, 4), "Ana: EFCO si cuenta (regla era solo de Edgar)")
            ok(r["excluido"].get("marca=EFCO", {}).get("monto") == 500.0 and r["excluido"].get("cliente=Agroindustrias Raiker", {}).get("monto") == 9999.0, "resumen de lo excluido")
            r_n = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&notas_credito=true", headers=A)).json(); fn = {x["vendedor"]: x for x in r_n["filas"]}
            ok(fn["Edgar Murillo"]["venta"] == round(1086.2 - 400, 2) and f["Edgar Murillo"]["venta"] == 1086.2, "notas_credito=true resta la nota (686.20) y false no la resta (1086.20) con una sola lectura del mes")
            n_mov = len([d for d in dominios if ["invoice_date", ">=", "2026-11-01"] in d])
            ok(n_mov == 1, f"el mes se lee de Odoo una sola vez aunque cambie el filtro de notas ({n_mov})")
            ok(all(["state", "=", "posted"] in d and ["invoice_date", ">=", "2026-11-01"] in d or ["invoice_date", ">=", "2025-11-01"] in d for d in dominios), "solo publicadas y por fecha de factura")
            r = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&notas_credito=true", headers=A)).json(); f = {x["vendedor"]: x for x in r["filas"]}
            ok(f["Edgar Murillo"]["venta"] == 686.2, f"con notas de credito resta 400 -> 686.20 ({f['Edgar Murillo']['venta']})")
            r = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11", headers=V)).json()
            ok(len(r["filas"]) == 1 and r["filas"][0]["vendedor"] == "Edgar Murillo", "vendedor solo ve lo suyo")
            r = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&vendedor=Ana%20Lopez", headers=V)).json()
            ok(r["filas"][0]["vendedor"] == "Edgar Murillo", "vendedor no puede pedir a otro")
            ok((await c.get("/api/vt/reportes/cumplimiento?periodo=2026-13", headers=A)).status_code == 400, "periodo invalido")
            z = (await c.get("/api/vt/reportes/clientes-zona?periodo_a=2025-11&periodo_b=2026-11&vendedor=Edgar%20Murillo", headers=A)).json()
            fz = {x["cliente"]: x for x in z["filas"]}
            ok(fz["CLIENTE UNO"]["zona"] == "BAJIO" and fz["CLIENTE UNO"]["estado"] == "Nuevo", "cliente nuevo en zona BAJIO")
            ok(fz["CLIENTE DOS"]["zona"] == "SIN ETIQUETA" and fz["CLIENTE DOS"]["estado"] == "Sin compra", "sin compra y sin etiqueta")
            ok("AGROINDUSTRIAS RAIKER SA" not in fz and z["resumen"]["nuevos"] == 1 and z["resumen"]["sin_compra"] == 1, "Raiker fuera y resumen correcto")
            cg = (await c.get("/api/vt/reportes/categorias?periodo_a=2025-11&periodo_b=2026-11&vendedor=Edgar%20Murillo&notas_credito=false", headers=A)).json()
            cu = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&vendedor=Edgar%20Murillo&notas_credito=false", headers=A)).json()
            ve = cu["filas"][0]["venta"]
            ok(abs(cg["total"]["monto_b"] - ve) < 0.01, f"categorias: total {cg['total']['monto_b']} = cumplimiento {ve}")
            ok(abs(sum(r["monto_b"] for r in cg["grupos"]) - ve) < 0.01 and abs(sum(r["monto_b"] for r in cg["marcas"]) - ve) < 0.01, "grupos y marcas suman lo mismo")
            ok(all(r["estado"] in ("Nuevo", "Sin compra", "Compra en ambos", "Sin movimiento") for r in cg["divisiones"]) and len(cg["divisiones"]) > 0, "divisiones con estado")
            yn = (await c.get("/api/vt/reportes/ya-no-asignados?periodo_a=2025-11&periodo_b=2026-11&vendedor=Edgar%20Murillo&notas_credito=false", headers=A)).json()
            fy = {x["cliente"]: x for x in yn["filas"]}
            ok(set(fy) == {"CLIENTE UNO", "CLIENTE DOS"}, f"ya no asignados: {sorted(fy)} (Raiker fuera por regla, ninguna fila de Edgar actual)")
            ok(fy["CLIENTE UNO"]["vendedor_actual"] == "Ana Lopez" and fy["CLIENTE UNO"]["monto_b"] == 1000 + 86.2 + 2200 and "Ana Lopez" in fy["CLIENTE UNO"]["vendio_b"] and "Edgar Murillo" in fy["CLIENTE UNO"]["vendio_b"], f"cliente uno suma todos los vendedores {fy['CLIENTE UNO']}")
            ok(fy["CLIENTE DOS"]["vendedor_actual"] == "SIN VENDEDOR" and fy["CLIENTE DOS"]["estado"] == "Sin compra", "cliente sin vendedor hoy")
            yv = (await c.get("/api/vt/reportes/ya-no-asignados?periodo_a=2025-11&periodo_b=2026-11", headers=V)).json()
            ok(yv["vendedor"] == "Edgar Murillo" and len(yv["filas"]) == 2, "vendedor ve solo sus ya no asignados")
            # una regla nueva se nota de inmediato aunque catalogo y reglas esten en cache
            await c.post("/api/vt/reglas", headers=A, json={"vendedor": "Ana Lopez", "tipo": "marca", "valor": "EFCO"})
            r2 = (await c.get("/api/vt/reportes/cumplimiento?periodo=2026-11&notas_credito=false", headers=A)).json(); f2 = {x["vendedor"]: x for x in r2["filas"]}
            ok(f2["Ana Lopez"]["venta"] == 1500.0, f"regla nueva aplica al instante (cache de reglas invalidada): Ana {f2['Ana Lopez']['venta']}")
            ok(set(metodos) <= {"search_read", "read", "fields_get"}, f"Odoo: solo lectura ({set(metodos)})")
    print("FALLAS:", fallas or "ninguna")
asyncio.run(main())
