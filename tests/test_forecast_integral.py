"""Prueba de punta a punta con SQLite, Odoo simulado y API de Claude simulada.
Correr:  pip install -r requirements.txt -r requirements-dev.txt && python tests/test_forecast_integral.py"""
import os, sys, json, asyncio, io
from datetime import date
BD = "/tmp/forecast_prueba.db"
if os.path.exists(BD):
    os.remove(BD)
os.environ.update(ACTUALIZACION_AUTOMATICA="0", DATABASE_URL=f"sqlite+aiosqlite:///{BD}", JWT_SECRET="x" * 32, ADMIN_USUARIOS="admin", ADMIN_PASSWORD_INICIAL="clave-segura-1",
                  ODOO_URL="http://odoo.test", ODOO_DB="db", ODOO_LOGIN="u@x.com", ODOO_API_KEY="k", ANTHROPIC_API_KEY="sk-prueba",
                  TAREAS_TOKEN="tok", ATIPICA_MONTO_MIN="100")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from forecast.db import AsyncSessionLocal as _ASL
from forecast.models import Usuario
from forecast.auth import hashear
from forecast.services import odoo, ia, util
from forecast.services.util import sumar_meses, periodo, excel

fallas = []
def ok(c, m):
    print(("OK   " if c else "FALLA"), m)
    if not c:
        fallas.append(m)

# ---------- Odoo simulado: 30 meses de pedidos para 3 SKU ----------
HOY = util.hoy()
ULT = util.ultimo_mes_cerrado()
pedidos, lineas = [], []
pid = lid = 0
for k in range(30, -1, -1):
    p = sumar_meses(periodo(HOY), -k)
    mes = int(p[5:7])
    for sku_id, base in ((1, 20), (2, 5), (3, 0)):
        cant = base * (1.5 if mes in (3, 4, 5) else 1.0)       # estacional (siembra)
        if sku_id == 3:
            cant = 4 if k % 3 == 0 else 0                     # intermitente
        if sku_id == 1 and p == ULT:
            cant = 400                                        # venta atipica en el ultimo mes cerrado
        if cant <= 0:
            continue
        pid += 1; lid += 1
        pedidos.append({"id": pid, "date_order": f"{p}-10 10:00:00", "state": "sale", "team_id": [7, "Mayoreo Equipos"],
                        "partner_id": [100 + sku_id, f"Cliente {sku_id}"], "warehouse_id": [1, "Paso del Toro"], "name": f"S{pid:05d}",
                        "user_id": [50, "Vendedor B"] if cant == 400 else [51, "Vendedor A"]})
        lineas.append({"id": lid, "order_id": [pid, f"S{pid:05d}"], "product_id": [sku_id, "x"], "product_uom_qty": cant,
                       "price_subtotal": cant * 1000, "display_type": False})
PRODUCTOS = {1: "SEM-100", 2: "REF-200", 3: "REF-300", 9: "ANTICIPO", 10: "SERV-INST", 11: "MONTACARGAS-01", 12: "AF-CAMIONETA"}
# facturas: una por pedido + una nota de credito (devolucion), un servicio y la venta de un activo fijo
movs = [{"id": x["id"], "invoice_date": x["date_order"][:10], "move_type": "out_invoice", "state": "posted", "partner_id": x["partner_id"],
         "team_id": x["team_id"], "invoice_user_id": x["user_id"], "name": f"INV/{x['id']:05d}", "invoice_origin": x["name"]} for x in pedidos]
amls = [{"id": l["id"], "move_id": [l["order_id"][0], "INV"], "product_id": l["product_id"], "quantity": l["product_uom_qty"],
         "price_subtotal": l["price_subtotal"], "display_type": "product", "date": next(x for x in pedidos if x["id"] == l["order_id"][0])["date_order"][:10]} for l in lineas]
_extra = [(9001, "out_refund", 2, 3, 3000), (9002, "out_invoice", 10, 1, 8000), (9003, "out_invoice", 11, 1, 250000), (9004, "out_invoice", 12, 1, 400000)]
for mid, tipo, prod, cant, monto in _extra:
    movs.append({"id": mid, "invoice_date": f"{ULT}-15", "move_type": tipo, "state": "posted", "partner_id": [102, "Cliente 2"],
                 "team_id": [7, "Mayoreo Equipos"], "invoice_user_id": [51, "Vendedor A"], "name": f"RINV/{mid}", "invoice_origin": ""})
    amls.append({"id": mid, "move_id": [mid, "RINV"], "product_id": [prod, "x"], "quantity": cant, "price_subtotal": monto, "display_type": "product", "date": f"{ULT}-15"})
escrituras = []

def handler(req):
    p = json.loads(req.content)["params"]
    if p["service"] == "common":
        return httpx.Response(200, json={"result": {"server_version": "19.0"} if p["method"] == "version" else 7})
    modelo, metodo = p["args"][3], p["args"][4]
    if metodo not in odoo.LECTURA:
        escrituras.append(metodo)
    kw = p["args"][6] if len(p["args"]) > 6 else {}
    if kw.get("offset"):
        return httpx.Response(200, json={"result": []})
    if metodo == "fields_get":
        from forecast.conectores.odoo_conector import CAMPOS
        return httpx.Response(200, json={"result": {c: {} for c in CAMPOS.get(modelo, [])}})
    datos = {
        "sale.order": pedidos, "sale.order.line": lineas,
        "stock.quant": [{"id": 1, "product_id": [1, "x"], "location_id": [5, "PT/Stock"], "quantity": 8, "reserved_quantity": 3},
                        {"id": 2, "product_id": [2, "x"], "location_id": [5, "PT/Stock"], "quantity": 100, "reserved_quantity": 0}],
        "purchase.order.line": [{"id": 1, "order_id": [1, "P0001"], "product_id": [1, "x"], "product_qty": 30, "qty_received": 10,
                                 "date_planned": "2027-03-01 00:00:00", "date_order": "2026-11-20 10:00:00", "partner_id": [9, "Proveedor Corea"], "display_type": False, "state": "purchase"},
                                {"id": 2, "order_id": [2, "P0002"], "product_id": [1, "x"], "product_qty": 20, "qty_received": 0,
                                 "date_planned": "2027-02-01 00:00:00", "date_order": "2026-12-01 10:00:00", "partner_id": [9, "Proveedor Corea"], "display_type": False, "state": "draft"}],
        "stock.warehouse.orderpoint": [{"id": 1, "product_id": [1, "x"], "warehouse_id": [1, "Paso del Toro"], "product_min_qty": 10,
                                        "product_max_qty": 60, "trigger": "manual"}],
        "crm.team": [{"id": 7, "name": "Mayoreo Equipos"}], "res.partner.category": [{"id": 3, "name": "ZONA NORTE"}],
    }
    if metodo == "read":
        ids = p["args"][5][0]
        if modelo == "product.product":
            res = [{"id": i, "default_code": PRODUCTOS.get(i, ""), "name": f"Producto {i} " + "DESCRIPCION MUY LARGA " * 30,
                    "categ_id": [1, "Todos / Activos fijos / Montacargas" if i == 11 else "Todos / Vendibles / " * 20 + "Equipos"], "standard_price": 500, "lst_price": 1000,
                    "type": "service" if i == 10 else "consu", "is_storable": i != 10, "sale_ok": i != 12} for i in ids]
        elif modelo == "res.partner":
            res = [{"id": i, "category_id": [3]} for i in ids]
        elif modelo == "res.partner.category":
            res = [{"id": i, "name": "ZONA NORTE"} for i in ids]
        elif modelo == "stock.location":
            res = [{"id": i, "warehouse_id": [1, "Paso del Toro"], "usage": "internal"} for i in ids]
        else:
            res = []
        return httpx.Response(200, json={"result": res})
    if modelo == "account.move":
        desde = next(d[2] for d in p["args"][5][0] if d[0] == "invoice_date")
        return httpx.Response(200, json={"result": [m for m in movs if m["invoice_date"] >= desde]})
    if modelo == "account.move.line":
        ids = set(p["args"][5][0][0][2])
        return httpx.Response(200, json={"result": [l for l in amls if l["move_id"][0] in ids]})
    if modelo == "sale.order" and p["args"][5][0][0][0] == "name":
        nombres = set(p["args"][5][0][0][2])
        return httpx.Response(200, json={"result": [{"id": x["id"], "name": x["name"], "warehouse_id": x["warehouse_id"]} for x in pedidos if x["name"] in nombres]})
    if modelo == "sale.order":
        dom = p["args"][5][0]
        desde = next(d[2] for d in dom if d[0] == "date_order")
        return httpx.Response(200, json={"result": [x for x in pedidos if x["date_order"][:10] >= desde]})
    if modelo == "sale.order.line":
        ids = set(p["args"][5][0][0][2])
        return httpx.Response(200, json={"result": [l for l in lineas if l["order_id"][0] in ids]})
    return httpx.Response(200, json={"result": datos.get(modelo, [])})

