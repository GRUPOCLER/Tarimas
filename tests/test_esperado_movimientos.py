"""Sistema al cierre = sistema inicial + movimientos de Odoo hasta el cierre (incluye reconstruir el de renglones inesperados). Uso: DATABASE_URL=postgresql://postgres@127.0.0.1:5544/tar_t python tests/test_esperado_movimientos.py"""
import os, sys, asyncio, datetime as dt

os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5544/tar_t")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx
from fastapi import FastAPI
from sqlalchemy import select
from database import engine, Base, AsyncSessionLocal
import models.models as M
from routers import inventario, inventario_fin, inventario_soc, inventario_rec
from services import inv_odoo as O
app = FastAPI()
for r in (inventario.router, inventario_fin.router, inventario_soc.router, inventario_rec.router): app.include_router(r, prefix="/api/inventario")
from services.permisos import usuario_actual
async def fake(): return {"sub": "adm@x.com", "email": "adm@x.com", "rol": "usuario", "modulos": {"inventario": "admin"}}
app.dependency_overrides[usuario_actual] = fake
FALLAS = []
def chk(ok, msg):
    if not ok: FALLAS.append(msg); print("FALLA:", msg)
D = lambda d, h=12: dt.datetime(2026, 12, d, h)
async def movs(codigos, desde, hasta):
    f = lambda d: d.strftime("%Y-%m-%d %H:%M:%S")
    return [{"fecha": f(D(23)), "producto": "H8", "origen": "OTRA", "destino": "U1", "cantidad": 4, "tipo": "TRASLADO", "ov": "", "picking": "P1"},     # dentro de la ventana: entra
            {"fecha": f(D(26)), "producto": "H8", "origen": "U1", "destino": "VENTA", "cantidad": 2, "tipo": "OV", "ov": "OV1", "picking": "P2"},      # despues del cierre pero antes de la ultima sync: se resta para reconstruir el inicio
            {"fecha": f(D(23)), "producto": "B2", "origen": "U1", "destino": "VENTA", "cantidad": 3, "tipo": "OV", "ov": "OV3", "picking": "P4"},      # despues de contar B2 (fecha_conteo 23/12 06:00): no cuenta
            {"fecha": f(D(23)), "producto": "A1", "origen": "U1", "destino": "VENTA", "cantidad": 1, "tipo": "OV", "ov": "OV2", "picking": "P3"}]
O.movimientos_odoo = movs
async def main():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all); await c.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal() as s:
        s.add(M.InvSync(fecha=D(22, 9), usuario="x")); s.add(M.InvSync(fecha=D(27), usuario="x"))
        s.add(M.InvConteo(id="CNT", nombre="CNT", alcance="x", estatus="cerrado", creado_por="a", fecha=D(22, 10), fecha_cierre=D(24), tipo="ubicacion", sync_base=D(22, 9)))
        s.add(M.InvConteoUbic(id_conteo="CNT", codigo="U1", bodega="B", estado="contada", ronda=1))
        L = lambda p, esp, con, ines=False: s.add(M.InvConteoLinea(id_conteo="CNT", codigo="U1", producto=p, producto_desc="d", esperado=esp, contado=con, inesperado=ines, veces=1))
        L("H8", 0, 100, True); L("A1", 10, 9)
        s.add(M.InvConteoLinea(id_conteo="CNT", codigo="U1", producto="B2", producto_desc="d", esperado=5, contado=5, inesperado=False, veces=1, fecha_conteo=D(23, 6)))
        s.add(M.InvExistencia(codigo="U1", producto="H8", producto_desc="d", cantidad=102)); s.add(M.InvExistencia(codigo="U1", producto="A1", producto_desc="d", cantidad=9)); s.add(M.InvCosto(producto="H8", costo=10.0))
        await s.commit()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = (await c.post("/api/inventario/conteos/CNT/esperado-con-movimientos", json={"aplicar": False})).json(); F = {x["producto"]: x for x in r["lineas"]}
        # H8: inicio = 102 - (4 - 2) = 100; al cierre = 100 + 4 = 104. A1: 10 - 1 = 9
        chk(not r["aplicado"] and F["H8"]["sistema_antes"] == 0 and F["H8"]["sistema_despues"] == 104 and F["H8"]["diferencia_despues"] == -4, f"H8 {F.get('H8')}")
        chk("B2" not in F, f"B2 no cambia (el movimiento fue despues de contarlo) {F.get('B2')}")
        chk(F["A1"]["sistema_despues"] == 9 and F["A1"]["diferencia_despues"] == 0, f"A1 {F.get('A1')}")
        chk(r["resumen"]["falsos_sobrantes_quitados"] == 1, f"resumen {r['resumen']}")
        async with AsyncSessionLocal() as s: chk(all(l.origen != "esp_mov" for l in (await s.execute(select(M.InvConteoLinea))).scalars()), "la vista previa no cambia nada")
        r = (await c.post("/api/inventario/conteos/CNT/esperado-con-movimientos", json={"aplicar": True})).json(); chk(r["aplicado"], "aplica")
        async with AsyncSessionLocal() as s:
            LL = {l.producto: l for l in (await s.execute(select(M.InvConteoLinea))).scalars()}
            chk(LL["H8"].esperado == 104 and not LL["H8"].inesperado and LL["H8"].origen == "esp_mov" and LL["A1"].esperado == 9, "queda aplicado")
            chk(any("ESP_MOV" in (x.accion or "") for x in (await s.execute(select(M.InvLog))).scalars()), "queda en bitacora")
        r = (await c.post("/api/inventario/conteos/CNT/esperado-con-movimientos", json={"aplicar": True})).json(); chk(r["resumen"]["cambian"] == 0, "no se aplica dos veces")
    print("FALLAS:", FALLAS or "ninguna")
asyncio.run(main())
