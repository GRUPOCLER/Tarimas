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
        "Usuario SAP OK", "Tipo de Item", "Tipo de Problema", "Tiempo Transcurrido en Dias", "Folio Entrega", "Tipo de Cliente"]
def fila(**k):
    base = {"Articulo": "EQA", "Nombre Articulo": "Equipo A", "Estatus OR": "Cerrado", "Fecha Creacion": datetime(2026, 11, 3), "Fecha Cierre": datetime(2026, 11, 13), "Piezas": 1,
            "Usuario SAP OK": "SERVICIO Y GARANTIA TSYG-CSM", "Tipo de Item": "Refacción", "Tipo de Problema": "DEFECTO DE FABRICA", "Tiempo Transcurrido en Dias": 10, "Tipo de Cliente": "CLIENTE PROMEDIO"}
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
    ok(c.get("renglones_de_servicio_fuera_del_reporte") == 1, "mano de obra fuera (su Cantidad es en pesos)")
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
    d = S.detalle_equipo(ors, ln, "eqa", desde="2026-01-01", hasta="2026-12-31")
    ok(d["atenciones"] == 5 and d["refacciones"][0]["item"] == "PIE1", "detalle de equipo")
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
        r = await cl.get("/api/syg-compras/equipo?sku=EQA&desde=2026-01-01&hasta=2026-12-31", headers=Hc); ok(r.json()["atenciones"] == 5, "detalle por API")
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