odoo._TRANSPORT = httpx.MockTransport(handler)

# ---------- Claude simulado: pide una herramienta y luego responde ----------
llamadas_ia = []
def handler_ia(req):
    cuerpo = json.loads(req.content)
    llamadas_ia.append(cuerpo)
    ultimo = cuerpo["messages"][-1]
    if isinstance(ultimo["content"], str) and "<resumen>" in ultimo["content"]:
        return httpx.Response(200, json={"content": [{"type": "text", "text": "- Atender primero SEM-100.\n- Revisar datos."}], "stop_reason": "end_turn",
                                         "usage": {"input_tokens": 1500, "output_tokens": 100}})
    if isinstance(ultimo["content"], str) and "<proyeccion>" in ultimo["content"]:
        return httpx.Response(200, json={"content": [{"type": "text", "text": "- Ordenar pronto.\n- Riesgo si sube la demanda."}], "stop_reason": "end_turn",
                                         "usage": {"input_tokens": 1800, "output_tokens": 120}})
    if isinstance(ultimo["content"], str):
        if "temporada" in ultimo["content"]:
            uso = {"type": "tool_use", "id": "t3", "name": "explicar_producto", "input": {"sku": "SEM-100"}}
        elif "vendedor" in ultimo["content"]:
            uso = {"type": "tool_use", "id": "t4", "name": "consultar_pedidos_atipicos", "input": {"vendedor": "vendedor b"}}
        elif "minuta" in ultimo["content"]:
            uso = {"type": "tool_use", "id": "t2", "name": "proponer_ajuste",
                   "input": {"sku": "REF-200", "canal": "Mayoreo", "periodo": sumar_meses(ULT, 2), "cantidad": 12, "motivo": "Acuerdo en reunión con Mayoreo: promoción", "referencia": "Minuta 01"}}
        else:
            uso = {"type": "tool_use", "id": "t1", "name": "consultar_stock_compra", "input": {"sku": "SEM-100"}}
        return httpx.Response(200, json={"content": [{"type": "text", "text": "Consulto."}, uso], "stop_reason": "tool_use", "usage": {"input_tokens": 3000, "output_tokens": 100}})
    if cuerpo.get("tool_choice", {}).get("type") == "none":
        return httpx.Response(200, json={"content": [{"type": "text", "text": "Cierre con datos."}], "stop_reason": "end_turn", "usage": {"input_tokens": 4000, "output_tokens": 200}})
    if "explicar_producto" in json.dumps(cuerpo["messages"][-2]["content"], default=str):
        # simula que el razonamiento se comio max_tokens y no hubo texto
        return httpx.Response(200, json={"content": [{"type": "thinking", "thinking": "", "signature": "x"}], "stop_reason": "max_tokens", "usage": {"input_tokens": 5000, "output_tokens": 8000}})
    resultado = json.loads(ultimo["content"][0]["content"])
    return httpx.Response(200, json={"content": [{"type": "text", "text": "Respuesta: " + json.dumps(resultado)[:80]}], "stop_reason": "end_turn",
                                     "usage": {"input_tokens": 5000, "output_tokens": 300}})

ia._TRANSPORT = httpx.MockTransport(handler_ia)

from tests.fc_harness import app


