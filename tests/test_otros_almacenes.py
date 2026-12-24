"""Conteo de almacenes que no son PT. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_otros_almacenes.py"""
import os, sys, asyncio, datetime as dt
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin, inventario_agr, inventario_otros
from services.permisos import usuario_actual

app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_agr.router, inventario_otros.router): app.include_router(r, prefix="/api/inventario")
quien = {"rol": "admin", "sub": "adm@x.com"}
async def fake(): return {"sub": quien["sub"], "rol": "usuario", "modulos": {"inventario": quien["rol"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
LARGA = "ALM-MER/Stock/PASILLO-MUY-LARGO-NUMERO-1/ESTANTE-12/NIVEL-3-A"
LARGA2 = "ALM-MER/Stock/PASILLO-MUY-LARGO-NUMERO-2/ESTANTE-12/NIVEL-3-A"   # mismos ultimos 40 caracteres que LARGA
async def _cat(): return [
    {"nombre": "ALMACEN PASO DEL TORO", "codigo": "ALM-PT", "tipo": "almacen", "id": 1, "activo": True},
    {"nombre": "ALMACEN MERIDA", "codigo": "ALM-MER", "tipo": "almacen", "id": 2, "activo": True},
    {"nombre": "ALMACEN PUEBLA", "codigo": "ALM-PUE", "tipo": "almacen", "id": 3, "activo": True},
    {"nombre": "ARCHIVADO", "codigo": "ARC", "tipo": "almacen", "id": 4, "activo": False},
    {"nombre": "MELI", "codigo": "", "tipo": "ubicacion", "id": 9, "activo": True}]
Q = {"on": True}
async def _ex(alm, incluir_vacias=False):
    if not Q["on"]: raise RuntimeError("Odoo caido")
    f = [{"codigo": "MER-A1", "ubicacion": "ALM-MER/Stock/A1", "clave": "HKEM3", "nombre": "Motosierra", "cantidad": 5, "reservado": 0},
         {"codigo": "MER-A1", "ubicacion": "ALM-MER/Stock/A1", "clave": "HKEM3", "nombre": "Motosierra", "cantidad": 2, "reservado": 0},   # mismo producto en otro quant: se suma
         {"codigo": "MER-A1", "ubicacion": "ALM-MER/Stock/A1", "clave": "RLM650", "nombre": "Motor", "cantidad": 3, "reservado": 1},
         {"codigo": LARGA, "ubicacion": LARGA, "clave": "P1", "nombre": "Uno", "cantidad": 1, "reservado": 0},
         {"codigo": LARGA2, "ubicacion": LARGA2, "clave": "P2", "nombre": "Dos", "cantidad": 4, "reservado": 0},
         {"codigo": "OTR-B1", "ubicacion": "ALM-MER/Stock/B1", "clave": "P3", "nombre": "Tres", "cantidad": 9, "reservado": 0}]
    return {"filas": f, "vacias": [{"codigo": "MER-VACIA", "ubicacion": "ALM-MER/Stock/V"}] if incluir_vacias else []}
inventario_agr.O.catalogo_almacenes = _cat
inventario_otros.O.existencias_almacen = _ex

async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.Usuario(usuario="adm@x.com", password_hash="x", rol="admin", activo=True))
        s.add(M.InvUbicacion(codigo="ADISR1AC01N01", bodega="Bodega 01", zona="ORO", x=10, y=10, ancho=20, alto=20))   # plano de PT
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        P = "/api/inventario/otros-almacenes"
        j = (await c.get(P)).json(); chk([a["nombre"] for a in j["almacenes"]] == ["ALMACEN MERIDA", "ALMACEN PUEBLA"], f"lista sin PT ni archivados ni ubicaciones: {[a['nombre'] for a in j['almacenes']]}")
        r = (await c.post(P + "/resumen", json={"almacen": "ALM-MER"})).json(); chk(r["ubicaciones"] == 4 and r["productos"] == 5 and r["piezas"] == 24 and r["con_existencia"] == 4, f"resumen {r}")
        r = (await c.post(P + "/resumen", json={"almacen": "ALM-MER", "incluir_vacias": True})).json(); chk(r["ubicaciones"] == 5 and r["con_existencia"] == 4, f"vacias {r}")
        r = (await c.post(P + "/resumen", json={"almacen": "ALM-MER", "prefijo": "MER-"})).json(); chk(r["ubicaciones"] == 1, f"prefijo {r}")
        chk((await c.post(P + "/resumen", json={"almacen": "ALM-PT"})).status_code == 422, "PT rechazado")
        chk((await c.post(P + "/resumen", json={"almacen": "NO EXISTE"})).status_code == 422, "almacen desconocido")
        chk((await c.post(P + "/resumen", json={})).status_code == 422, "sin almacen")
        r = await c.post(P + "/conteo", json={"almacen": "ALMACEN MERIDA", "nombre": "Merida dic", "incluir_vacias": True}); chk(r.status_code == 200, f"crear {r.status_code} {r.text[:200]}")
        cid = r.json()["id"]; d = r.json(); chk(d["progreso"]["ubicaciones"] == 5, f"ubicaciones {d['progreso']}")
        async with AsyncSessionLocal() as s:
            ubs = {u.codigo: u for u in (await s.execute(select(M.InvConteoUbic).where(M.InvConteoUbic.id_conteo == cid))).scalars().all()}
            ls = [l for l in (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == cid))).scalars().all()]
            chk(all(u.bodega == "ALMACEN MERIDA" and u.estado == "pendiente" for u in ubs.values()), "bodega/estado")
            chk(len(ubs) == 5 and "MER-VACIA" in ubs, f"codigos {list(ubs)}")
            chk(all(len(k) <= 40 for k in ubs) and len({k for k in ubs}) == 5, "codigos de a lo mucho 40 y unicos")
            l = next(x for x in ls if x.codigo == "MER-A1" and x.producto == "HKEM3"); chk(l.esperado == 7 and l.contado is None, f"esperado sumado {l.esperado}")
            chk(not any(x.codigo == "MER-VACIA" for x in ls), "vacia sin lineas")
            chk(ubs["MER-A1"].grupo.startswith("ALM-MER/Stock"), f"grupo {ubs['MER-A1'].grupo}")
        # el conteo funciona como cualquiera: capturar
        quien.update(rol="auditor", sub="aud@x.com")
        cap = await c.post(f"/api/inventario/conteos/{cid}/capturar", json={"codigo": "MER-A1", "lineas": [{"producto": "HKEM3", "contado": 7}, {"producto": "RLM650", "contado": 3}], "confirmar": True}); chk(cap.status_code == 200, f"capturar {cap.status_code} {cap.text[:150]}")
        quien.update(rol="admin", sub="adm@x.com")
        # sobrante registrado como incidencia -> pasarlo al conteo
        async with AsyncSessionLocal() as s:
            for iid, cod, prod, cant in (("INC-S1", "MER-A1", "HKEM3", 2), ("INC-S2", "MER-A1", "NUEVO9", 4), ("INC-S3", "OTR-B1", "P3", 1)):
                s.add(M.InvIncidencia(id=iid, id_conteo=cid, fecha=dt.datetime.now(), reportado_por="aud@x.com", codigo=cod, producto=prod, tipo="sobrante", cantidad=cant, impacto="No aplica", accion="Se dejó en sitio", detalle="Estaba detras de la tarima", estado="abierta"))
            s.add(M.InvIncidencia(id="INC-D1", id_conteo=cid, fecha=dt.datetime.now(), reportado_por="aud@x.com", codigo="MER-A1", producto="X", tipo="danado", cantidad=1, estado="abierta")); await s.commit()
        I = "/api/inventario/incidencias/"
        quien["rol"] = "auditor"; chk((await c.post(I + "INC-S1/pasar-al-conteo", json={})).status_code == 403, "auditor no puede pasar"); quien["rol"] = "admin"
        chk((await c.post(I + "INC-D1/pasar-al-conteo", json={})).status_code == 422, "solo sobrantes")
        r1 = await c.post(I + "INC-S1/pasar-al-conteo", json={}); chk(r1.status_code == 200 and r1.json()["estado"] == "resuelta" and r1.json()["pasada_por"] == "adm@x.com" and "Pasada al conteo" in r1.json()["nota_resolucion"], f"pasar suma {r1.text[:200]}")
        chk((await c.post(I + "INC-S1/pasar-al-conteo", json={})).status_code == 409, "no se pasa dos veces")
        chk((await c.post(I + "INC-S2/pasar-al-conteo", json={})).status_code == 200, "producto nuevo")
        chk((await c.post(I + "INC-S3/pasar-al-conteo", json={})).status_code == 409, "ubicacion pendiente no se puede")
        async with AsyncSessionLocal() as s:
            ls = {(l.codigo, l.producto): l for l in (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == cid))).scalars()}
            chk(ls[("MER-A1", "HKEM3")].contado == 9, f"suma 7+2 {ls[('MER-A1','HKEM3')].contado}")
            n = ls[("MER-A1", "NUEVO9")]; chk(n.contado == 4 and n.inesperado and n.origen == "agregado", "linea nueva inesperada")
        # mapa: solo las ubicaciones de este conteo (no el plano de PT), en cuadricula
        m = (await c.get(f"/api/inventario/conteos/{cid}/mapa")).json()
        chk(len(m["items"]) == 5 and not any(i["c"] == "ADISR1AC01N01" for i in m["items"]), f"mapa {len(m['items'])}")
        chk(m["cuenta"]["dif"] == 1 and m["cuenta"]["pendiente"] == 4, f"cuenta mapa {m['cuenta']}")
        chk(all(i["w"] > 0 and i["h"] > 0 for i in m["items"]), "cuadricula con tamano")
        r = (await c.post(P + "/resumen", json={"almacen": "ALM-MER", "generica": True})).json(); chk(r["ubicaciones"] == 1 and r["piezas"] == 24 and r["productos"] == 5, f"generica {r}")
        r = await c.post(P + "/conteo", json={"almacen": "ALM-MER", "generica": True, "ubicacion_generica": "ALM-MER/Exis"}); chk(r.status_code == 200, f"conteo generico {r.text[:150]}"); gid = r.json()["id"]
        async with AsyncSessionLocal() as s:
            g = (await s.execute(select(M.InvConteoUbic).where(M.InvConteoUbic.id_conteo == r.json()["id"]))).scalars().all(); chk([x.codigo for x in g] == ["ALM-MER/Exis"], f"ubic generica {[x.codigo for x in g]}")
        r = await c.post(P + "/conteo", json={"almacen": "ALM-MER", "generica": True, "ubicacion_generica": "ALM-MER/Exis", "lotes": 3}); chk(r.status_code == 200, f"lotes {r.text[:150]}")
        async with AsyncSessionLocal() as s:
            lid = r.json()["id"]; us = (await s.execute(select(M.InvConteoUbic).where(M.InvConteoUbic.id_conteo == lid))).scalars().all()
            ls = (await s.execute(select(M.InvConteoLinea).where(M.InvConteoLinea.id_conteo == lid))).scalars().all()
            chk(len(us) == 3 and len({x.grupo for x in us}) == 3, f"3 lotes {[(x.codigo, x.grupo) for x in us]}")
            chk(len(ls) == 5 and len({l.producto for l in ls}) == 5 and sum(l.esperado for l in ls) == 24, "productos repartidos sin repetir")
            chk(sorted(len([l for l in ls if l.codigo == x.codigo]) for x in us) == [1, 2, 2], "reparto parejo")
        quien.update(rol="admin", sub="adm@x.com")
        # codigos con "/" (ej. MAT-EMP/Existencias) deben abrirse: antes daban "Not Found"
        import urllib.parse as up
        cid = gid   # conteo generico: su ubicacion es ALM-MER/Exis
        rr = await c.get(f"/api/inventario/conteos/{cid}/ubicacion/" + up.quote("ALM-MER/Exis", safe="")); chk(rr.status_code == 200, f"ubicacion con slash {rr.status_code} {rr.text[:100]}")
        # permisos y Odoo caido
        quien["rol"] = "auditor"; chk((await c.get(P)).status_code == 403 and (await c.post(P + "/conteo", json={"almacen": "ALM-MER"})).status_code == 403, "solo gestor"); quien["rol"] = "admin"
        Q["on"] = False; chk((await c.post(P + "/resumen", json={"almacen": "ALM-MER"})).status_code == 502, "Odoo caido"); Q["on"] = True
        chk((await c.post(P + "/conteo", json={"almacen": "ALM-MER", "prefijo": "ZZZ"})).status_code == 422, "prefijo sin resultados")
        # un conteo normal de PT sigue mostrando el plano de PT
        async with AsyncSessionLocal() as s:
            s.add(M.InvConteo(id="CPT", nombre="PT", alcance="x", estatus="abierto", creado_por="adm", tipo="ubicacion")); s.add(M.InvConteoUbic(id_conteo="CPT", codigo="ADISR1AC01N01", bodega="Bodega 01", estado="pendiente", ronda=1)); await s.commit()
        m = (await c.get("/api/inventario/conteos/CPT/mapa")).json(); chk(len(m["items"]) == 1 and m["items"][0]["c"] == "ADISR1AC01N01" and m["items"][0]["e"] == "pendiente", f"mapa PT intacto {m['items']}")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
