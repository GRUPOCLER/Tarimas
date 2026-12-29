"""Servicio y Garantia para Compras: limpieza de la base, reporte (incidencias, 80/20), validacion contra catalogos y permisos.
DATABASE_URL="postgresql://postgres@127.0.0.1:5544/tar_t" python3 tests/test_syg_compras.py"""
import asyncio, io, os, sys
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from openpyxl import Workbook
import main
from sqlalchemy import delete
from database import AsyncSessionLocal, engine, Base
from models.models import Usuario, UsuarioModulo, CatalogoItem, CatalogoRefacciones, SygOR, SygLinea, SygCarga
from services.auth import hashear_password
from services import syg_compras as S

fallas = []
def ok(c, m):
    if not c: fallas.append(m); print("FALLA:", m)

COLS = ["Articulo", "Nombre Articulo", "Cantidad", "Descripcion", "Estatus OR", "Fecha Cierre", "Fecha Creacion", "ID Llamada", "Importe antes IVA", "Item", "Piezas",
        "Usuario SAP OK", "Tipo de Item", "Tipo de Problema", "Tiempo Transcurrido en Dias", "Folio Entrega", "Tipo de Cliente", "Nombre Cliente", "Estado Origen", "Resolucion"]
def fila(**k):
    base = {"Articulo": "EQA", "Nombre Articulo": "Equipo A", "Estatus OR": "Cerrado", "Fecha Creacion": datetime(2026, 11, 3), "Fecha Cierre": datetime(2026, 11, 13), "Piezas": 1,
            "Usuario SAP OK": "SERVICIO Y GARANTIA TSYG-CSM", "Tipo de Item": "Refacción", "Tipo de Problema": "DEFECTO DE FABRICA", "Tiempo Transcurrido en Dias": 10, "Tipo de Cliente": "CLIENTE PROMEDIO", "Nombre Cliente": "CLIENTE UNO", "Estado Origen": "VERACRUZ", "Resolucion": "SE CAMBIA\nPIEZA   Y SE PRUEBA"}
    base.update(k); return [base.get(c) for c in COLS]

def libro():
    wb = Workbook(); ws = wb.active; ws.append(COLS)
    # EQA: 5 ORs (80/20: domina); PIE1 se usa en 4 y PIE2 en 1; EQB 1 OR; EQC 1 OR con equipo mal escrito (EQAA)
    for i in range(1, 6):
        ws.append(fila(**{"ID Llamada": 100 + i, "Item": "PIE1", "Descripcion": "Pieza uno", "Cantidad": 2, "Importe antes IVA": 20, "Folio Entrega": 5000 + i}))
    ws.append(fila(**{"ID Llamada": 101, "Item": "PIE2", "Descripcion": "Pieza dos", "Cantidad": 1, "Importe antes IVA": 50, "Folio Entrega": 5001}))
    ws.append(fila(**{"ID Llamada": 101, "Item": "PIE2", "Descripcion": "Pieza dos", "Cantidad": 1, "Importe antes IVA": 50, "Folio Entrega": 5001}))   # duplicado exacto
    ws.append(fila(**{"ID Llamada": 101, "Item": "ARM-2", "Descripcion": "PUESTA EN MARCHA CLASE B", "Cantidad": 1000, "Importe antes IVA": 1000, "Tipo de Item": "Concepto de Taller (Servicio)", "Folio Entrega": 5002}))
    ws.append(fila(**{"ID Llamada": 101, "Item": "THI200L", "Descripcion": "THINNER 1RA.", "Cantidad": 3, "Importe antes IVA": 75, "Folio Entrega": 5003}))   # insumo
    ws.append(fila(**{"ID Llamada": 103, "Item": "TAP-ACE", "Descripcion": "TAPON DE ACEITE P/EQUIPO", "Cantidad": 1, "Importe antes IVA": 15, "Folio Entrega": 5010}))      # refaccion real, no insumo
    ws.append(fila(**{"ID Llamada": 104, "Item": "CUB-1", "Descripcion": "CUBIERTA DEL VOLANTE", "Cantidad": 1, "Importe antes IVA": 15, "Folio Entrega": 5011}))        # refaccion real
    ws.append(fila(**{"ID Llamada": 102, "Item": "CTALLER", "Descripcion": "MATERIAL DE CONSUMO", "Cantidad": 350, "Importe antes IVA": 9000, "Folio Entrega": 5004}))
    ws.append(fila(**{"ID Llamada": 200, "Articulo": "EQB", "Nombre Articulo": "Equipo B", "Item": "PIE3", "Descripcion": "Pieza tres", "Cantidad": 1, "Importe antes IVA": 30, "Piezas": "4/10", "Folio Entrega": 6000,
                      "Tipo de Problema": "REVISION FUNCIONAMIE"}))
    ws.append(fila(**{"ID Llamada": 300, "Articulo": "EQAA ", "Item": "PIEX9", "Descripcion": "Pieza mal capturada", "Cantidad": 1, "Importe antes IVA": 10, "Folio Entrega": 7000, "Estatus OR": "Abierto", "Fecha Cierre": None}))
    ws.append(fila(**{"ID Llamada": 301, "Articulo": "EQB", "Estatus OR": "Cancelado", "Fecha Cierre": None, "Item": "PIE3", "Descripcion": "Pieza tres", "Cantidad": 9, "Importe antes IVA": 90, "Folio Entrega": 7001}))
    ws.append(fila(**{"ID Llamada": 400, "Articulo": "EQB", "Item": None, "Cantidad": None, "Piezas": 4425513408, "Tipo de Problema": None}))     # cabecera sin refacciones, piezas = folio
    ws.append(["Total", None, 738731] + [None] * (len(COLS) - 3))                                                       # renglon de Total
    ws.append([]); ws.append(["No se han aplicado filtros"])
    b = io.BytesIO(); wb.save(b); return b.getvalue()