async def main():
    async with app.router.lifespan_context(app):
        tr = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
            r = await c.post("/api/fc/auth/login", json={"usuario": "admin", "password": "clave-segura-1"})
            ok(r.status_code == 200, "login admin")
            H = {"Authorization": "Bearer " + r.json()["token"]}
            r = await c.get("/api/fc/admin/canales", headers=H)
            ok(len(r.json()) == 9, "canales iniciales de la minuta")
            r = await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "equipo", "valor": "Mayoreo Equipos", "canal": "Mayoreo"})
            ok(r.status_code == 200, "mapeo equipo -> canal")
            r = await c.get("/api/fc/admin/odoo/diagnostico", headers=H)
            ok(all(v["ok"] for v in r.json().values()), "diagnostico de campos Odoo")

            r = await c.post("/api/fc/cargas/odoo?meses=36", headers=H)
            ok(r.status_code == 200, f"sincronizar Odoo {r.text[:200]}")
            s = r.json()
            ok(s["ventas"] > 50 and s["stock"] == 2 and s["oc"] == 2 and s["seguridad"] == 1, "sincronizacion trae ventas, stock, OC y seguridad")
            ok(s["sin_canal"] == 0, "todas las ventas con canal por equipo")
            ex = s.get("ventas_excluidas", {})
            ok(ex.get("fuente") == "facturas" and ex.get("servicio", {}).get("lineas") == 1 and ex.get("no_comercializable", {}).get("ejemplos") == ["AF-CAMIONETA"] and ex.get("categoria_excluida", {}).get("ejemplos") == ["MONTACARGAS-01"],
               f"solo productos comercializables: fuera servicios y activos fijos {ex}")
            from database import AsyncSessionLocal as _ASL
            async with _ASL() as db:
                from sqlalchemy import select as _sel, func as _f
                from forecast.models import Venta as _V
                neto = (await db.execute(_sel(_f.sum(_V.cantidad)).where(_V.sku == "REF-200", _V.periodo == ULT))).scalar()
                alm = (await db.execute(_sel(_V.almacen).where(_V.sku == "SEM-100").limit(1))).scalar()
            facturado = sum(l["product_uom_qty"] for l in lineas if l["product_id"][0] == 2 and next(x for x in pedidos if x["id"] == l["order_id"][0])["date_order"][:7] == ULT)
            ok(abs(neto - (facturado - 3)) < 0.01 and alm == "Paso del Toro", f"facturado neto de devoluciones ({neto} = {facturado} - 3) y almacen del pedido")
            ok(s["atipicas"]["nuevas"] >= 1, "detecta venta atipica de SEM-100")
            ok(not escrituras, "nunca se escribio en Odoo")
            # ---- asignacion de canales sin resincronizar ----
            mp = (await c.get("/api/fc/admin/canales/mapa", headers=H)).json()
            ok(mp["cobertura"] == 1.0 and mp["equipos"][0]["valor"] == "Mayoreo Equipos" and mp["equipos"][0]["canal"] == "Mayoreo"
               and any(e["valor"] == "ZONA NORTE" for e in mp["etiquetas"]), f"mapa de canales {mp['cobertura']}")
            n_c2 = sum(1 for p in pedidos if p["partner_id"][1] == "Cliente 2")
            r = (await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "cliente", "valor": "Cliente 2", "canal": "Telemarketing"})).json()
            ok(r["lineas_movidas"] >= n_c2 and r["hacia"].get("Telemarketing"), f"excepcion por cliente reasigna sin resincronizar: {r}")
            mp = (await c.get("/api/fc/admin/canales/mapa", headers=H)).json()
            ok(mp["excepciones"][0]["cliente"] == "Cliente 2", "excepciones listadas")
            r = (await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "cliente", "valor": "Cliente 2", "canal": ""})).json()
            ok(r["hacia"].get("Mayoreo", 0) >= n_c2, "quitar la excepcion regresa al canal del equipo")
            r = await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "equipo", "valor": "Mayoreo Equipos", "canal": ""})
            mp = (await c.get("/api/fc/admin/canales/mapa", headers=H)).json()
            ok(mp["cobertura"] == 0 and mp["sin_canal"] and mp["sin_canal"][0]["equipos"] == ["Mayoreo Equipos"], "sin regla queda SIN CANAL con su equipo visible")
            await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "etiqueta", "valor": "ZONA NORTE", "canal": "EFCO"})
            await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "etiqueta", "valor": "ZONA NORTE", "canal": ""})
            r = (await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "equipo", "valor": "Mayoreo Equipos", "canal": "Mayoreo"})).json()
            mp = (await c.get("/api/fc/admin/canales/mapa", headers=H)).json()
            ok(mp["cobertura"] == 1.0 and r["lineas_movidas"] > 0, "volver a asignar el equipo recupera la cobertura")
            ok((await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "equipo", "valor": "X", "canal": "No existe"})).status_code == 400, "valida canal")
            ok(any(v["valor"] == "Vendedor B" and v["relacionados"] == ["Mayoreo Equipos"] for v in mp["vendedores"]), "mapa trae vendedores con su equipo")
            r = (await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "vendedor", "valor": "Vendedor B", "canal": "EFCO"})).json()
            ok(r["hacia"].get("EFCO") == 1, f"vendedor manda sobre equipo por omision: {r}")
            r = (await c.put("/api/fc/admin/canales/orden", headers=H, json={"manda": "equipo"})).json()
            ok(r["hacia"].get("Mayoreo") == 1, "si manda el equipo, la venta regresa al canal del equipo")
            await c.put("/api/fc/admin/canales/orden", headers=H, json={"manda": "vendedor"})
            r = (await c.put("/api/fc/admin/canales/regla", headers=H, json={"tipo": "vendedor", "valor": "Vendedor B", "canal": ""})).json()
            mp = (await c.get("/api/fc/admin/canales/mapa", headers=H)).json()
            ok(mp["cobertura"] == 1.0 and mp["vendedor_primero"] and r["hacia"].get("Mayoreo") == 1, "quitar regla de vendedor deja todo como antes")
            ok(len((await c.get("/api/fc/admin/productos?q=SEM", headers=H)).json()[0]["descripcion"]) <= 300, "descripcion larga recortada a 300")

            # ---- archivo semanal R1 ----
            libro = excel({"VENTAS": (["FECHA", "SKU", "CANAL", "ALMACEN", "CLIENTE", "DOCUMENTO", "CANTIDAD", "MONTO"],
                                      [[f"{ULT}-05", "R1-777", "", "TIENDA 01", "Mostrador", "T-1", 3, 4500]]),
                           "STOCK": (["SKU", "ALMACEN", "CANTIDAD"], [["R1-777", "TIENDA 01", 2]]),
                           "SEGURIDAD": (["SKU", "ALMACEN", "MINIMO", "MAXIMO"], [["R1-777", "TIENDA 01", 5, 10]])})
            r = await c.post("/api/fc/cargas/archivo", headers=H, data={"erp": "R1", "corte": HOY.isoformat(), "canal_defecto": "Raiker tiendas"},
                             files={"archivo": ("r1.xlsx", libro)})
            ok(r.status_code == 200 and r.json()["sin_homologar_total"] == 1, f"carga R1 con SKU sin homologar reportado {r.text[:200]}")
            malo = excel({"VENTAS": (["FECHA", "SKU", "CANAL", "CANTIDAD"], [["no-fecha", "X", "Mayoreo", "abc"], [f"{ULT}-05", "Y", "Canal Fantasma", 1]])})
            r = await c.post("/api/fc/cargas/archivo", headers=H, data={"erp": "SAP", "corte": HOY.isoformat()}, files={"archivo": ("s.xlsx", malo)})
            ok(r.status_code == 400 and "errores" in r.json()["detail"], "archivo con errores se rechaza completo")
            r = await c.get("/api/fc/cargas/frescura", headers=H)
            f = {x["erp"]: x for x in r.json()}
            ok(not f["ODOO"]["vencida"] and not f["R1"]["vencida"] and f["SAP"]["vencida"], "frescura: SAP vencida, Odoo y R1 al dia")

            # ---- revisar atipica: evento unico -> se topa en la historia ----
            at = (await c.get("/api/fc/eventos/atipicas", headers=H)).json()
            a = next(x for x in at if x["sku"] == "SEM-100")
            ok(a["notificada"] is False, "atipica sin aviso previo queda como no notificada")
            r = await c.post(f"/api/fc/eventos/atipicas/{a['id']}/revisar", headers=H, json={"clasificacion": "evento_unico", "nota": "Licitación única de gobierno"})
            ok(r.json()["efecto"] == "topar", "evento unico se topa")

            # ---- venta perdida ----
            r = await c.post("/api/fc/perdidas", headers=H, json={"fecha": f"{ULT}-15", "canal": "Mayoreo", "sku": "REF-200", "cantidad": 7, "tipo": "perdida", "motivo": "sin_stock"})
            ok(r.status_code == 200, "captura venta perdida")
            r = await c.post("/api/fc/perdidas", headers=H, json={"fecha": f"{ULT}-15", "canal": "Inventado", "sku": "REF-200", "cantidad": 7, "tipo": "perdida", "motivo": "sin_stock"})
            ok(r.status_code == 400, "venta perdida con canal inexistente se rechaza")

            # ---- forecast ----
            r = await c.post("/api/fc/forecast/correr", headers=H)
            ok(r.status_code == 200 and r.json()["series"] >= 3, f"forecast corre {r.text[:200]}")
            ok(r.json()["oficial"] is True, "la primera corrida del mes queda como oficial")
            r2 = await c.post("/api/fc/forecast/correr", headers=H)
            ok(r2.json()["oficial"] is False, "recalcular no cambia el oficial")
            cor = (await c.get("/api/fc/forecast/corridas", headers=H)).json()
            ok(sum(1 for x in cor if x["oficial"]) == 1, "un solo forecast oficial por mes")
            await c.post(f"/api/fc/forecast/corridas/{r2.json()['corrida']}/oficial", headers=H)
            cor = (await c.get("/api/fc/forecast/corridas", headers=H)).json()
            ok([x["id"] for x in cor if x["oficial"]] == [r2.json()["corrida"]], "Planeacion puede cambiar el oficial")
            p = (await c.get("/api/fc/forecast/plan?sku=SEM-100", headers=H)).json()
            ok(len(p["filas"]) == 12, "12 meses de plan")
            ok(max(x["p50"] for x in p["filas"]) < 200, "la atipica topada no infla el forecast")
            ok(all(x["p10"] <= x["p50"] <= x["p90"] for x in p["filas"]), "rangos p10 <= p50 <= p90")
            serie = (await c.get("/api/fc/forecast/serie?sku=REF-200&canal=Mayoreo", headers=H)).json()
            ok(serie["historia"][-1]["demanda"] >= 7, "la venta perdida se suma a la demanda")
            p3 = (await c.get("/api/fc/forecast/plan?sku=REF-300", headers=H)).json()
            ok(p3["filas"] and p3["filas"][0]["metodo"] in ("intermitente", "promedio_movil", "suavizado", "tendencia", "estacional", "repetir_anio"), "SKU intermitente pronosticado")

            # ---- requerimiento de compra (ejemplo del usuario) ----
            req = (await c.get("/api/fc/forecast/compras?sku=SEM-100", headers=H)).json()["filas"][0]
            # disponible = 8 - 3 reservado = 5; SS = 10; en camino = 20
            ok(req["disponible"] == 5 and req["stock_seguridad"] == 10 and req["en_camino"] == 40 and req["en_camino_cotizado"] == 20, "stock, SS y OC (firme 20 + cotizacion 20) del SKU")
            ok(req["linea_urgente"] == 0, "la OC en camino cubre el faltante de SS")
            ok(abs(req["total"] - max(0, req["demanda_cobertura"] + 10 - 5 - 40)) < 0.01, "total = demanda + SS - disponible - en camino")
            ok(req["semaforo"] == "en_seguridad", "semaforo en seguridad")
            ok(req["ss_sugerido"] > 0 and req["ss_evaluacion"] in ("bajo", "adecuado", "alto") and 0.8 <= req["nivel_servicio"] <= 0.995, f"stock de seguridad sugerido {req['ss_sugerido']} ({req['ss_evaluacion']})")
            pol = req["politica"]
            ok(pol["minimo"] >= pol["stock_seguridad"] and pol["maximo"] > pol["minimo"], f"politica: SS {pol['stock_seguridad']} <= minimo {pol['minimo']} < maximo {pol['maximo']}")
            ok(pol["base_nivel_servicio"] == "margen" and pol["nivel_servicio"] > 0.9, f"nivel de servicio por margen (60 %): {pol['nivel_servicio']}")
            ok(pol["fuente_sigma"] in ("error_forecast", "variacion_venta"), "sigma con fuente declarada")
            # misma cuenta que la hoja Inv_Compras v4.3 (fila HKM5220): NS 95.5 %, SS 5,216, minimo 22,256, maximo 27,125
            from forecast.services import politica as _pol
            _p = {k: v[0] for k, v in _pol.PARAMETROS.items()}
            h = _pol.calcular(d=4868.6, sigma_d=881.4, fuente_sigma="x", lt=3.5, costo=543, cu=230.45, criticidad=1, moq=500, multiplo=1,
                              disponible=12900, en_camino=0, meses_llegada=None, p=_p, ns_respaldo=.95)
            ok(h["nivel_servicio"] == 0.9554 and abs(h["stock_seguridad"] - 5216) <= 1 and abs(h["minimo"] - 22256) <= 1 and abs(h["maximo"] - 27125) <= 1,
               f"reproduce la hoja Inv_Compras: {h['nivel_servicio']} {h['stock_seguridad']} {h['minimo']} {h['maximo']}")
            h2 = _pol.calcular(d=10, sigma_d=2, fuente_sigma="x", lt=3, costo=100, cu=50, criticidad=1, moq=None, multiplo=None,
                               disponible=2, en_camino=50, meses_llegada=1.0, p=_p, ns_respaldo=.95)
            ok(h2["estado"] == "urge_anticipar" and h2["compra_sugerida"] == 0, "urge anticipar: el transito llega tarde, no comprar")
            h3 = _pol.calcular(d=10, sigma_d=2, fuente_sigma="x", lt=3, costo=100, cu=50, criticidad=1, moq=None, multiplo=None,
                               disponible=200, en_camino=0, meses_llegada=None, p=_p, ns_respaldo=.95)
            ok(h3["estado"] == "sobreinventario" and h3["exceso"] > 0, "sobreinventario arriba del maximo + 20 %")
            ok(pol["estado"] in ("urge_anticipar", "critico", "ordenar", "quiebre"), f"estado de politica {pol['estado']}")
            ok(pol["veredicto"] in ("rentable", "marginal", "no_rentable"), f"rentabilidad {pol['rentabilidad']} {pol['veredicto']}")
            cp = (await c.get("/api/fc/forecast/compras?vista=politica&limite=1", headers=H)).json()
            ok(len(cp["filas"]) <= 1 and cp["total_filas"] >= 1 and sum(v["n"] for v in cp["conteo"].values()) >= cp["total_filas"], "compras paginadas con conteo en el servidor")
            co = (await c.get("/api/fc/forecast/compras?vista=odoo&limite=0", headers=H)).json()
            ok(co["resumen"]["filas"] == len(co["filas"]), "compras reglas de Odoo con resumen")
            rs = (await c.get("/api/fc/forecast/proyeccion/resumen?limite=0", headers=H)).json()
            ok(rs["total_filas"] >= 1 and all(f["estado"] in ("agota", "ordenar_ya", "ordenar_pronto", "ok") for f in rs["filas"]), "proyeccion: calendario de reabasto")
            sk = rs["filas"][0]["sku"]
            dt = (await c.get(f"/api/fc/forecast/proyeccion?sku={sk}", headers=H)).json()
            ok(set(dt["escenarios"]) == {"bajo", "esperado", "alto"} and len(dt["escenarios"]["esperado"]["serie"]) == 12, "proyeccion: detalle con 3 escenarios")
            hi = (await c.get(f"/api/fc/forecast/proyeccion?sku={sk}&factor=2", headers=H)).json()
            ok(sum(x["demanda"] for x in hi["escenarios"]["esperado"]["serie"]) > sum(x["demanda"] for x in dt["escenarios"]["esperado"]["serie"]), "proyeccion: simular demanda al 200 %")
            ok((await c.get("/api/fc/forecast/proyeccion?sku=X&factor=9", headers=H)).status_code == 400, "proyeccion: valida factor")
            await c.put("/api/fc/admin/parametros", headers=H, json={"cotizacion_peso": 0.5})
            ok((await c.get("/api/fc/forecast/compras?sku=SEM-100", headers=H)).json()["filas"][0]["en_camino"] == 30, "cotizaciones al 50 %: 20 firmes + 10")
            await c.put("/api/fc/admin/parametros", headers=H, json={"cotizacion_peso": 0})
            ok((await c.get("/api/fc/forecast/compras?sku=SEM-100", headers=H)).json()["filas"][0]["en_camino"] == 20, "cotizaciones al 0 %: solo OC en firme")
            await c.put("/api/fc/admin/parametros", headers=H, json={"cotizacion_peso": 1, "cotizacion_dias_max": 5})
            ok((await c.get("/api/fc/forecast/compras?sku=SEM-100", headers=H)).json()["filas"][0]["en_camino"] == 20, "cotizacion vieja (mas de 5 dias) se ignora")
            await c.put("/api/fc/admin/parametros", headers=H, json={"cotizacion_peso": 1, "cotizacion_dias_max": 90})
            pr = (await c.get("/api/fc/admin/parametros", headers=H)).json()
            ok(len(pr) == 13 and any(x["clave"] == "tasa_mantener" for x in pr), "parametros de la politica")
            r = await c.put("/api/fc/admin/parametros", headers=H, json={"ns_piso": 0.99, "ns_techo": 0.9})
            ok(r.status_code == 400, "valida piso > techo")
            r = await c.put("/api/fc/admin/parametros", headers=H, json={"tasa_mantener": 0.5})
            ok(r.status_code == 200, "guarda parametro")
            pol2 = (await c.get("/api/fc/forecast/compras?sku=SEM-100", headers=H)).json()["filas"][0]["politica"]
            ok(pol2["nivel_servicio"] < pol["nivel_servicio"], f"mas costo de mantener baja el nivel de servicio ({pol2['nivel_servicio']} < {pol['nivel_servicio']})")
            await c.put("/api/fc/admin/parametros", headers=H, json={"tasa_mantener": 0.238})
            r = await c.patch("/api/fc/admin/productos/SEM-100", headers=H, json={"moq": 40, "multiplo": 10})
            ok(r.status_code == 200, "guarda MOQ y multiplo")
            pol3 = (await c.get("/api/fc/forecast/compras?sku=SEM-100", headers=H)).json()["filas"][0]["politica"]
            ok(pol3["compra_sugerida"] == 0 or (pol3["compra_sugerida"] >= 40 and pol3["compra_sugerida"] % 10 == 0), f"compra respeta MOQ y multiplo: {pol3['compra_sugerida']}")
            sd = (await c.get("/api/fc/forecast/serie?sku=SEM-100", headers=H)).json()
            ex = sd.get("explicacion")
            vg = (await c.get("/api/fc/forecast/general", headers=H)).json()
            ok(len(vg["periodos"]) == 12 and vg["canales"] and abs(vg["total"]["total"] - sum(x["total"] for x in vg["canales"])) < 1
               and vg["total"]["monto"] > 0 and vg["lecturas"], f"vista general del forecast: total {vg['total']['total']}")
            ss = (await c.get("/api/fc/forecast/series?vista=sku", headers=H)).json()
            sc = (await c.get("/api/fc/forecast/series?vista=canal&por_pagina=200", headers=H)).json()
            sem = next(x for x in ss["series"] if x["sku"] == "SEM-100")
            ok(abs(sem["total"] - sum(x["total"] for x in sc["series"] if x["sku"] == "SEM-100")) < 0.5 and sem["canal"] is None, "vista por SKU suma sus canales")
            ok(all(x["total"] >= 0.5 for x in sc["series"]), "no se muestran series en cero")
            ca = (await c.get("/api/fc/reportes/clientes-atipicos?meses=3", headers=H)).json()
            ok(ca["total_pedidos"] >= 1 and ca["pedidos"][0]["sku"] == "SEM-100" and ca["pedidos"][0]["vendedor"] == "Vendedor B",
               f"pedido atipico con cliente y vendedor: {ca['pedidos'][:1]}")
            ok(ca["por_cliente"][0]["cliente"] == "Cliente 1" and ca["por_vendedor"][0]["vendedor"] == "Vendedor B" and ca["lecturas"], "resumen por cliente y vendedor")
            ok(all(p["sku"] != "REF-200" for p in ca["pedidos"]), "pedidos normales no se marcan")
            at1 = (await c.get("/api/fc/eventos/atipicas?estado=", headers=H)).json()
            aq = next((x for x in at1 if x["sku"] == "SEM-100"), None)
            if aq:
                qe = (await c.get(f"/api/fc/eventos/atipicas/{aq['id']}/clientes", headers=H)).json()
                ok(qe and qe[0]["cliente"] == "Cliente 1" and qe[0]["vendedor"] == "Vendedor B", "quien explica la venta atipica del mes")
            ok(ex and len(ex["futuro"]) == 12 and len(ex["factores"]) == 12 and ex["lecturas"], "explicacion tendencia x temporada")
            r1 = (await c.get("/api/fc/forecast/compras?sku=R1-777", headers=H)).json()["filas"][0]
            ok(r1["linea_urgente"] == 3, "R1: SS 5 con 2 disponibles -> 3 urgentes")
            sim = (await c.get("/api/fc/forecast/compras?sku=REF-200&factor=2", headers=H)).json()["filas"][0]
            base = (await c.get("/api/fc/forecast/compras?sku=REF-200", headers=H)).json()["filas"][0]
            ok(sim["demanda_cobertura"] > base["demanda_cobertura"] * 1.9, "simulacion duplica la demanda")

            sr = (await c.get("/api/fc/forecast/series?por_pagina=10", headers=H)).json()
            ok(sr["total"] >= 4 and len(sr["series"]) >= 4 and len(sr["periodos"]) == 12 and sr["series"][0]["meses"], "plan paginado por serie")
            sr2 = (await c.get("/api/fc/forecast/series?texto=Producto 1", headers=H)).json()
            ok(any(x["sku"] == "SEM-100" for x in sr2["series"]), "busqueda por descripcion")

            # ---- permisos por canal ----
            async with _ASL() as _db:
                _db.add(Usuario(usuario="gerente1", password_hash=hashear("clave-gerente"), rol="gerente", canales="E-commerce", activo=True)); await _db.commit()
            g = await c.post("/api/fc/auth/login", json={"usuario": "gerente1", "password": "clave-gerente"})
            G = {"Authorization": "Bearer " + g.json()["token"]}
            pg = (await c.get("/api/fc/forecast/plan?sku=SEM-100", headers=G)).json()
            ok(pg["filas"] == [], "gerente de E-commerce no ve Mayoreo")
            r = await c.post("/api/fc/ajustes", headers=G, json={"sku": "SEM-100", "canal": "Mayoreo", "periodo": sumar_meses(ULT, 1), "cantidad": 1, "categoria": "otro", "motivo": "prueba de permisos"})
            ok(r.status_code == 403, "gerente no ajusta otro canal")

            # ---- ajuste humano: propuesta y aprobacion ----
            per = sumar_meses(ULT, 1)
            r = await c.post("/api/fc/ajustes", headers=H, json={"sku": "SEM-100", "canal": "Mayoreo", "periodo": per, "cantidad": 99, "categoria": "promocion", "motivo": "Reunión mensual: pedido de distribuidor"})
            aid = r.json()["id"]
            ok((await c.get(f"/api/fc/forecast/plan?sku=SEM-100&desde={per}&hasta={per}", headers=H)).json()["filas"][0]["plan"] != 99, "borrador no cambia el plan")
            await c.post(f"/api/fc/ajustes/{aid}/resolver", headers=H, json={"decision": "aprobado", "nota": "Aprobado por el administrador en la reunión mensual"})
            ok((await c.get(f"/api/fc/forecast/plan?sku=SEM-100&desde={per}&hasta={per}", headers=H)).json()["filas"][0]["plan"] == 99, "aprobado cambia el plan")

            # ---- asistente IA ----
            n0 = len(llamadas_ia)
            r = await c.post("/api/fc/ia/sugerir-proyeccion", headers=H, json={"sku": "SEM-100"})
            ok(r.status_code == 200 and r.json()["texto"].startswith("- ") and len(llamadas_ia) == n0 + 1 and "CLERbot" in llamadas_ia[-1]["system"]
               and "tools" not in llamadas_ia[-1], "CLERbot sugiere sobre la proyeccion (una llamada, sin herramientas)")
            await c.post("/api/fc/ia/sugerir-proyeccion", headers=H, json={"sku": "SEM-100"})
            ok(len(llamadas_ia) == n0 + 1, "la sugerencia repetida sale de la cache (no gasta)")
            ok((await c.post("/api/fc/ia/sugerir-proyeccion", headers=H, json={"sku": "SEM-100", "factor": 9})).status_code == 400, "sugerencia valida el factor")
            for pant in ("proyeccion", "compras"):
                n2 = len(llamadas_ia)
                r = await c.post("/api/fc/ia/comentar", headers=H, json={"pantalla": pant})
                ok(r.status_code == 200 and r.json()["texto"].startswith("- ") and len(llamadas_ia) == n2 + 1, f"CLERbot comenta la pantalla {pant}")
                await c.post("/api/fc/ia/comentar", headers=H, json={"pantalla": pant})
                ok(len(llamadas_ia) == n2 + 1, f"comentario de {pant} repetido sale de cache")
            ok((await c.post("/api/fc/ia/comentar", headers=H, json={"pantalla": "otra"})).status_code == 400, "comentar rechaza pantallas desconocidas")
            n1 = len(llamadas_ia)
            r = await c.post("/api/fc/ia/chat", headers=H, json={"mensajes": [{"rol": "usuario", "texto": "¿Cómo está el stock de SEM-100?"}]})
            d = r.json()
            ok(r.status_code == 200 and d["acciones"][0]["herramienta"] == "consultar_stock_compra" and d["texto"].startswith("Respuesta"), "IA consulta herramienta y responde")
            ok(llamadas_ia[n1]["model"] == "claude-haiku-5-5" and "tools" in llamadas_ia[n1], "IA usa Haiku 5.5 con herramientas")
            r = await c.post("/api/fc/ia/chat", headers=H, json={"mensajes": [{"rol": "usuario", "texto": "Aplica lo de la minuta de hoy"}]})
            borr = (await c.get("/api/fc/ajustes?estado=borrador", headers=H)).json()
            ok(any(x["origen"] == "ia" and x["sku"] == "REF-200" for x in borr), "IA deja ajuste en borrador")
            n0 = len(llamadas_ia)
            r = await c.post("/api/fc/ia/chat", headers=H, json={"mensajes": [{"rol": "usuario", "texto": "¿Tiene temporada?"}], "contexto": {"pantalla": "Forecast", "sku": "SEM-100"}})
            d = r.json()
            ok(d["acciones"][0]["herramienta"] == "explicar_producto" and d["acciones"][0]["ok"], "IA explica tendencia y temporada")
            ok(d["texto"] == "Cierre con datos." and llamadas_ia[-1].get("tool_choice") == {"type": "none"}, f"si se acaba max_tokens sin texto, pide el cierre: {d['texto']}")
            ok(all("temperature" not in x for x in llamadas_ia), "no se envia temperature")
            ok("<contexto_pantalla>" in llamadas_ia[n0]["messages"][-1]["content"] and "SEM-100" in llamadas_ia[n0]["messages"][-1]["content"], "IA recibe la pantalla que ve el usuario")
            r = await c.post("/api/fc/ia/chat", headers=H, json={"mensajes": [{"rol": "usuario", "texto": "¿Qué vendedor vendió de más?"}]})
            d = r.json()
            ok(d["acciones"][0]["herramienta"] == "consultar_pedidos_atipicos" and d["acciones"][0]["ok"] and "Vendedor B" in json.dumps(llamadas_ia[-1]["messages"][-1]["content"]), "IA consulta pedidos atipicos por vendedor")
            e = (await c.get("/api/fc/ia/estado", headers=H)).json()
            ok(0 < e["gastado_mxn"] < 1, f"gasto IA registrado en pesos ({e['gastado_mxn']})")
            ia.PRESUPUESTO_MXN = 0.0001
            r = await c.post("/api/fc/ia/chat", headers=H, json={"mensajes": [{"rol": "usuario", "texto": "hola"}]})
            ok("presupuesto" in r.json()["texto"], "tope de presupuesto detiene al asistente")

            # ---- tablero y tarea nocturna ----
            t = (await c.get("/api/fc/tablero", headers=H)).json()
            ok(t["semaforo"]["en_seguridad"] >= 1 and t["forecast"] is not None, "tablero con semaforo y forecast")
            # ---- matriz ABC-XYZ: productos de una celda ----
            mx = (await c.get("/api/fc/reportes/abc-xyz", headers=H)).json()
            celda = next(x["celda"] for x in mx["celdas"] if x["skus"])
            pc = (await c.get(f"/api/fc/reportes/abc-xyz/productos?celda={celda}", headers=H)).json()
            p0 = pc["productos"][0]
            ok(len(pc["productos"]) == next(x["skus"] for x in mx["celdas"] if x["celda"] == celda) and p0["ultima_venta"] and p0["demanda_12m"] > 0
               and "disponible" in p0 and "forecast_12m" in p0, f"productos de la celda {celda}: {p0['sku']}")
            todos = [p for x in mx["celdas"] if x["skus"] for p in (await c.get(f"/api/fc/reportes/abc-xyz/productos?celda={x['celda']}", headers=H)).json()["productos"]]
            sem = next(p for p in todos if p["sku"] == "SEM-100")
            ok(sem["ultima_compra"] == "2026-11-20" and sem["ultima_compra_cant"] == 30 and sem["proveedor"] == "Proveedor Corea", f"ultima compra desde las OC de Odoo: {sem['ultima_compra']}")
            ok((await c.get("/api/fc/reportes/abc-xyz/productos?celda=QQ", headers=H)).status_code == 400, "valida celda")
            # ---- caida por falta de existencias -> venta perdida ----
            per = sumar_meses(ULT, -2)
            sg = (await c.get(f"/api/fc/eventos/caida-sugerida?sku=REF-200&canal=Mayoreo&periodo={per}", headers=H)).json()
            ok(sg["esperado"] > 0 and "base" in sg, f"sugerencia de venta perdida: {sg}")
            antes = (await c.get(f"/api/fc/forecast/serie?sku=REF-200&canal=Mayoreo", headers=H)).json()["historia"]
            r = await c.post("/api/fc/eventos/caida-sin-stock", headers=H, json={"sku": "ref-200", "canal": "Mayoreo", "periodo": per, "cantidad": 7, "nota": "Sin existencias todo el mes"})
            ok(r.status_code == 200 and r.json()["venta_perdida"]["cantidad"] == 7, f"registra caida sin stock {r.text[:120]}")
            despues = (await c.get(f"/api/fc/forecast/serie?sku=REF-200&canal=Mayoreo", headers=H)).json()["historia"]
            dm = lambda h: next(x["demanda"] for x in h if x["periodo"] == per)
            ok(abs(dm(despues) - dm(antes) - 7) < 0.01, "la venta perdida suma a la demanda de ese mes")
            ok((await c.post("/api/fc/eventos/caida-sin-stock", headers=H, json={"sku": "REF-200", "canal": "Mayoreo", "periodo": sumar_meses(ULT, 2), "cantidad": 3, "nota": "futuro no"})).status_code == 400, "solo meses cerrados")
            from forecast.services import motor as _m
            base = [20, 22, 19, 21, 20, 23, 18, 22, 21, 20, 19, 22]
            ok(_m.caida(base, 6)[0] and not _m.caida(base, 14)[0], "caida: marca 6 de ~20, no marca 14")
            ok(not _m.caida([20, 0, 0, 21, 0, 19, 0, 0, 20, 0, 0, 22], 0)[0], "caida: producto intermitente no se marca")
            ok(not _m.caida([5] + base[1:], 6)[0], "caida: mes flojo de temporada (bajo el ano pasado) no se marca")
            ok(not _m.caida([1, 2, 1, 1, 2, 1, 1, 2, 1, 1, 1, 2], 0)[0], "caida: productos de menos de 2 piezas al mes no se marcan")
            rd = (await c.post("/api/fc/eventos/atipicas/detectar", headers=H)).json()
            ok("caidas" in rd and len(rd["periodos"]) >= 6, f"detectar revisa caidas de varios meses {rd}")
            bajas = (await c.get("/api/fc/eventos/atipicas?estado=&direccion=baja", headers=H)).json()
            ok(all(b["direccion"] == "baja" and "existencia" in b for b in bajas), f"filtro de caidas con evidencia de existencias ({len(bajas)})")
            at = (await c.get("/api/fc/eventos/atipicas?estado=", headers=H)).json()
            if at:
                a0 = at[0]
                r = (await c.post(f"/api/fc/eventos/atipicas/{a0['id']}/revisar", headers=H, json={"clasificacion": "falta_stock", "cantidad": 4, "nota": "No había piezas en almacén"})).json()
                ok(r["clasificacion"] == "falta_stock" and r["venta_perdida"]["cantidad"] == 4, "revisar atipica como falta de existencias crea venta perdida")
                r = (await c.post(f"/api/fc/eventos/atipicas/{a0['id']}/revisar", headers=H, json={"clasificacion": "falta_stock", "cantidad": 6, "nota": "Corrección de cantidad"})).json()
                ok(r["venta_perdida"]["cantidad"] == 6 and r["venta_perdida"]["id"] == r["venta_perdida"]["id"], "revisar de nuevo actualiza la misma venta perdida")
            ok((await c.post("/api/fc/cargas/tarea-nocturna", headers={"X-Tareas-Token": "malo"})).status_code == 403, "tarea nocturna protegida")
            r = await c.post("/api/fc/cargas/tarea-nocturna", headers={"X-Tareas-Token": "tok"})
            ok(r.status_code == 200 and r.json()["estado"] == "ok", f"tarea nocturna corre {r.json()}")
            r = await c.post("/api/fc/cargas/actualizar", headers=H, json={})
            ok(r.status_code == 200 and r.json()["tarea"]["origen"] == "manual", "solicitar actualizacion responde de inmediato")
            r2 = await c.post("/api/fc/cargas/actualizar", headers=H, json={})
            ok(r2.json()["ya_en_curso"], "no corre dos actualizaciones a la vez")
            for _ in range(200):
                e = (await c.get("/api/fc/cargas/actualizacion", headers=H)).json()
                if not e["en_curso"]:
                    break
                await asyncio.sleep(0.2)
            ok(e["ultima"]["estado"] == "ok" and e["ultima"]["origen"] == "manual" and e["ultima"]["duracion_seg"] is not None, f"actualizacion manual termina: {e['ultima']}")
            ok(len(e["historial"]) >= 2 and e["pasos"], "historial de actualizaciones")
            ok((await c.get("/api/fc/cargas/plantilla", headers=H)).status_code == 200, "plantilla de carga semanal")
            ok((await c.get("/api/fc/perdidas/semanas", headers=H)).status_code == 200, "estado de semanas de ventas perdidas")

            # ---- reporteria ----
            # se simula una corrida del mes anterior para medir precision real
            from database import AsyncSessionLocal
            from forecast.models import ForecastCorrida, ForecastValor
            async with AsyncSessionLocal() as db:
                vieja = ForecastCorrida(usuario="prueba", ultimo_mes_cerrado=sumar_meses(ULT, -1), horizonte=12, series=1, vigente=False)
                db.add(vieja); await db.flush()
                db.add(ForecastValor(corrida_id=vieja.id, sku="REF-200", canal="Mayoreo", periodo=ULT, p10=3, p50=6, p90=9, metodo="suavizado"))
                await db.commit()
            from forecast.services import cache as _cache
            _cache.limpiar()
            for r in ("resumen", "precision", "inventario", "perdidas", "abc-xyz", "cumplimiento"):
                x = await c.get(f"/api/fc/reportes/{r}", headers=H)
                ok(x.status_code == 200 and x.json().get("lecturas"), f"reporte {r} con lecturas {x.text[:160]}")
            pr = (await c.get("/api/fc/reportes/precision", headers=H)).json()
            ok(pr["meses"] and pr["meses"][-1]["periodo"] == ULT, "precision real del ultimo mes cerrado")
            ok(pr["meses"][-1]["cobertura"] is not None, "cobertura del rango medida")
            rs = (await c.get("/api/fc/reportes/resumen", headers=H)).json()
            ok(len(rs["plan"]) == 12 and len(rs["historia"]) == 24 and "Mayoreo" in rs["canales"], "resumen con historia, plan y canales")
            # pesos y piezas juntos: lo facturado real y el plan a precio real de venta
            tot_h = sum(x["monto"] for x in rs["monto_historia"])
            from sqlalchemy import select as _sel, func as _fn
            from database import AsyncSessionLocal as _ASL2
            from forecast.models import Venta
            async with _ASL2() as _db:
                real_db = float((await _db.execute(_sel(_fn.sum(Venta.monto)).where(Venta.periodo >= rs["historia"][0]["periodo"], Venta.periodo <= ULT))).scalar() or 0)
            ok(abs(tot_h - real_db) < 1.0, f"resumen: pesos reales = monto facturado ({tot_h:.0f} vs {real_db:.0f})")
            ok(len(rs["historia_pesos"]) == 24 and len(rs["plan_pesos"]) == 12, "resumen trae historia y plan en pesos por canal")
            ok(abs(sum(sum(v for k, v in f.items() if k != "periodo") for f in rs["plan_pesos"]) - rs["totales"]["monto_plan_12m"]) < 1.0, "pesos por canal suman el plan valorizado")
            sm = (await c.get("/api/fc/forecast/series?orden=monto&por_pagina=50", headers=H)).json()
            ok(sm["series"] and all("monto_total" in x and "precio" in x for x in sm["series"]), "series trae pesos por serie")
            mt = [x["monto_total"] for x in sm["series"]]
            ok(mt == sorted(mt, reverse=True), "series ordenadas por pesos")
            sd2 = (await c.get("/api/fc/forecast/serie?sku=SEM-100", headers=H)).json()
            ok(sd2["precio"] > 0 and "monto" in sd2["historia"][-1] and "monto" in sd2["plan"][0], "detalle del SKU con pesos en historia y plan")
            cd = (await c.get("/api/fc/reportes/cumplimiento/detalle?canal=Mayoreo", headers=H)).json()
            ok(cd["canal"] == "Mayoreo" and "filas" in cd, "detalle de cumplimiento por canal")
            ax = (await c.get("/api/fc/reportes/abc-xyz", headers=H)).json()
            ok(len(ax["celdas"]) == 9 and sum(c_["skus"] for c_ in ax["celdas"]) >= 3, "matriz ABC-XYZ de 9 celdas")
            inv = (await c.get("/api/fc/reportes/inventario", headers=H)).json()
            ok(sum(c_["skus"] for c_ in inv["cubetas"]) >= 3, "cubetas de cobertura")
            ok(sum(inv["ss_evaluacion"].values()) >= 3, "evaluacion del stock de seguridad en el reporte de inventario")

            # ---- matriz margen-rotacion ----
            from forecast.models import Producto
            async with AsyncSessionLocal() as db:
                for sku_, costo_ in (("SEM-100", 400), ("REF-200", 900), ("REF-300", 300)):
                    p_ = await db.get(Producto, sku_); p_.costo = costo_
                await db.commit()
            from forecast.services import cache as _cache
            _cache.limpiar()   # se cambio la base por fuera de la API
            mg = (await c.get("/api/fc/reportes/margen", headers=H)).json()
            cu = {x["sku"]: x["cuadrante"] for x in mg["skus"]}
            ok(cu.get("SEM-100") == "estrella", f"SEM-100 (mucha venta, 60 % margen) es estrella {cu}")
            ok(cu.get("REF-200") == "volumen" or cu.get("REF-200") == "revisar", "REF-200 (10 % margen) queda en margen bajo")
            ok(cu.get("REF-300") == "joya", "REF-300 (poca venta, 70 % margen) es joya")
            ok(len(mg["cuadrantes"]) == 4 and mg["lecturas"], "reporte margen con 4 cuadrantes y lecturas")
            ok(mg["categorias"] and all("categoria" in x for x in mg["skus"]), "margen trae categorias para filtrar")
            mgc = (await c.get("/api/fc/reportes/margen?canal=Raiker tiendas", headers=H)).json()
            ok(mgc["canal"] == "Raiker tiendas" and all(x["sku"] != "SEM-100" for x in mgc["skus"]), "margen filtrado por canal")
            ok(any("estrella" in l for l in mg["lecturas"]), "lectura menciona estrellas en riesgo o no")
            cmp_ = (await c.get("/api/fc/forecast/compras?solo_estrellas=true", headers=H)).json()["filas"]
            ok([f_["sku"] for f_ in cmp_] == ["SEM-100"], "filtro solo estrellas en compras")
            tb = (await c.get("/api/fc/tablero", headers=H)).json()
            ok(tb["estrellas_en_riesgo"] and tb["estrellas_en_riesgo"][0]["sku"] == "SEM-100", "tablero avisa estrella en riesgo")

asyncio.run(main())
print("FALLAS:", fallas or "ninguna")
sys.exit(1 if fallas else 0)
