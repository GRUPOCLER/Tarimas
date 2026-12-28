"""Reporte por sociedad, traspasos y compensacion entre sociedades. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_sociedades.py"""
import os, sys, asyncio, datetime as dt
os.environ["INV_SOCIEDAD_BASE"] = "Raiker"   # el test modela la base como Raiker; el valor por defecto real es ECOR
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from io import BytesIO
from openpyxl import load_workbook
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin, inventario_soc, inventario_xlsx, inventario_cons, inventario_rec
from services.permisos import usuario_actual
app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_soc.router, inventario_xlsx.router, inventario_cons.router, inventario_rec.router): app.include_router(r, prefix="/api/inventario")
quien = {"rol": "admin", "sub": "adm@x.com"}
async def fake(): return {"sub": quien["sub"], "rol": "usuario", "modulos": {"inventario": quien["rol"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    now = dt.datetime.now()
    async with AsyncSessionLocal() as s:
        # CA = almacen de Raiker, CB = almacen de ECOR (sociedad del conteo)
        s.add(M.InvConteo(id="CA", nombre="Raiker", alcance="x", estatus="cerrado", creado_por="a", fecha=now, tipo="ubicacion", sociedad=None))
        s.add(M.InvConteo(id="CB", nombre="ECOR", alcance="y", estatus="cerrado", creado_por="a", fecha=now, tipo="ubicacion", sociedad="ECOR"))
        for cid, cod in (("CA", "A1"), ("CB", "B1")): s.add(M.InvConteoUbic(id_conteo=cid, codigo=cod, bodega="B", estado="contada", ronda=1))
        L = lambda cid, cod, p, esp, con: s.add(M.InvConteoLinea(id_conteo=cid, codigo=cod, producto=p, producto_desc="d " + p, esperado=esp, contado=con, inesperado=esp == 0, veces=1))
        L("CA", "A1", "HK1", 10, 14)    # sobra 4 en Raiker
        L("CA", "A1", "HK2", 10, 7)     # falta 3 en Raiker
        L("CB", "B1", "HK1", 10, 6)     # falta 4 en ECOR (mismo producto -> compensable)
        L("CB", "B1", "TDK1", 0, 22)    # no encontrado (producto de TDK)
        for k, c in (("HK1", 10.0), ("HK2", 100.0), ("TDK1", 5.0)): s.add(M.InvCosto(producto=k, costo=c))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        P = "/api/inventario"
        quien["rol"] = "auditor"; chk((await c.get(P + "/conteos/CA/sociedades")).status_code == 403, "solo gestor"); quien["rol"] = "admin"
        d = (await c.get(P + "/conteos/CA/sociedades")).json(); chk([x["sociedad"] for x in d["sociedades"]] == ["Raiker"], f"un conteo base {[x['sociedad'] for x in d['sociedades']]}")
        r = d["sociedades"][0]; chk(r["total_inventario"] == 1100 and r["sobrantes"] == 40 and r["faltantes"] == -300 and r["absoluto"] == 340 and r["variacion"] == 0.3091 and r["confiabilidad"] == 0.6909, f"resumen {r['total_inventario']} {r['sobrantes']} {r['faltantes']} {r['variacion']}")
        # marcar TDK1 como de TDK Machinery (otras unidades de negocio)
        chk((await c.post(P + "/conteos/CB/sociedades/asignar", json={"sociedad": "TDK Machinery", "productos": "TDK1"})).json()["asignados"] == 1, "asignar")
        chk((await c.post(P + "/conteos/CB/sociedades/asignar", json={"texto": "HK9\tECOR\nHK8\tRaiker"})).json()["asignados"] == 1, "asignar pegado (la sociedad base solo quita marca)")
        d = (await c.get(P + "/consolidado/sociedades?ids=CA,CB")).json(); S = {x["sociedad"]: x for x in d["sociedades"]}
        chk(set(S) == {"Raiker", "ECOR", "TDK Machinery"}, f"sociedades {set(S)}")
        chk(S["ECOR"]["faltantes"] == -40 and S["ECOR"]["sobrantes"] == 0, f"ECOR {S['ECOR']['faltantes']}")
        chk(S["TDK Machinery"]["no_encontrados"][0]["codigo"] == "TDK1" and S["TDK Machinery"]["no_encontrados"][0]["cantidad"] == 22 and "B1" in S["TDK Machinery"]["no_encontrados"][0]["ubicacion"], "no encontrados")
        e = d["entre_sociedades"]["sugeridas"]; chk(len(e) == 1 and e[0]["producto"] == "HK1" and e[0]["sociedad_sobrante"] == "Raiker" and e[0]["sociedad_faltante"] == "ECOR" and e[0]["cantidad"] == 4 and e[0]["importe"] == 40, f"entre {e}")
        chk(len((await c.get(P + "/conteos/CA/sociedades")).json()["entre_sociedades"]["sugeridas"]) == 0, "un solo conteo no tiene con quien compensar")
        # aplicar la compensacion
        chk((await c.post(P + "/conteos/CA/sociedades/aplicar-compensacion", json={"ids": ["CA", "CB"], "items": [{"producto": "HK1", "sociedad_sobrante": "Raiker", "sociedad_faltante": "ECOR", "cantidad": 9}]})).status_code == 422, "no mas de lo disponible")
        r = await c.post(P + "/conteos/CA/sociedades/aplicar-compensacion", json={"ids": ["CA", "CB"], "folio": "TR-001", "items": [{"producto": "HK1", "sociedad_sobrante": "Raiker", "sociedad_faltante": "ECOR", "cantidad": 3}]}); chk(r.status_code == 200, f"aplicar {r.text}")
        d = (await c.get(P + "/consolidado/sociedades?ids=CA,CB")).json(); S = {x["sociedad"]: x for x in d["sociedades"]}
        chk(len(d["traspasos"]) == 2 and {t["tipo"] for t in d["traspasos"]} == {"entrada", "salida"} and all(t["folio"] == "TR-001" for t in d["traspasos"]), f"traspasos {d['traspasos']}")
        chk(S["Raiker"]["traspaso_entrada"] == 30 and S["Raiker"]["sobrante_ajustado"] == 10, f"Raiker ajustado {S['Raiker']['traspaso_entrada']} {S['Raiker']['sobrante_ajustado']}")
        chk(S["ECOR"]["traspaso_salida"] == 30 and S["ECOR"]["faltante_ajustado"] == -10, f"ECOR ajustado {S['ECOR']['faltante_ajustado']}")
        chk(d["entre_sociedades"]["sugeridas"][0]["cantidad"] == 1, "queda 1 por compensar")
        chk((await c.post(P + "/conteos/CA/sociedades/aplicar-compensacion", json={"ids": ["CA", "CB"], "items": [{"producto": "HK1", "sociedad_sobrante": "Raiker", "sociedad_faltante": "ECOR", "cantidad": 2}]})).status_code == 422, "ya solo queda 1")
        tid = d["traspasos"][0]["id"]; chk((await c.delete(P + f"/conteos/CA/traspasos/{tid}")).status_code == 200, "quitar traspaso")
        chk((await c.post(P + "/conteos/CA/traspasos", json={"sociedad": "ECOR", "tipo": "otro", "producto": "X", "cantidad": 1})).status_code == 422, "tipo valido")
        chk((await c.post(P + "/conteos/CA/traspasos", json={"sociedad": "ECOR", "tipo": "salida", "producto": "HK2", "cantidad": 1, "folio": "F9"})).status_code == 200, "traspaso manual")
        chk((await c.post(P + "/conteos/CB/sociedad", json={"sociedad": "Korei"})).json()["sociedad"] == "Korei", "sociedad del conteo")
        # conteo externo pegado de Excel (con encabezados como los del Excel de multisociedades)
        txt_ = "Número de artículo\tDescripción del artículo\tStock actualizado\tTotal Fisico\n001001363\tACEITE\t120\t100\nHK1\tMOTOR\t10\t13\nNUEVO\tX\t0\t5"
        r = await c.post(P + "/conteos-externos", json={"nombre": "TDK externo", "sociedad": "TDK Machinery", "texto": txt_}); chk(r.status_code == 200 and r.json()["renglones"] == 3, f"externo {r.text}")
        eid = r.json()["id"]
        d = (await c.get(P + f"/consolidado/sociedades?ids=CA,CB,{eid}")).json(); S = {x["sociedad"]: x for x in d["sociedades"]}
        chk("TDK Machinery" in S and S["TDK Machinery"]["sobrantes"] > 0, f"externo entra al calculo {list(S)}")
        chk(any(n["codigo"] == "NUEVO" for n in S["TDK Machinery"]["no_encontrados"]), "no encontrado del externo")
        fin = await c.get(P + f"/consolidado/final?ids=CA,CB,{eid}"); chk(fin.status_code == 200, f"consolida con el externo {fin.status_code}")
        chk((await c.post(P + "/conteos-externos", json={"nombre": "x", "texto": "A\tdos\t3"})).status_code == 422, "cantidad no numerica")
        chk((await c.post(P + "/conteos-externos", json={"nombre": "sin enc", "texto": "K1\t5\t7\tU1\nK2\t1\t1\tU2"})).json()["ubicaciones"] == 2, "sin encabezados: clave, sistema, contado, ubicacion")
        # archivo Excel como el de multisociedades: bloque de resumen arriba, encabezado en la fila 10, formulas con valor
        from openpyxl import Workbook
        w = Workbook(); a = w.active; a.title = "RAIKER"
        a.append(["Sociedad:"]); a.append(["Unidad de Negocio:", None, None, None, None, None, None, None, None, None, "Total SKU", 173])
        for _ in range(7): a.append([None])
        a.append(["Id. Lento Mov.", "Número de artículo", "Descripción del artículo", "Tipo", "UdM", " stock fisico", "Stock\nactualizado", "ALBERTO", "Total Fisico", "Diferencia"])
        a.append([None, "001001363", "ACEITE 100ML", None, "PZA", "120", 100, 6200, 6201, 6101]); a.append([None, "HK1", "MOTOR", None, "PZA", None, 10, None, 12, 2])
        b = w.create_sheet("BD"); b.append(["RAIKER 17-03-2026"]); b.append(["Número de artículo", "Descripción del artículo", "En stock"]); b.append(["X", "Y", 1])
        bio = BytesIO(); w.save(bio); bio.seek(0)
        files = {"archivo": ("m.xlsx", bio.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        h = await c.post(P + "/conteos-externos/hojas", files=files); chk(h.status_code == 200 and [x["hoja"] for x in h.json()["hojas"]] == ["RAIKER"] and h.json()["hojas"][0]["renglones"] == 2, f"hojas {h.text}")
        r = await c.post(P + "/conteos-externos/archivo", files=files, data={"hoja": "RAIKER", "nombre": "Raiker xlsx", "sociedad": "ECOR"}); chk(r.status_code == 200 and r.json()["renglones"] == 2, f"importa archivo {r.text}")
        async with AsyncSessionLocal() as s:
            ls = {l.producto: l for l in (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == r.json()["id"]))).scalars()}
            chk(ls["001001363"].esperado == 100 and ls["001001363"].contado == 6201 and ls["HK1"].contado == 12, "sistema = Stock actualizado, contado = Total Fisico")
        chk((await c.post(P + "/conteos-externos/archivo", files=files, data={"hoja": "BD", "nombre": "x"})).status_code == 422, "hoja sin conteo")
        x = await c.get(P + "/consolidado/resultados.xlsx?ids=CA,CB"); wb = load_workbook(BytesIO(x.content)); chk(x.status_code == 200 and "Sociedades resumen" in wb.sheetnames and "Comp entre sociedades" in wb.sheetnames and "No encontrados" in wb.sheetnames, f"excel {wb.sheetnames}")
        x = await c.get(P + "/conteos/CA/resultados.xlsx"); chk(x.status_code == 200, f"excel conteo {x.status_code}")
        # consolidado REAL: se crea un conteo con todo y las herramientas normales funcionan
        r = await c.post(P + "/consolidado/crear", json={"ids": ["CA", "CB", eid], "nombre": "Consolidado dic"}); chk(r.status_code == 200 and r.json()["id"].startswith("CON-") and r.json()["origenes"] == f"CA,CB,{eid}", f"crear consolidado {r.text[:200]}")
        kid = r.json()["id"]
        chk((await c.post(P + "/consolidado/crear", json={"ids": [kid, "CA"]})).status_code == 422, "no se reconsolida")
        chk(len((await c.get(P + "/conteos")).json()) >= 4, "aparece en la lista")
        quien["rol"] = "auditor"; chk(kid not in [x["id"] for x in (await c.get(P + "/conteos")).json()], "el auditor no ve consolidados"); quien["rol"] = "admin"
        f = (await c.get(P + f"/conteos/{kid}/final")).json(); fo = (await c.get(P + f"/consolidado/final?ids=CA,CB,{eid}")).json()
        chk(abs(f["valor"]["valor_sistema"] - fo["valor"]["valor_sistema"]) < 0.01 and abs(f["valor"]["valor_contado"] - fo["valor"]["valor_contado"]) < 0.01, f"final igual al consolidado en vivo {f['valor']['valor_sistema']} {fo['valor']['valor_sistema']}")
        d1 = (await c.get(P + f"/conteos/{kid}/sociedades")).json(); d2 = (await c.get(P + f"/consolidado/sociedades?ids=CA,CB,{eid}")).json()
        tot = lambda d: {x["sociedad"]: x["total_inventario"] for x in d["sociedades"] if x["total_inventario"]}   # los traspasos no se copian: solo comparo lo que hay en inventario
        chk(tot(d1) == tot(d2), f"sociedades iguales en la copia {tot(d1)} {tot(d2)}")
        chk(len(d1["entre_sociedades"]["sugeridas"]) >= 1, "compensacion entre sociedades en el consolidado real")
        # revisar capturas / reconteo sobre el consolidado: la ubicacion A1 vive en el
        ub = (await c.get(P + f"/conteos/{kid}/ubicacion/A1")); chk(ub.status_code == 200, f"ubicacion del consolidado {ub.status_code}")
        async with AsyncSessionLocal() as s2:
            chk(len((await s2.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == "CA"))).scalars().all()) == 2, "el original no se toco")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