async def run():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as db:
        for t in (SygLinea, SygOR, SygCarga):
            await db.execute(delete(t))
        await db.execute(delete(UsuarioModulo).where(UsuarioModulo.usuario.in_(("t_sg", "t_sc", "t_sx"))))
        await db.execute(delete(Usuario).where(Usuario.usuario.in_(("t_sg", "t_sc", "t_sx"))))
        await db.execute(delete(CatalogoItem).where(CatalogoItem.sku.in_(("EQA", "EQB", "PIE1", "PIE2"))))
        await db.execute(delete(CatalogoRefacciones).where(CatalogoRefacciones.codigo_norm.in_(("PIE3", "PIEX8"))))
        for u in ("t_sg", "t_sc", "t_sx"):
            db.add(Usuario(usuario=u, password_hash=hashear_password("Clave1234"), rol="operador", activo=True, nombre_display=u))
        db.add(UsuarioModulo(usuario="t_sg", modulo="compras_syg", rol="gerente"))
        db.add(UsuarioModulo(usuario="t_sc", modulo="compras_syg", rol="compras"))
        db.add(UsuarioModulo(usuario="t_sx", modulo="embarques", rol="gerente"))
        db.add(CatalogoItem(sku="EQA", descripcion="Equipo A")); db.add(CatalogoItem(sku="EQB", descripcion="Equipo B"))
        db.add(CatalogoItem(sku="PIE1", descripcion="Pieza uno", linea="refaccion")); db.add(CatalogoItem(sku="PIE2", descripcion="OTRA COSA DISTINTA", linea="refaccion"))
        db.add(CatalogoRefacciones(codigo_norm="PIE3", codigo="PIE3", descripcion="Pieza tres")); db.add(CatalogoRefacciones(codigo_norm="PIEX8", codigo="PIEX8", descripcion="Pieza equis"))
        await db.commit()
    # --- limpieza (sin base de datos) ---
    ors, ln, cal = S.limpiar(S.leer_xlsx(libro()))
    c = cal["conteos"]
    ok(c.get("filas_sin_id_o_totales_descartadas") == 3, f"Total, renglon vacio y nota descartados {c}")
    ok(c.get("renglones_duplicados_descartados") == 1, "duplicado exacto descartado")
    ok(c.get("renglones_de_servicio_guardados_aparte") == 1, "mano de obra aparte (su Cantidad es en pesos)")
    ok(c.get("insumos_de_taller_reclasificados_a_consumible") == 1, "thinner pasa a consumible")
    ok(c.get("servicios_o_genericos_que_no_son_refaccion") == 1, "CTALLER no es refaccion")
    ok(ors[300]["equipo"] == "EQAA" and ors[200]["problema"] == "REVISIÓN DE FUNCIONAMIENTO" and ors[400]["problema"] == "SIN CLASIFICAR", "equipo normalizado y problema completado")
    r = S.reporte(ors, ln, desde="2026-01-01", hasta="2026-12-31")
    k = r["kpis"]
    ok(k["ors"] == 9 and k["canceladas"] == 1 and k["abiertas"] == 1 and k["cerradas"] == 7, f"estatus {k}")
    ok(abs(k["tasa_cierre"] - 7 / 8) < 1e-3, "tasa de cierre = cerradas / (total - canceladas), como el reporte original")
    ok(r["equipos"][0]["equipo"] == "EQA" and r["equipos"][0]["atenciones"] == 5, f"EQA es el de mayor incidencia {r['equipos'][0]}")
    ok(r["refacciones"][0]["item"] == "PIE1" and r["refacciones"][0]["unidades"] == 10 and r["refacciones"][0]["ors"] == 5, "PIE1: 10 piezas en 5 ORs")
    ok(all(x["item"] != "PIE3" or x["unidades"] == 1 for x in r["refacciones"]), "la OR cancelada no suma refacciones")
    ok(r["refacciones"][0]["clase"] == "A" and r["equipos"][0]["clase"] == "A", "clase A 80/20")
    ok(any(x["item"] == "THI200L" for x in r["consumibles"]), "consumibles aparte")
    ok(c.get("insumos_de_taller_reclasificados_a_consumible") == 1 and {x["item"] for x in r["refacciones"]} >= {"TAP-ACE", "CUB-1"}, "tapon de aceite y cubierta siguen siendo refacciones")
    ok(r["pendientes_total"] == 1 and r["pendientes"][0]["or"] == 300, "pendientes (OR abierta con su refaccion)")
    ok(k["equipos_distintos"] == 3 and k["ors_sin_equipo"] == 0, f"productos distintos {k}")
    ok(S.reporte(ors, ln, desde="2026-01-01", hasta="2026-12-31", fallas=True)["kpis"]["ors"] == 8, "solo fallas excluye lo sin clasificar")
    p = S.producto(ors, ln, "eq-a", desde="2026-01-01", hasta="2026-12-31")           # el codigo se acepta con guion y en minusculas
    kp = p["kpis"]
    ok(p["encontrado"] and p["equipo"] == "EQA" and kp["ors_asignadas"] == 5 and kp["atenciones"] == 5 and kp["cerradas"] == 5, f"ficha: ORs {kp}")
    ok(kp["dias_prom"] == 10 and kp["dias_mediana"] == 10 and kp["dias_p90"] == 10 and kp["dias_max"] == 10, "tiempos de cierre")
    ok(kp["lugar"] == 1 and kp["de_productos"] == 3 and kp["clase"] == "A", f"lugar en el 80/20 {kp['lugar']} {kp['de_productos']} {kp['clase']}")
    ok(p["causas"][0]["problema"] == "DEFECTO DE FÁBRICA" and p["causas"][0]["ors"] == 5 and p["causas"][0]["dias_prom"] == 10, "tipos de falla con dias")
    rf = {x["item"]: x for x in p["refacciones"]}
    ok(rf["PIE1"]["unidades"] == 10 and rf["PIE1"]["ors"] == 5 and rf["PIE1"]["pct_atenciones"] == 1.0 and rf["PIE2"]["unidades"] == 1 and "THI200L" not in rf, f"refacciones de la ficha {rf.keys()}")
    ok(p["servicios"][0]["item"] == "PUESTA EN MARCHA CLASE B" and p["servicios"][0]["importe"] == 1000 and p["servicios"][0]["ors"] == 1, "servicio realizado (mano de obra) aparte de las piezas")
    ok(p["consumibles"][0]["item"] == "THI200L", "consumibles de la ficha")
    ok(sum(h["ors"] for h in p["histograma_dias"]) == 5 and p["histograma_dias"][1]["ors"] == 5, "histograma de dias")
    ok(len(p["ors"]) == 5 and p["ors"][0]["resolucion"] == "SE CAMBIA PIEZA Y SE PRUEBA" and p["ors"][0]["estado"] == "VERACRUZ", "lista de ORs con resolucion limpia")
    ok(S.producto(ors, ln, "EQB", desde="2026-01-01", hasta="2026-12-31")["kpis"]["canceladas"] == 1, "cancelada no es atencion")
    ok([b["equipo"] for b in S.buscar(ors, "eqa")][:2] == ["EQA", "EQAA"] and S.buscar(ors, "equipo b")[0]["equipo"] == "EQB", "buscador por codigo y por nombre")
    ok(S.buscar(ors, "eqaaa")[0]["equipo"] == "EQAA" and S.buscar(ors, "eqaaa")[0]["parecido"] is True, "buscador sugiere el codigo mas parecido")
    ok(S.producto(ors, ln, "NOEXISTE")["encontrado"] is False, "producto inexistente")
    r2 = S.reporte(ors, ln, "2026-01-01", "2026-12-31")
    k2 = r2["kpis"]
    ok(k2["dias_mediana"] == 10 and k2["pct_cerradas_30d"] == 1.0 and k2["pct_defecto"] is not None, f"KPIs de decision {k2}")
    ok(all("perfil" in e and len(e["tendencia"]) == 6 for e in r2["equipos"]) and all(x["xyz"] in "XYZ" for x in r2["refacciones"]), "perfil de productos y XYZ de refacciones")
    ok(any(m["dias_prom"] == 10 for m in r2["por_mes"]), "dias de cierre por mes")
    ok(len(r2["curva_equipos"]) == r2["equipos_total"] and abs(r2["curva_equipos"][-1] - 1) < 1e-3 and sum(h["ors"] for h in r2["histograma_dias"]) == k2["cerradas"], "curva de concentracion e histograma de dias")
    # --- alertas de captura: siguen contando, pero se marcan para revisar ---
    sin = S.reporte(ors, ln, "2026-01-01", "2026-12-31")
    al = S.alertas_por_item(ln)
    ok(all("revisar" in x for x in sin["refacciones"]), "toda refaccion trae su lista de alertas")
    atip = [l["item"] for l in ln if l["tipo"] == "refaccion" and l["cantidad"] > 100]
    ok(all("cant_atipica" in al.get(i, []) for i in atip), f"cantidad atipica marcada {atip}")
    uni_sin = sum(x["unidades"] for x in sin["refacciones"])
    cat = S.reporte(ors, ln, "2026-01-01", "2026-12-31", refs_cat={"PIE1": "OTRA COSA DISTINTA"})
    ok(abs(sum(x["unidades"] for x in cat["refacciones"]) - uni_sin) < 1e-6 and cat["kpis"]["ors"] == sin["kpis"]["ors"], "marcar alertas NO cambia ninguna cifra")
    rc = {x["item"]: x for x in cat["refacciones"]}
    ok(any("no está en el catálogo" in t for t in rc["PIE2"]["revisar"]) and any("no coincide" in t for t in rc["PIE1"]["revisar"]), f"catalogo marca fuera y descripcion distinta {rc['PIE2']['revisar']} {rc['PIE1']['revisar']}")
    ok(cat["kpis"]["refs_con_alerta"] >= 2 and 0 < cat["kpis"]["pct_piezas_con_alerta"] <= 1, "KPI de refacciones con alerta")
    ok(all("revisar" in x for x in cat["refacciones_de_equipos_a"]) and all("revisar" in x for x in S.producto(ors, ln, "EQA", refs_cat={"PIE1": "X"})["refacciones"]), "alertas en equipos A y en la ficha")
    ok(any("sin_cantidad" in l["alerta"] for l in ln) == (cal["conteos"].get("renglones_sin_cantidad_tomados_como_1", 0) + cal["conteos"].get("renglones_cantidad_cero_o_negativa", 0) > 0), "renglones sin cantidad marcados")
    # --- API ---
    tr = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as cl:
        async def H(u):
            r = await cl.post("/api/auth/login", json={"usuario": u, "password": "Clave1234"}); return {"Authorization": "Bearer " + r.json()["token"]}
        Hg, Hc, Hx = await H("t_sg"), await H("t_sc"), await H("t_sx")
        f = {"archivo": ("base.xlsx", libro(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        ok((await cl.post("/api/syg-compras/cargar", headers=Hx, files=f)).status_code == 403, "sin modulo no entra")
        ok((await cl.post("/api/syg-compras/cargar", headers=Hc, files=f)).status_code == 403, "compras consulta pero no carga")
        ok((await cl.get("/api/syg-compras/resumen", headers=Hg)).json().get("vacio") is True, "sin carga: vacio")
        r = await cl.post("/api/syg-compras/cargar", headers=Hg, files=f); ok(r.status_code == 200 and r.json()["ors"] == 9, f"carga {r.text[:200]}")
        r = await cl.post("/api/syg-compras/cargar", headers=Hg, files={"archivo": ("x.xlsx", b"no es excel", "application/octet-stream")}); ok(r.status_code == 400, "archivo invalido")
        r = await cl.get("/api/syg-compras/resumen?desde=2026-01-01&hasta=2026-12-31", headers=Hc); j = r.json()
        ok(r.status_code == 200 and j["kpis"]["ors"] == 9 and j["equipos"][0]["equipo"] == "EQA", "compras ve el reporte")
        r = await cl.get("/api/syg-compras/producto?sku=eqa&desde=2026-01-01&hasta=2026-12-31", headers=Hc); j = r.json()
        ok(r.status_code == 200 and j["kpis"]["atenciones"] == 5 and j["catalogo"]["en_catalogo"] and j["catalogo"]["descripcion"] == "Equipo A", f"ficha por API {r.text[:200]}")
        ok((await cl.get("/api/syg-compras/producto?sku=EQAA", headers=Hc)).json()["catalogo"]["en_catalogo"] is False, "producto mal capturado: fuera de catalogo")
        ok([x["equipo"] for x in (await cl.get("/api/syg-compras/buscar?q=eq", headers=Hc)).json()][0] == "EQA", "buscador por API")
        ok((await cl.get("/api/syg-compras/producto?sku=ZZZ", headers=Hx)).status_code == 403, "sin modulo no consulta")
        r = await cl.get("/api/syg-compras/validacion", headers=Hc); v = r.json()
        ok(r.status_code == 200 and [e["codigo"] for e in v["equipos_fuera_de_catalogo"]] == ["EQAA"] and v["equipos_fuera_de_catalogo"][0]["sugerido"] == "EQA", f"equipo mal capturado con sugerencia {v.get('equipos_fuera_de_catalogo')}")
        ok(any(x["codigo"] == "PIEX9" and x["sugerido"] == "" or x["codigo"] == "PIEX9" for x in v["refacciones_fuera_de_catalogo"]), "refaccion fuera de catalogo")
        ok(any(x["codigo"] == "PIE2" for x in v["descripcion_distinta"]), "descripcion distinta al catalogo")
        ok(not any(x["codigo"] == "PIE3" for x in v["refacciones_fuera_de_catalogo"]), "refaccion del maestro SAP si esta en catalogo")
        r = await cl.get("/api/syg-compras/exportar?que=equipos", headers=Hc); ok(r.status_code == 200 and "EQA" in r.text and r.text.startswith("\ufeff"), "CSV de equipos")
        r = await cl.get("/api/syg-compras/estado", headers=Hg); ok(r.json()["cargada"] and r.json()["calidad"]["conteos"], "estado con calidad")
    async with AsyncSessionLocal() as db:
        for t in (SygLinea, SygOR, SygCarga):
            await db.execute(delete(t))
        await db.execute(delete(UsuarioModulo).where(UsuarioModulo.usuario.in_(("t_sg", "t_sc", "t_sx"))))
        await db.execute(delete(Usuario).where(Usuario.usuario.in_(("t_sg", "t_sc", "t_sx"))))
        await db.execute(delete(CatalogoItem).where(CatalogoItem.sku.in_(("EQA", "EQB", "PIE1", "PIE2"))))
        await db.execute(delete(CatalogoRefacciones).where(CatalogoRefacciones.codigo_norm.in_(("PIE3", "PIEX8"))))
        await db.commit()
    print("FALLAS:", fallas or "ninguna")

asyncio.run(run())

# ---- Tickets Korei ----
from services import syg_tickets as T
from services.syg_compras import norm_ticket
assert norm_ticket(" kmx011338 ") == "KMX011338" and norm_ticket("KMX16810") == "" and norm_ticket("KMX00000") == "" and norm_ticket("KMX000 (P") == ""
csv_ok = ("Ticket #,Cliente,Distribuidor,Factura Equipo,Fecha Creación Raw,Modelo Equipo,Descripción,Nombre Estatus Web,Centro de Servicio,Clasificación de Centro,Fecha Cierre Raw\n"
          "KMX000001,Juan,D1,F1,2026-01-05 10:00:00,HKS-140,falla,Cierre del proceso,KOREI GDL,Centros de Servicio KOREI,2026-01-20 10:00:00\n"
          "kmx000002,Ana,ELIGE UN DISTRIBUIDOR...,F2,2026-01-06 10:00:00,FORTE750XT,x,Abierto,Raiker Pue,Centro de Servicio Raiker,\n"
          "KMX000003,Z,D3,F3,0000-00-00 00:00:00,H,y,Abierto,T,Centro de Servicio Autorizado,\n"
          "KMX000004,Y,D3,F4,2026-02-01 10:00:00,H,y,Cierre del proceso,T,Centro de Servicio Autorizado,2026-01-01 10:00:00\n"
          "KMX000005,Y,D3,F4,2026-03-01 10:00:00,H,y,Abierto,T,Centro de Servicio Autorizado,\n").encode("utf-8")
tk, cal = T.leer(csv_ok)
assert set(tk) == {"KMX000001", "KMX000002", "KMX000004", "KMX000005"}, set(tk)
assert cal["conteos"]["sin_fecha_creacion"] == 1 and cal["conteos"]["distribuidor_sin_elegir"] == 1 and cal["conteos"]["cierre_antes_de_creacion"] == 1
assert tk["KMX000002"]["distribuidor"] == "" and tk["KMX000004"]["cierre"] is None and tk["KMX000001"]["modelo"] == "HKS140"
assert "cliente" not in tk["KMX000001"] and "descripcion" not in tk["KMX000001"]
assert T.leer(csv_ok.replace(b",", b";"))[0].keys() == tk.keys()                       # separador ;
ors_t = {1: {"id": 1, "ticket": "KMX000001"}, 2: {"id": 2, "ticket": "KMX000001"}, 3: {"id": 3, "ticket": "KMX999999"}, 4: {"id": 4, "ticket": ""}}
r = T.reporte(tk, ors_t)
k = r["kpis"]
assert (k["tickets"], k["cerrados"], k["con_or"], k["sin_or"]) == (4, 1, 1, 3) and k["tasa_cierre"] == 0.25 and k["dias_mediana"] == 15.0
assert (k["ors_con_ticket"], k["ors_sin_ticket"], k["ors_ticket_no_encontrado"], k["sin_distribuidor"]) == (3, 1, 1, 1)
assert r["por_mes"][-1].get("incompleto") and {c["clasificacion"] for c in r["por_clasificacion"]} == {"Centros de Servicio KOREI", "Centro de Servicio Raiker", "Centro de Servicio Autorizado"}
try:
    T.leer(b"a,b\n1,2\n"); assert False
except ValueError:
    pass
print("tickets OK")

v = T.validar_cruce(tk, {1: {"id": 1, "ticket": "KMX000001"}, 2: {"id": 2, "ticket": "KMX000001"}, 3: {"id": 3, "ticket": "KMX999999"}, 4: {"id": 4, "ticket": ""}, 5: {"id": 5, "ticket": "KMX000000"}})
assert (v["ors_ligadas"], v["ors_sin_folio"], v["folios_no_encontrados"], v["ors_no_ligadas"], v["tickets_con_varias_ors"], v["tickets_sin_or"]) == (2, 1, 2, 2, 1, 3), v
assert {x["folio"]: x["fuera_de_rango"] for x in v["no_encontrados"]} == {"KMX999999": True, "KMX000000": True}
print("validacion cruce OK")

v2 = T.validar_cruce(tk, {1: {"id": 1, "ticket": "KMX000001", "problema": "DEFECTO DE FÁBRICA"}, 2: {"id": 2, "ticket": "", "problema": "DEFECTO DE FÁBRICA", "estatus": "Cerrado", "equipo": "X", "creada": datetime(2026, 1, 1)},
                       3: {"id": 3, "ticket": "", "problema": "REHABILITACIÓN"}, 4: {"id": 4, "ticket": "", "problema": "ENSAMBLE"}})
assert (v2["ors_deben_traer_ticket"], v2["ors_deben_sin_folio"], v2["ors_internas_sin_folio"]) == (2, 1, 2) and v2["deben_sin_folio_lista"][0]["or"] == 2, v2
print("politica de captura OK")

from datetime import datetime as _dt
_o = lambda i, og, pr, tk="", gr="cerrado", rs="se repara bien": {"id": i, "origen": og, "problema": pr, "ticket": tk, "grupo": gr, "resolucion": rs, "estatus": "Cerrado", "equipo": "X", "creada": _dt(2026, 1, i)}
pol = S.politica({1: _o(1, "DIST-TIKET", "DEFECTO DE FÁBRICA", "KMX000001"), 2: _o(2, "IVAN AGUILAR NOVOA", "DEFECTO DE FÁBRICA", "KMX000002"), 3: _o(3, "INT", "DEFECTO DE FÁBRICA"),
                  4: _o(4, "CF-TICKET", "DEFECTO DE FÁBRICA", ""), 5: _o(5, "INT", "REHABILITACIÓN", rs=""), 6: _o(6, "", "ENSAMBLE", gr="abierto", rs=""), 7: _o(7, "DEV-ECOM", "DVM A SYG")})
cr = {r["regla"]: r["ors"] for r in pol["reglas"]}
assert cr == {"origen_no_estandar": 2, "tipo_no_corresponde": 1, "falta_ticket": 2, "cerrada_sin_resolucion": 1}, cr     # 3 por tipo y falta_ticket (INT con defecto exige ticket)
assert pol["variante_dist_tiket"] == 1 and pol["ors_con_observacion"] == 5
print("politica por origen OK")

tkc = {"KMX000001": {"ticket": "KMX000001", "modelo": "HKS140", "distribuidor": "FERRETERIA LOPEZ SA DE CV", "creado": _dt(2026, 3, 10, 9), "cierre": _dt(2026, 3, 20), "estatus": "Cierre del proceso"},
       "KMX000002": {"ticket": "KMX000002", "modelo": "FORTE750XT", "distribuidor": "D", "creado": _dt(2026, 3, 10), "cierre": None, "estatus": "Abierto"}}
oc = lambda i, tk, eq, cl, gr, cr: {"id": i, "ticket": tk, "equipo": eq, "cliente": cl, "origen": "DIST-TIKET", "grupo": gr, "estatus": gr.title(), "creada": cr}
co = T.coherencia(tkc, {1: oc(1, "KMX000001", "HKS140", "FERRETERIA LOPEZ", "cerrado", _dt(2026, 3, 11)),
                        2: oc(2, "KMX000001", "FORTE750XT", "AGRO DEL BAJIO", "abierto", _dt(2026, 3, 1)),
                        3: oc(3, "KMX000002", "FORTE750XT", "D", "cerrado", _dt(2026, 3, 12)), 4: oc(4, "", "X", "Y", "abierto", _dt(2026, 3, 12))})
cc = {r["regla"]: r["ors"] for r in co["reglas"]}
assert co["ors_ligadas"] == 3 and cc == {"modelo_distinto": 1, "distribuidor_distinto": 1, "or_antes_del_ticket": 1, "ticket_cerrado_or_abierta": 1, "or_cerrada_ticket_abierto": 1}, (co["ors_ligadas"], cc)
print("coherencia OR-ticket OK")
