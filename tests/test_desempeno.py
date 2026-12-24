"""Desempeno del equipo de conteo. Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_desempeno.py"""
import os, sys, asyncio, datetime as dt, io
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from openpyxl import load_workbook
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin, inventario_desemp, inventario_xlsx
from services import inv_desempeno as D
from services.permisos import usuario_actual

app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_desemp.router, inventario_xlsx.router): app.include_router(r, prefix="/api/inventario")
rol = {"v": "admin"}
async def fake(): return {"sub": "admin", "email": "admin", "rol": "usuario", "modulos": {"inventario": rol["v"]}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
T = lambda h, m: dt.datetime(2026, 12, 22, h, m)

async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.Usuario(usuario="admin", password_hash="x", rol="admin", activo=True))
        s.add(M.InvConteo(id="C1", nombre="N1", alcance="n", ciego=True, estatus="abierto", creado_por="admin", fecha=T(9, 0), tipo="ubicacion"))
        U = lambda cod, ronda, por, f: s.add(M.InvConteoUbic(id_conteo="C1", codigo=cod, bodega="B", zona="ORO", estado="contada", contada_por=por, fecha_conteo=f, ronda=ronda))
        U("U1", 1, "ana@x.com", T(10, 0)); U("U2", 2, "beto@x.com", T(11, 0)); U("U3", 2, "beto@x.com", T(11, 5)); U("U4", 1, "ana@x.com", T(10, 15))
        L = lambda cod, e, k, por, f: s.add(M.InvConteoLinea(id_conteo="C1", codigo=cod, producto="P1", producto_desc="P1", esperado=e, contado=k, contado_por=por, fecha_conteo=f, veces=1))
        L("U1", 10, 10, "ana@x.com", T(10, 0)); L("U2", 8, 8, "beto@x.com", T(11, 0)); L("U3", 7, 6, "beto@x.com", T(11, 5)); L("U4", 3, 3, "ana@x.com", T(10, 15))
        R = lambda cod, rn, k, por, f: s.add(M.InvConteoRonda(id_conteo="C1", ronda=rn, codigo=cod, producto="P1", contado=k, contado_por=por, fecha_conteo=f))
        R("U2", "1", 5, "ana@x.com", T(10, 5)); R("U3", "1", 7, "ana@x.com", T(10, 10)); R("U3", "2", 6, "beto@x.com", T(11, 5)); R("U3", "final", 6, "admin", T(12, 0))
        await s.commit()
    tr = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=tr, base_url="http://t") as c:
        r = await c.get("/api/inventario/conteos/C1/desempeno"); chk(r.status_code == 200, f"status {r.status_code} {r.text[:200]}")
        d = r.json(); P = {x["persona"]: x for x in d["personas"]}
        chk(set(P) == {"ana@x.com", "beto@x.com"}, f"personas {list(P)}")
        a, b = P["ana@x.com"], P["beto@x.com"]
        chk(a["ubicaciones"] == 4 and a["renglones"] == 4, f"ana volumen {a}")
        chk(a["contrastadas"] == 2 and a["aciertos"] == 0 and a["errores"] == 2 and a["sin_contraste"] == 2 and a["exactitud_pct"] == 0.0, f"ana exactitud {a}")
        chk({e["ubicacion"] for e in a["detalle_errores"]} == {"U2", "U3"}, "detalle errores ana")
        chk(a["minutos_activos"] == 20.0 and a["ubic_hora"] == 12.0, f"ana ritmo {a['minutos_activos']} {a['ubic_hora']}")
        chk(a["primera_captura"] == 4 and a["primera_sin_dif_pct"] == 75.0, f"ana vs sistema {a['primera_sin_dif_pct']}")   # U2 contó 5 vs 8 esperado
        chk(b["ubicaciones"] == 2 and b["contrastadas"] == 2 and b["aciertos"] == 2 and b["exactitud_pct"] == 100.0 and b["recuentos_hechos"] == 2, f"beto {b}")
        chk(b["ubic_hora"] is None, "beto: muestra chica sin ritmo")
        rs = d["resumen"]
        chk(rs["ubicaciones_con_reconteo"] == 2 and rs["reconteo_pct"] == 50.0 and rs["exactitud_equipo_pct"] == 50.0, f"resumen {rs}")
        chk(len(d["por_dia"]) == 1 and d["por_dia"][0]["ubicaciones"] == 4, f"por dia {d['por_dia']}")
        x = await c.get("/api/inventario/conteos/C1/resultados.xlsx"); chk(x.status_code == 200, "xlsx")
        wb = load_workbook(io.BytesIO(x.content)); chk("Desempeno del equipo" in wb.sheetnames and "Errores por persona" in wb.sheetnames, f"hojas {wb.sheetnames}")
        ws = wb["Errores por persona"]; chk(ws.max_row == 3, f"filas errores {ws.max_row}")
        rol["v"] = "capturista"
        r = await c.get("/api/inventario/conteos/C1/desempeno"); chk(r.status_code == 403, f"capturista debe tener 403, dio {r.status_code}")
    # tiempo activo: un hueco largo parte la sesion y una pausa se descuenta
    m = [T(10, 0), T(10, 5), T(10, 10), T(11, 0), T(11, 4)]
    act, ses = D._tiempo_activo(m, []); chk(ses == 2 and abs(act - 24) < 1e-6, f"sesiones {ses} {act}")
    act2, ses2 = D._tiempo_activo([T(10, 0), T(10, 30)], [(T(10, 5), T(10, 28))]); chk(ses2 == 1 and abs(act2 - 14) < 1e-6, f"pausa {act2} {ses2}")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
