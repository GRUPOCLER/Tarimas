"""Pruebas de humo + flujo de Tarimas (Inventario y Operaciones, Recepcion y acomodo, Rehabilitados).
Uso: python harness.py <etiqueta>  -> corre todo, guarda /tmp/snap_<etiqueta>.json. Compara con: python harness.py --diff antes despues"""
import os, sys, io, re, json, asyncio, datetime as dt
REPO = os.environ.get("TARIMAS_REPO", "/home/claude/tarimas")
os.environ["DATABASE_URL"] = "postgresql://postgres@127.0.0.1:5544/tar_t"
os.environ.pop("ODOO_URL", None)
sys.path.insert(0, REPO)
import httpx
from fastapi import FastAPI

if len(sys.argv) >= 4 and sys.argv[1] == "--diff":
    a, b = (json.load(open(f"/tmp/snap_{x}.json")) for x in sys.argv[2:4])
    mal = [k for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
    for k in mal:
        print("DIFERENTE:", k); print("   antes  :", json.dumps(a.get(k), ensure_ascii=False)[:400]); print("   despues:", json.dumps(b.get(k), ensure_ascii=False)[:400])
    print(f"{len(a)} llamadas comparadas, {len(mal)} diferencias"); sys.exit(1 if mal else 0)

from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_rec, inventario_fin, inventario_xlsx, acomodo, recepcion, rehab
from services.permisos import usuario_actual
from services import inv_odoo

app = FastAPI()
for r, p in ((inventario.router, "inventario"), (inventario_rec.router, "inventario"), (inventario_fin.router, "inventario"), (inventario_xlsx.router, "inventario"),
             (acomodo.router, "acomodo"), (recepcion.router, "recepcion"), (rehab.router, "rehab")):
    app.include_router(r, prefix=f"/api/{p}")
ACTOR = {"rol": "admin"}
async def fake(): return {"sub": ACTOR.get("sub", "admin"), "rol": "admin" if ACTOR["rol"] == "admin" else "usuario", "modulos": {"inventario": "admin", "rehab": ACTOR["rol"]}}
app.dependency_overrides[usuario_actual] = fake

# Odoo simulado (solo lectura)
FECHA = dt.datetime(2026, 12, 8, 10, 0)
async def recibos_falsos(forzar=False):
    return ([{"picking": "WH/IN/001", "fecha": FECHA, "recibido_por": "ana", "almacen_id": None,
              "lineas": [{"clave": "EQ1", "nombre": "Equipo uno", "cantidad": 5}, {"clave": "EQ2", "nombre": "Equipo dos", "cantidad": 3}]}], "")
recepcion._recibos = recibos_falsos

def norm(o):
    s = json.dumps(o, ensure_ascii=False, sort_keys=True, default=str)
    s = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?", "<dt>", s)
    s = re.sub(r"CNT-[0-9A-F]{8}", "CNT-<id>", s)
    s = re.sub(r"\d{4}-\d{2}-\d{2}", "<d>", s)
    return json.loads(s)

SNAP = {}
FALLAS = []
CONSULTAS = {}
_n = [0]
from sqlalchemy import event
@event.listens_for(engine.sync_engine, "before_cursor_execute")
def _cuenta(conn, cur, stmt, params, ctx, many): _n[0] += 1
async def main(etq):
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.Usuario(usuario="admin", password_hash="x", rol="admin", activo=True))
        s.add(M.Usuario(usuario="aud@x.com", password_hash="x", rol="operador", activo=True)); await s.flush()
        s.add(M.UsuarioModulo(usuario="aud@x.com", modulo="inventario", rol="auditor"))
        cods = []
        for rack in (1, 2):
            for tr in ("01", "02"):
                for niv in ("01", "02", "03"):
                    cod = f"ADIS3R{rack}AC{tr}N{niv}"; cods.append(cod)
                    s.add(M.InvUbicacion(codigo=cod, bodega="ADIS", rack=str(rack), lado="A", tramo=tr, nivel=niv, zona="ORO" if rack == 1 else "BRONCE", capacidad=2, tipo="rack"))
        s.add(M.InvUbicacion(codigo="PISO1", bodega="", rack="", zona="", tipo="plano"))
        for i, (cod, sku, q) in enumerate([(cods[0], "EQ1", 3), (cods[0], "EQ2", 1), (cods[1], "EQ1", 2), (cods[6], "EQ3", 4), (cods[7], "EQ2", 2)]):
            s.add(M.InvExistencia(codigo=cod, producto=sku, producto_desc=f"Producto {sku}", cantidad=q, reservado=0))
        for sku, pe, al in (("EQ1", 20.0, 40.0), ("EQ2", 35.0, 60.0), ("EQ3", 10.0, 30.0)):
            s.add(M.CatalogoItem(sku=sku, descripcion=f"Producto {sku}", peso_unit=pe, lr_unit=50, an_unit=40, al_unit=al, m3_unit=0.1, cm_cant=0))
        s.add(M.ProdClase(sku="EQ1", clase="ORO", piezas_tarima=10)); s.add(M.ProdClase(sku="EQ2", clase="BRONCE"))
        s.add(M.InvNivelRack(bodega="ADIS", rack="*", nivel="*", alto_libre_cm=150, carga_max_kg=800, tarimas_max=2))
        s.add(M.CatalogoRefacciones(codigo_norm="EQ1", codigo="EQ1", division="FORESTAL", grupo="MOTOSIERRAS")); s.add(M.CatalogoRefacciones(codigo_norm="EQ2", codigo="EQ2", division="BOMBEO", grupo="MOTOBOMBAS"))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=60) as c:
        async def call(m, url, label=None, **kw):
            _n[0] = 0
            r = await c.request(m, url, **kw)
            k = re.sub(r"CNT-[0-9A-F]{8}", "CNT-<id>", label or f"{m} {url}")
            try: body = r.json()
            except Exception: body = {"_texto": r.text[:300]}
            SNAP[k] = {"status": r.status_code, "body": norm(body)}; CONSULTAS[k] = _n[0]
            if r.status_code >= 500 and "ODOO_URL" not in r.text: FALLAS.append(f"{k} -> {r.status_code} {r.text[:200]}")
            return r
        def ok(r, msg):
            if r.status_code >= 300: FALLAS.append(f"{msg}: {r.status_code} {r.text[:250]}")
            return r
        # ----- Inventario: lectura y conteo completo
        for u in ("/yo", "/usuarios", "/mapa", "/listar", "/listar/csv", "/filtros", "/producto?clave=EQ1", f"/ubicacion/{cods[0]}", "/sync", "/incidencias/opciones", "/conteos", "/comparar"):
            await call("GET", "/api/inventario" + u)
        r = ok(await call("POST", "/api/inventario/conteos", "crear conteo", json={"nombre": "Conteo prueba", "bodega": "ADIS", "solo_con_existencia": True}), "crear conteo"); cid = r.json()["id"]
        P = f"/api/inventario/conteos/{cid}"
        for u in ("", "/grupos", "/ubicaciones", f"/ubicacion/{cods[0]}", "/reporte", "/reporte/csv", "/totales-sku/csv", "/movimientos", "/mapa", f"/mapa/{cods[0]}", "/incidencias", "/final", "/no-esperados",
                  "/comprometido", "/reconteo-sku", "/firmas", "/anterior", "/reconteo/candidatos", "/reconteo/seguimiento", "/capturas/validar"):
            await call("GET", P + u, label=f"GET conteo{u}")
        ok(await call("POST", P + "/asignar", json={"email": "aud@x.com", "grupos": ["ADIS3R1 · ADIS"]}), "asignar")
        ub = (await c.get(P + "/ubicaciones?limite=500")).json()
        _t = (await c.get(P + "/ubicaciones?limite=5000")).json(); _p = (await c.get(P + "/ubicaciones?limite=5000&estado=pendiente")).json()
        assert len(_t) == len(ub) and all(x["estado"] in ("pendiente", "reconteo") for x in _p) and len(_p) == len(ub), (len(_t), len(_p), len(ub))
        lista = ub if isinstance(ub, list) else ub.get("ubicaciones", ub.get("items", []))
        for x in lista:
            cod = x["codigo"]; det = (await c.get(P + f"/ubicacion/{cod}")).json()
            lineas = det.get("lineas", [])
            ok(await call("POST", P + "/capturar", f"capturar {cod}", json={"codigo": cod, "lineas": [{"producto": l["producto"], "contado": l.get("esperado") or 0} for l in lineas], "confirmar": True}), f"capturar {cod}")
        for u in ("/reporte", "/final", "/ubicaciones?estado=contada", "/reconteo/candidatos"):
            await call("GET", P + u, label=f"GET conteo despues{u}")
        # ----- Reconteo de TODAS las areas (aunque cuadren) y reporte completo en Excel
        r = ok(await call("GET", P + "/reconteo/candidatos", "candidatos con dif"), "cand"); n_dif = len(r.json()["ubicaciones"])
        r = ok(await call("GET", P + "/reconteo/candidatos?todas=true", "candidatos todas"), "cand todas"); todas_ub = r.json()["ubicaciones"]
        assert len(todas_ub) >= max(n_dif, 1) and len(todas_ub) == len(lista), (n_dif, len(todas_ub), len(lista))
        r = ok(await call("POST", P + "/reconteo", "reconteo de una que cuadra", json={"codigos": [todas_ub[0]["codigo"]], "modo": "ciego"}), "reconteo todas"); assert r.json()["ubicaciones"] == 1
        r = ok(await call("POST", P + "/reconteo/cancelar", "cancelar reconteo", json={"todos": True, "motivo": "prueba de humo"}), "cancelar reco")
        r = ok(await call("GET", P + "/resultados.xlsx", "resultados xlsx"), "xlsx")
        from openpyxl import load_workbook
        assert r.content[:2] == b"PK", (r.status_code, r.content[:200]); wbx = load_workbook(io.BytesIO(r.content)); assert {"Resumen", "Diferencias", "Por ubicacion", "Por SKU", "Reconteos", "Sin contar"} <= set(wbx.sheetnames), wbx.sheetnames
        assert wbx["Por ubicacion"].max_row == len(lista) + 1, wbx["Por ubicacion"].max_row
        r = ok(await call("GET", P + "/final", "final con clasificacion"), "final"); cl = r.json()["clasificacion"]
        assert cl["disponible"] and {g["nombre"] for g in cl["por_division"]} >= {"FORESTAL", "BOMBEO"}, cl
        assert {g["nombre"] for g in cl["por_grupo"]} >= {"MOTOSIERRAS"}, cl["por_grupo"]
        sf = sum(g["faltante"] for g in cl["por_division"]); assert abs(sf - sum(g["faltante"] for g in cl["por_grupo"])) < 0.01
        ok(await call("GET", P + "/final/csv?seccion=division", "csv division"), "csv div"); ok(await call("GET", P + "/final/csv?seccion=grupo", "csv grupo"), "csv grupo")
        r = ok(await call("GET", P + "/dictamen.docx?unidad=Prueba&ciudad=Tlajomulco", "dictamen"), "dictamen"); assert r.content[:2] == b"PK", r.content[:100]
        from docx import Document as _D; _t = "\n".join(x.text for x in _D(io.BytesIO(r.content)).paragraphs); assert "Faltante F-AUD-010" in _t and "compensación de productos por familia" in _t, _t[:300]
        r = ok(await call("GET", P + "/analisis", "analisis"), "analisis"); an = r.json()
        assert an["titular"] and isinstance(an["hallazgos"], list) and isinstance(an["recomendaciones"], list), an
        r = await call("POST", P + "/analisis/claude", "analisis claude sin llave", json={}); assert r.status_code == 503, r.text
        ok(await call("POST", P + "/cerrar", json={}), "cerrar conteo")
        await call("GET", P, label="GET conteo cerrado")
        # ----- Acomodo / recepcion
        for u in ("/alcance", "/niveles", "/resumen", "/sugerir?sku=EQ1&piezas=10&capas=1", "/sugerir?sku=EQ2&piezas=3&capas=1", "/sugerir?sku=NOEXISTE"):
            await call("GET", "/api/acomodo" + u)
        await call("GET", "/api/recepcion/recibos"); await call("GET", "/api/recepcion/recibo?picking=WH/IN/001")
        await call("GET", "/api/recepcion/tarima?picking=WH/IN/001&sku=EQ1&n=1"); await call("GET", "/api/recepcion/tarima?picking=WH/IN/001&sku=EQ2&n=1")
        t = (await c.get("/api/recepcion/tarima?picking=WH/IN/001&sku=EQ1&n=1")).json()
        sug = t["sugerencia"]["opciones"][0]["codigo"]
        ok(await call("POST", "/api/recepcion/registrar", json={"picking": "WH/IN/001", "sku": "EQ1", "tarima_no": 1, "escaneada": sug}), "registrar sugerida")
        r = await call("POST", "/api/recepcion/registrar", "registrar distinta sin motivo", json={"picking": "WH/IN/001", "sku": "EQ2", "tarima_no": 1, "escaneada": cods[11]}); assert r.status_code == 409, r.text
        r = ok(await call("POST", "/api/recepcion/registrar", "registrar distinta", json={"picking": "WH/IN/001", "sku": "EQ2", "tarima_no": 1, "escaneada": cods[11], "motivo": "Ocupada"}), "registrar distinta")
        await call("GET", "/api/recepcion/tablero"); await call("GET", "/api/recepcion/recibos", label="GET recibos despues"); await call("GET", "/api/acomodo/resumen", label="GET resumen despues")
        await call("GET", "/api/acomodo/sugerir?sku=EQ1&piezas=10&capas=1", label="GET sugerir despues")
        ok(await call("POST", f"/api/recepcion/registros/{r.json()['id']}/avisar"), "avisar")
        # ----- Rehabilitados
        def xl(rows):
            from openpyxl import Workbook
            wb = Workbook(); ws = wb.active
            for x in rows: ws.append(x)
            b = io.BytesIO(); wb.save(b); return b.getvalue()
        H = ["Tarima", "Modelo", "Descripcion", "Cantidad", "Grado propuesto", "Unidad de negocio"]
        fila = lambda tar, mod, desc, cant, g, tipo="", folio="", un="ECOR": [tar, mod, desc, cant, g, un]
        rows = [H, fila("T1", "M1", "d", 1, "A"), fila("T1", "M2", "d", 1, "A"), fila("", "M3", "d", 1, "B")]
        r = await c.get("/api/rehab/plantilla"); assert r.status_code == 200
        from openpyxl import load_workbook as _lw
        _ws = _lw(io.BytesIO(r.content))["Relacion"]
        assert [x.value for x in _ws[1]] == ["Tarima", "Modelo", "Descripcion", "Cantidad", "Grado propuesto", "Unidad de negocio"], [x.value for x in _ws[1]]
        ACTOR["rol"] = "sy"
        r = await call("POST", "/api/rehab/envios/importar", "archivo sin columna de sociedad", files={"archivo": ("r.xlsx", xl([["Tarima", "Modelo", "Descripcion"], ["T1", "M1", "d"]]))}); assert r.status_code == 422 and "faltan columnas" in r.text.lower(), r.text
        r = await call("POST", "/api/rehab/envios/importar", "archivo sin columna modelo", files={"archivo": ("r.xlsx", xl([["Tarima", "Descripcion"], ["T1", "d"]]))}); assert r.status_code == 422, r.text
        ACTOR["rol"] = "almacen"
        r = await call("POST", "/api/rehab/envios/importar?confirmar=true", "almacen no puede importar", files={"archivo": ("r.xlsx", xl(rows))}); assert r.status_code == 403
        ACTOR["rol"] = "sy"
        malas = [H, fila("T1", "M1", "d", 1, "A", "", "", ""), fila("T1", "M2", "d", 1, "A", "Compra", "X", "Marte"), fila("T1", "", "d", 1, "A")]
        r = await call("POST", "/api/rehab/envios/importar", "importar sin origen", files={"archivo": ("r.xlsx", xl(malas))}); assert r.json()["total_errores"] == 3, r.json()
        ACTOR["rol"] = "admin"
        ACTOR["rol"] = "sy"
        r = ok(await call("POST", "/api/rehab/envios/importar?confirmar=true", "rehab importar", files={"archivo": ("r.xlsx", xl(rows))}), "rehab importar"); eid = r.json()["id"]
        ACTOR["rol"] = "almacen"
        for u in ("/plantilla", "/envios", f"/envios/{eid}", "/sugerir?grado=A", "/sugerir?grado=C", "/equipos", "/resumen", "/exportar"):
            if u != "/plantilla": await call("GET", "/api/rehab" + u)
        d = (await c.get(f"/api/rehab/envios/{eid}")).json(); eqs = [e for t in d["tarimas"] for e in t["equipos"]]
        from PIL import Image
        bi = io.BytesIO(); Image.new("RGB", (800, 600), (200, 30, 30)).save(bi, "JPEG")
        tk = next(e["tarima"] for e in eqs if e["tarima"]); sueltos = [e for e in eqs if not e["tarima"]]
        import routers.rehab as _rr
        _rr.EVIDENCIA_OBLIGATORIA = True      # modo estricto (variable de entorno): sin foto no se acepta
        r = await call("POST", "/api/rehab/recibir", "recibir sin foto", json={"equipos": [{"id": e["id"], "llego": True, "grado": "A"} for e in eqs if e["tarima"]], "motivo": "x"}); assert r.status_code == 422 and "foto" in r.text, r.text
        _rr.EVIDENCIA_OBLIGATORIA = False     # por defecto la foto es opcional: se puede aceptar sin ella
        r = await c.get("/api/rehab/validaciones"); assert r.status_code == 200
        ok(await call("POST", "/api/rehab/fotos", "evidencia tarima", data={"tarima": tk}, files={"archivo": ("f.jpg", bi.getvalue(), "image/jpeg")}), "evidencia")
        ok(await call("POST", "/api/rehab/fotos", "evidencia suelto", data={"equipo_id": str(sueltos[0]["id"])}, files={"archivo": ("f.jpg", bi.getvalue(), "image/jpeg")}), "evidencia suelto")
        ok(await call("POST", "/api/rehab/recibir", "rehab recibir tarima (ubicacion de la relacion)", json={"equipos": [{"id": e["id"], "llego": True, "grado": "A"} for e in eqs if e["tarima"]], "escaneada": cods[3], "motivo": "Indicacion del jefe de almacen"}), "rehab recibir")
        sueltos = [e for e in eqs if not e["tarima"]]
        s2 = (await c.get("/api/rehab/sugerir?grado=B")).json()["opciones"][0]["codigo"]
        ok(await call("POST", "/api/rehab/recibir", "rehab recibir suelto", json={"equipos": [{"id": sueltos[0]["id"], "llego": True, "grado": "B"}], "escaneada": s2}), "rehab recibir suelto")
        # ----- auditoria como testigo
        pend = (await c.get("/api/rehab/validaciones")).json(); assert pend["total"] == 3 and len(pend["grupos"]) == 2, pend
        SNAP["validaciones pendientes"] = norm({k: v for k, v in pend.items()})
        ids_t = [e["id"] for g in pend["grupos"] if g["tarima"] for e in g["equipos"]]; id_s = [e["id"] for g in pend["grupos"] if not g["tarima"] for e in g["equipos"]]
        r = await call("POST", "/api/rehab/validar", "almacen no valida", json={"ids": ids_t, "resultado": "ok"}); assert r.status_code == 403
        r = await call("GET", "/api/rehab/lista-precios", "precios sin validar"); assert r.json()["filas"] == [], r.json()
        r = await call("POST", "/api/rehab/salida", "salida sin validar", data={"ids": str(id_s[0]), "motivo": "Baja", "tipo_doc": "factura", "folio_doc": "F-9"}, files={"archivo": ("f.pdf", b"%PDF-1.4 x", "application/pdf")}); assert r.status_code == 409 and "valida" in r.text, r.text
        ACTOR.update(rol="auditor", sub="admin")      # mismo usuario que recibio: no puede ser su testigo
        r = await call("POST", "/api/rehab/validar", "auditor no valida lo que el recibio", json={"ids": ids_t, "resultado": "ok"}); assert r.status_code == 403
        ACTOR.update(rol="auditor", sub="aud@x.com")
        r = await call("POST", "/api/rehab/validar", "diferencia sin nota", json={"ids": id_s, "resultado": "diferencia"}); assert r.status_code == 422
        ok(await call("POST", "/api/rehab/validar", "validar tarima", json={"ids": ids_t, "resultado": "ok"}), "validar tarima")
        ok(await call("POST", "/api/rehab/validar", "reportar diferencia", json={"ids": id_s, "resultado": "diferencia", "nota": "La serie no coincide"}), "diferencia")
        r = await call("GET", "/api/rehab/validaciones?estado=diferencia", "lista con diferencia"); assert r.json()["total"] == 1
        r = await call("POST", "/api/rehab/recibir", "auditor no recibe", json={"equipos": [{"id": 1, "llego": True, "grado": "A"}]}); assert r.status_code == 403
        ok(await call("POST", "/api/rehab/validar", "revalidar tras corregir", json={"ids": id_s, "resultado": "ok", "nota": "corregido"}), "revalidar")
        assert (await c.get("/api/rehab/validaciones")).json()["total"] == 0
        r = await call("PUT", f"/api/rehab/equipos/{id_s[0]}/grado", "auditor no cambia grado", json={"grado": "A", "motivo": "x"}); assert r.status_code == 403
        ACTOR.update(rol="almacen", sub="admin")
        ok(await call("PUT", f"/api/rehab/equipos/{id_s[0]}/grado", "cambio de grado reabre la validacion", json={"grado": "A", "motivo": "ajuste"}), "grado")
        assert (await c.get("/api/rehab/validaciones")).json()["total"] == 1
        ACTOR.update(rol="auditor", sub="aud@x.com")
        ok(await call("POST", "/api/rehab/validar", "validar de nuevo", json={"ids": id_s, "resultado": "ok"}), "validar de nuevo")
        ACTOR.update(rol="almacen", sub="admin")
        # fotos + lista comercial
        r = ok(await call("POST", "/api/rehab/fotos", "foto tarima", data={"tarima": tk, "nota": "llego con cinta"}, files={"archivo": ("f.jpg", bi.getvalue(), "image/jpeg")}), "foto tarima"); fid = r.json()["id"]
        ok(await call("POST", "/api/rehab/fotos", "foto equipo suelto", data={"equipo_id": str(sueltos[0]["id"])}, files={"archivo": ("f.jpg", bi.getvalue(), "image/jpeg")}), "foto suelto")
        r = await call("POST", "/api/rehab/fotos", "foto invalida", data={"tarima": tk}, files={"archivo": ("x.txt", b"nada", "text/plain")}); assert r.status_code == 400, r.text
        r = await call("POST", "/api/rehab/fotos", "foto sin destino", files={"archivo": ("f.jpg", bi.getvalue(), "image/jpeg")}); assert r.status_code == 422
        await call("GET", f"/api/rehab/fotos?tarima={tk}", "GET fotos tarima")
        r = await c.get(f"/api/rehab/fotos/{fid}?mini=true"); assert r.status_code == 200 and r.content[:2] == b"\xff\xd8"
        ACTOR["rol"] = "comercial"
        # lista de precios con cruce a Odoo simulado
        await call("GET", "/api/rehab/lista-precios", "lista precios sin odoo")
        async def desc_falsa(claves): return {"M1": ("M1", "Equipo M1 (nombre en Odoo)")}
        inv_odoo.descripciones_odoo = desc_falsa; inv_odoo.configurado = lambda: True
        r = await call("GET", "/api/rehab/lista-precios", "lista precios con odoo"); lp = r.json()
        assert lp["odoo_conectado"] and lp["sin_odoo"] == 2 and lp["filas"][0]["descripcion"] == "Equipo M1 (nombre en Odoo)", lp
        r = await c.get("/api/rehab/lista-precios/exportar"); assert r.status_code == 200, r.text
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(r.content)); ws = wb["Lista de precios"]
        assert [x.value for x in ws[1]] == ["Codigo", "Descripcion", "Cantidad", "Clasificacion", "Precio de venta"]
        ws["E2"] = 12345.5; ws["E3"] = "$1,000"; bi2 = io.BytesIO(); wb.save(bi2)
        r = ok(await call("POST", "/api/rehab/precios/importar", "importar precios", files={"archivo": ("p.xlsx", bi2.getvalue())}), "importar precios"); assert r.json()["guardados"] == 2 and r.json()["sin_precio_en_archivo"] == 1, r.json()
        r = await call("PUT", "/api/rehab/precios", "precio invalido", json={"items": [{"codigo": "M1", "clasificacion": "A", "precio": "abc"}]}); assert r.status_code == 422
        ok(await call("PUT", "/api/rehab/precios", "precio manual", json={"items": [{"codigo": "M3", "clasificacion": "A", "precio": "500"}]}), "precio manual")
        r = await call("GET", "/api/rehab/lista-precios", "lista precios con precios"); lp = r.json(); assert [f["precio"] for f in lp["filas"]] == [12345.5, 1000.0, 500.0] and lp["sin_precio"] == 0, lp
        SNAP["excel precios"] = [[str(v) for v in row] for row in load_workbook(io.BytesIO((await c.get("/api/rehab/lista-precios/exportar")).content))["Lista de precios"].iter_rows(values_only=True)]
        r = await call("DELETE", f"/api/rehab/fotos/{fid}", "comercial no borra fotos"); assert r.status_code == 403
        ACTOR["rol"] = "almacen"
        ok(await call("DELETE", f"/api/rehab/fotos/{fid}", "borrar foto"), "borrar foto")
        await call("GET", "/api/rehab/equipos", label="GET rehab equipos despues"); await call("GET", "/api/rehab/resumen", label="GET rehab resumen despues")
        await call("GET", "/api/acomodo/sugerir?sku=EQ1&piezas=10&capas=1", label="GET sugerir con rehabilitados"); await call("GET", "/api/recepcion/tablero", label="GET tablero con rehabilitados")
        # ----- reimportar: el ID evita duplicados
        ACTOR["rol"] = "sy"
        async def imp(rows, label):
            r = await call("POST", "/api/rehab/envios/importar?confirmar=true", label, files={"archivo": ("r.xlsx", xl(rows))})
            ok(r, label); return r.json()
        j = await imp(rows, "reimportar el mismo archivo ya recibido"); assert (j["nuevos"], j["actualizados"], j["ya_recibidos"]) == (0, 0, 3), j
        sin_serie = [H, fila("T9", "M9", "Sin serie", 2, "B"), fila("", "M8", "Otro sin serie", "", "A")]
        j = await imp(sin_serie, "carga sin serie ni ID"); assert (j["nuevos"], j["actualizados"]) == (3, 0), j
        sin_serie[1][4] = "A"
        j = await imp(sin_serie, "recarga sin serie ni ID"); assert (j["nuevos"], j["actualizados"]) == (0, 3), j
        con_id = [["ID"] + H, ["ECOR-1"] + fila("T7", "M7", "d1", "", "A"), ["ECOR-2"] + fila("", "M7", "d2", "", "B")]
        j = await imp(con_id, "carga con ID"); assert (j["nuevos"], j["actualizados"]) == (2, 0), j
        con_id[1][3] = "descripcion corregida"; con_id[1][5] = "C"; con_id.append(["ECOR-3"] + fila("", "M6", "d3", "", "AA"))
        j = await imp(con_id, "recarga con ID (1 nueva, 2 se actualizan)"); assert (j["nuevos"], j["actualizados"]) == (1, 2), j
        eq7 = [e for e in (await c.get("/api/rehab/equipos?estado=por_recibir&q=M7")).json()["equipos"]]
        assert len(eq7) == 2 and {e["descripcion"] for e in eq7} == {"descripcion corregida", "d2"} and {e["id_carga"] for e in eq7} == {"ECOR-1", "ECOR-2"}, eq7
        con_id.append(["ECOR-3"] + fila("", "M6", "d3", "", "AA"))
        r = await call("POST", "/api/rehab/envios/importar?confirmar=true", "ID repetido en el archivo", files={"archivo": ("r.xlsx", xl(con_id))}); assert r.status_code == 422
        j = (await c.post("/api/rehab/envios/importar", files={"archivo": ("r.xlsx", xl(con_id[:3]))})).json(); assert j["confirmado"] is False and j["muestra"][0]["accion"] == "actualizar", j
        assert (await c.get("/api/rehab/lista-precios")).status_code == 403
        # ----- comercial no recibe ni da salidas; autocompletar ubicacion; salida con factura
        ACTOR["rol"] = "comercial"
        r = await call("POST", "/api/rehab/recibir", "comercial no recibe", json={"equipos": [{"id": 1, "llego": True, "grado": "A"}]}); assert r.status_code == 403
        r = await call("GET", "/api/rehab/equipos", "comercial consulta stock"); assert r.status_code == 200 and r.json()["equipos"][0]["unidad_negocio"] == "ECOR"
        ACTOR["rol"] = "sy"
        r = await call("POST", "/api/rehab/salida", "sy no da salidas", data={"ids": "1", "motivo": "Baja", "tipo_doc": "factura", "folio_doc": "F-1"}, files={"archivo": ("f.pdf", b"%PDF-1.4 x", "application/pdf")}); assert r.status_code == 403
        ACTOR["rol"] = "almacen"
        r = await call("GET", f"/api/rehab/ubicaciones?q={cods[4][-8:].lower()}&grado=A", "autocompletar ubicacion"); assert r.json()["opciones"], r.json()
        r = await call("GET", "/api/rehab/ubicaciones?q=zz", "autocompletar sin coincidencias"); assert r.json()["opciones"] == []
        uno = (await c.get("/api/rehab/equipos?estado=ubicado")).json()["equipos"]
        ids = ",".join(str(e["id"]) for e in uno[:2])
        pdf = ("f.pdf", b"%PDF-1.4 respaldo", "application/pdf")
        r = await call("POST", "/api/rehab/salida", "salida sin archivo", data={"ids": ids, "motivo": "Baja", "tipo_doc": "factura", "folio_doc": "F-1"}); assert r.status_code == 422, r.text
        r = await call("POST", "/api/rehab/salida", "salida archivo invalido", data={"ids": ids, "motivo": "Baja", "tipo_doc": "factura", "folio_doc": "F-1"}, files={"archivo": ("x.exe", b"MZ nada", "application/octet-stream")}); assert r.status_code == 400, r.text
        r = await call("POST", "/api/rehab/salida", "salida sin folio", data={"ids": ids, "motivo": "Baja", "tipo_doc": "factura", "folio_doc": ""}, files={"archivo": pdf}); assert r.status_code == 422, r.text
        r = ok(await call("POST", "/api/rehab/salida", "salida con factura (2 equipos)", data={"ids": ids, "motivo": "Baja", "tipo_doc": "factura", "folio_doc": "F-123"}, files={"archivo": pdf}), "salida"); did = r.json()["documento"]
        r = await call("POST", "/api/rehab/salida", "salida repetida", data={"ids": ids, "motivo": "Baja", "tipo_doc": "factura", "folio_doc": "F-123"}, files={"archivo": pdf}); assert r.status_code == 409
        r = await c.get(f"/api/rehab/documentos/{did}"); assert r.status_code == 200 and r.content.startswith(b"%PDF")
        await call("GET", f"/api/rehab/documentos/{did}/info", "info documento")
        sal = (await c.get("/api/rehab/equipos?estado=salido")).json()["equipos"]; assert len(sal) == 2 and all(e["salida_doc_id"] == did and e["salida_ref"] == "F-123" for e in sal), sal
        ACTOR["rol"] = "admin"
        # foto opcional: se acepta una tarima sin evidencia
        ACTOR.update(rol="almacen", sub="admin")
        pr = (await c.get("/api/rehab/equipos?estado=por_recibir&q=M6")).json()["equipos"][0]
        s3 = (await c.get("/api/rehab/sugerir?grado=AA")).json()["opciones"][0]["codigo"]
        r = ok(await call("POST", "/api/rehab/recibir", "recibir sin foto (opcional)", json={"equipos": [{"id": pr["id"], "llego": True, "grado": "AA"}], "escaneada": s3}), "recibir sin foto"); assert r.json()["recibidos"] == 1
        ACTOR["rol"] = "admin"
        # ----- valor por tarima y venta con descuento / folio de factura
        ACTOR["rol"] = "comercial"
        disp = (await call("GET", "/api/rehab/venta/disponibles", "venta: disponibles")).json()["equipos"]; assert len(disp) >= 1, disp
        a, b = disp[0], None
        ok(await call("PUT", "/api/rehab/precios", "venta: quitar precio", json={"items": [{"codigo": a["modelo"], "clasificacion": a["grado"], "precio": ""}]}), "quitar precio")
        r = await call("POST", "/api/rehab/venta", "venta sin precio de lista", data={"ids": str(a["id"]), "tipo_doc": "factura", "folio_doc": "FV-0"}); assert r.status_code == 409 and "precio" in r.text, r.text
        ok(await call("PUT", "/api/rehab/precios", "venta: precio de lista", json={"items": [{"codigo": a["modelo"], "clasificacion": a["grado"], "precio": "1000"}]}), "precio")
        vt = (await call("GET", "/api/rehab/valor-tarimas", "valor por tarima")).json(); assert vt["total"] >= 1000 and all(t["equipos"] for t in vt["filas"]), vt
        if b:
            r = await call("POST", "/api/rehab/venta", "venta sin precio de lista", data={"ids": str(b["id"]), "tipo_doc": "factura", "folio_doc": "FV-0"}); assert r.status_code == 409 and "precio" in r.text, r.text
        ia = str(a["id"])
        r = await call("POST", "/api/rehab/venta", "venta sin folio", data={"ids": ia, "tipo_doc": "factura", "folio_doc": ""}); assert r.status_code == 422, r.text
        r = await call("POST", "/api/rehab/venta", "venta descuento invalido", data={"ids": ia, "descuento_pct": "150", "tipo_doc": "factura", "folio_doc": "FV-1"}); assert r.status_code == 422, r.text
        r = await call("POST", "/api/rehab/venta", "venta archivo invalido", data={"ids": ia, "tipo_doc": "factura", "folio_doc": "FV-1"}, files={"archivo": ("x.exe", b"MZ nada", "application/octet-stream")}); assert r.status_code == 400, r.text
        ACTOR["rol"] = "sy"
        ACTOR["rol"] = "auditor"
        r = await call("POST", "/api/rehab/venta", "auditor no vende", data={"ids": ia, "tipo_doc": "factura", "folio_doc": "FV-1"}); assert r.status_code == 403
        ACTOR["rol"] = "sy"
        assert (await call("GET", "/api/rehab/venta/disponibles", "sy ve disponibles para vender")).status_code == 200
        r = await call("POST", "/api/rehab/venta/cancelar", "sy no cancela ventas", json={"folio": "X", "tipo": "factura", "motivo": "no autorizado"}); assert r.status_code == 403
        ACTOR["rol"] = "comercial"
        r = ok(await call("POST", "/api/rehab/venta", "venta con 10% y solo folio", data={"ids": ia, "descuento_pct": "10", "tipo_doc": "factura", "folio_doc": "FV-1", "cliente": "Cliente X"}), "venta"); assert r.json()["total"] == 900.0 and r.json()["documento"] is None, r.json()
        r = await call("POST", "/api/rehab/venta", "venta repetida con archivo", data={"ids": ia, "tipo_doc": "nota_venta", "folio_doc": "NV-1"}, files={"archivo": pdf}); assert r.status_code == 409, r.text
        r = await call("POST", "/api/rehab/venta", "venta repetida", data={"ids": ia, "tipo_doc": "factura", "folio_doc": "FV-1"}); assert r.status_code == 409
        vs = (await call("GET", "/api/rehab/ventas", "historial de ventas")).json()["ventas"]; assert vs[0]["folio"] == "FV-1" and vs[0]["total"] == 900.0 and vs[0]["total_lista"] == 1000.0 and vs[0]["cliente"] == "Cliente X", vs
        hh = (await c.get(f"/api/rehab/equipos/{ia}/historial")).json()["historial"]; assert any(x["accion"] == "VENTA" for x in hh), hh
        c2 = next((x for x in disp[1:] if (x["modelo"], x["grado"]) == (a["modelo"], a["grado"])), None)
        if c2:
            r = ok(await call("POST", "/api/rehab/venta", "venta a precio de lista con factura adjunta", data={"ids": str(c2["id"]), "tipo_doc": "factura", "folio_doc": "FV-2"}, files={"archivo": pdf}), "venta con archivo"); assert r.json()["total"] == 1000.0 and r.json()["documento"], r.json()
        ACTOR["rol"] = "almacen"
        r = await call("POST", "/api/rehab/salida", "salida con motivo venta se rechaza", data={"ids": "1", "motivo": "Venta", "tipo_doc": "factura", "folio_doc": "F-5"}, files={"archivo": pdf}); assert r.status_code == 422 and "pestana venta" in r.text.lower(), r.text
        # ----- cancelar venta: solo admin o gerente comercial
        ACTOR["rol"] = "comercial"
        r = await call("POST", "/api/rehab/venta/cancelar", "comercial no cancela", json={"folio": "FV-1", "tipo": "factura", "motivo": "error de captura"}); assert r.status_code == 403, r.text
        ACTOR["rol"] = "almacen"
        r = await call("POST", "/api/rehab/venta/cancelar", "almacen no cancela", json={"folio": "FV-1", "tipo": "factura", "motivo": "error de captura"}); assert r.status_code == 403, r.text
        ACTOR["rol"] = "gerente_comercial"
        r = await call("POST", "/api/rehab/venta/cancelar", "cancelar sin motivo", json={"folio": "FV-1", "tipo": "factura", "motivo": "x"}); assert r.status_code == 422, r.text
        r = await call("POST", "/api/rehab/venta/cancelar", "cancelar folio inexistente", json={"folio": "NOPE", "tipo": "factura", "motivo": "error de captura"}); assert r.status_code == 404, r.text
        ok(await call("PUT", "/api/rehab/precios", "gerente comercial captura precios", json={"items": [{"codigo": a["modelo"], "clasificacion": a["grado"], "precio": "1000"}]}), "precio gerente")
        r = ok(await call("POST", "/api/rehab/venta/cancelar", "gerente cancela venta", json={"folio": "FV-1", "tipo": "factura", "motivo": "error de captura"}), "cancelar venta"); assert r.json()["regresados"] == 1, r.json()
        assert not (await call("GET", "/api/rehab/ventas", "ventas tras cancelar")).json()["ventas"]
        e1 = next(x for x in (await c.get("/api/rehab/equipos?estado=ubicado")).json()["equipos"] if x["id"] == a["id"]); assert e1["estado"] == "ubicado" and not e1["salida_ref"], e1
        hh = (await c.get(f"/api/rehab/equipos/{a['id']}/historial")).json()["historial"]; assert any(x["accion"] == "CANCELAR_VENTA" for x in hh), hh
        ok(await call("POST", "/api/rehab/venta", "se puede volver a vender", data={"ids": str(a["id"]), "tipo_doc": "factura", "folio_doc": "FV-3"}), "revender")
        ACTOR["rol"] = "admin"
        # ----- alta manual sin tipo ni folio de movimiento
        ACTOR["rol"] = "almacen"
        r = await call("POST", "/api/rehab/equipos", "alta manual sin folio", json={"bulto": "suelto", "unidad_negocio": "ECOR", "equipos": [{"modelo": "ZZ1", "descripcion": "x", "grado": "B", "cantidad": 1}], "escaneada": ""}); assert r.status_code != 500 and "folio" not in r.text.lower(), r.text
        ub_b = (await c.get("/api/rehab/sugerir?grado=B")).json()["opciones"][0]["codigo"]
        r = await call("POST", "/api/rehab/equipos", "alta manual sin sociedad se rechaza", json={"bulto": "suelto", "equipos": [{"modelo": "ZZ2", "descripcion": "x", "grado": "B", "cantidad": 1}], "escaneada": ub_b}); assert r.status_code == 422 and "unidad" in r.text.lower(), r.text
        ok(await call("POST", "/api/rehab/equipos", "alta manual con sociedad", json={"bulto": "suelto", "unidad_negocio": "ECOR", "equipos": [{"modelo": "ZZ2", "descripcion": "x", "grado": "B", "cantidad": 1}], "escaneada": ub_b}), "alta con sociedad")
        from sqlalchemy import text as _t
        async with engine.begin() as _c:
            await _c.execute(_t("UPDATE rehab_equipos SET unidad_negocio = '' WHERE modelo = 'ZZ2'"))
        ns = next(x for x in (await c.get("/api/rehab/equipos?q=ZZ2")).json()["equipos"]); assert ns["unidad_negocio"] == "", ns
        assert (await c.get("/api/rehab/equipos?sin_sociedad=true")).json()["equipos"], "sin_sociedad"
        assert (await c.get("/api/rehab/resumen")).json()["sin_sociedad"] >= 1
        ACTOR["rol"] = "sy"
        r = await call("PUT", "/api/rehab/unidad", "asignar sociedad invalida", json={"ids": [ns["id"]], "unidad": "Marte"}); assert r.status_code == 422
        ACTOR["rol"] = "comercial"
        r = await call("PUT", "/api/rehab/unidad", "comercial no asigna sociedad", json={"ids": [ns["id"]], "unidad": "ECOR"}); assert r.status_code == 403
        ACTOR["rol"] = "almacen"
        r = await call("PUT", "/api/rehab/unidad", "almacen no asigna sociedad (es de SyG)", json={"ids": [ns["id"]], "unidad": "ECOR"}); assert r.status_code == 403
        ACTOR["rol"] = "sy"
        r = ok(await call("PUT", "/api/rehab/unidad", "SyG asigna sociedad", json={"ids": [ns["id"]], "unidad": "ECOR"}), "asignar sociedad"); assert r.json()["actualizados"] == 1
        r = await call("PUT", "/api/rehab/unidad", "SyG no cambia sociedad ya asignada", json={"ids": [ns["id"]], "unidad": "Korei"}); assert r.status_code == 403
        ACTOR["rol"] = "admin"
        ok(await call("PUT", "/api/rehab/unidad", "admin cambia sociedad", json={"ids": [ns["id"]], "unidad": "Korei"}), "admin cambia")
        for rol in ("sy", "almacen", "comercial"):
            ACTOR["rol"] = rol
            assert (await call("GET", "/api/rehab/bitacora", "bitacora denegada a " + rol)).status_code == 403
        ACTOR["rol"] = "gerente_comercial"
        b = (await call("GET", "/api/rehab/bitacora", "bitacora gerente comercial")).json()["registros"]
        acc = {x["accion"] for x in b}; assert {"VENTA", "CANCELAR_VENTA", "SOCIEDAD", "UBICADO", "PRECIOS"} <= acc, acc
        assert any(x["accion"] == "PRECIOS" and "->" in x["detalle"] for x in b)
        assert all(x["usuario"] for x in b)
        assert (await call("GET", "/api/rehab/bitacora?accion=SOCIEDAD&q=ZZ2", "bitacora filtrada")).json()["registros"]
        assert not (await call("GET", "/api/rehab/bitacora?desde=2999-01-01", "bitacora fecha futura")).json()["registros"]
        assert "fecha,usuario" in (await call("GET", "/api/rehab/bitacora/exportar", "bitacora csv")).json()["csv"]
        # SY vende pero no ve ni asigna la lista de precios
        ACTOR["rol"] = "sy"
        for ruta in ("/api/rehab/lista-precios", "/api/rehab/lista-precios/exportar", "/api/rehab/valor-tarimas"):
            r = await call("GET", ruta, "sy sin lista de precios " + ruta); assert r.status_code == 403, (ruta, r.status_code)
        r = await call("PUT", "/api/rehab/precios", "sy no captura precios", json={"items": []}); assert r.status_code == 403
        ACTOR["rol"] = "admin"
        # ----- una tarima no mezcla sociedades; una factura es de una sola sociedad
        ACTOR["rol"] = "sy"
        mez = [H, fila("TX", "M1", "d", 1, "A", un="ECOR"), fila("TX", "M2", "d", 1, "A", un="Korei")]
        r = await call("POST", "/api/rehab/envios/importar", "tarima con dos sociedades", files={"archivo": ("r.xlsx", xl(mez))}); assert r.json()["total_errores"] == 2 and "mezcla sociedades" in r.text, r.json()
        ok_ = [H, fila("TY", "M1", "d", 1, "A", un="ECOR"), fila("TY", "M2", "d", 1, "A", un="ECOR"), fila("TZ", "M3", "d", 1, "A", un="Korei")]
        r = await call("POST", "/api/rehab/envios/importar", "tarimas de una sociedad cada una", files={"archivo": ("r.xlsx", xl(ok_))}); assert r.json()["total_errores"] == 0, r.json()
        ACTOR["rol"] = "comercial"
        assert all("unidad" in x for x in (await call("GET", "/api/rehab/venta/disponibles", "disponibles con sociedad")).json()["equipos"])
        assert all("unidades" in t for t in (await call("GET", "/api/rehab/valor-tarimas", "valor tarimas con sociedad")).json()["filas"])
        ACTOR["rol"] = "admin"
    json.dump(SNAP, open(f"/tmp/snap_{etq}.json", "w"), ensure_ascii=False, indent=1, sort_keys=True)
    json.dump(CONSULTAS, open(f"/tmp/consultas_{etq}.json", "w"), ensure_ascii=False, indent=1, sort_keys=True)
    print(f"{len(SNAP)} llamadas, {len(FALLAS)} fallas, {sum(CONSULTAS.values())} consultas SQL en total")
    for f in FALLAS: print("  FALLA:", f)
    sys.exit(1 if FALLAS else 0)
asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "x"))
