"""Prueba de rendimiento con volumen parecido al real (miles de SKU, 36 meses) sobre Postgres.
Uso: DATABASE_URL=postgresql://... python tests/forecast_carga_volumen.py [--sembrar]"""
import os, sys, time, asyncio, random
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("JWT_SECRET", "x" * 32)
os.environ.setdefault("ADMIN_USUARIOS", "admin")
os.environ.setdefault("ADMIN_PASSWORD_INICIAL", "clave-segura-1")
import httpx
from datetime import date
from sqlalchemy import insert, text
from forecast.db import engine, AsyncSessionLocal, Base
from forecast.models import Venta, Producto, StockFoto, StockSeguridad, OcAbierta
from forecast.services.util import sumar_meses, periodo, hoy

N_SKU = int(os.getenv("N_SKU", "4000"))
CANALES = ["Mayoreo", "Telemarketing", "E-commerce", "EFCO", "Surtidora del Pastelero", "Energía y Potencia", "Centroamérica", "Raiker tiendas", "Raiker e-commerce"]


async def sembrar():
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.drop_all)
        await c.run_sync(Base.metadata.create_all)
    rnd = random.Random(7)
    prods, ventas, stock, ss, oc = [], [], [], [], []
    ref = 0
    meses = [sumar_meses(periodo(hoy()), -k) for k in range(36, 0, -1)]
    for i in range(N_SKU):
        sku = f"SKU{i:05d}"
        precio = rnd.choice([20, 50, 120, 400, 1500, 9000, 45000])
        prods.append({"sku": sku, "descripcion": f"Producto de prueba {i}", "categoria": rnd.choice(["Refacciones", "Equipos", "Motores"]), "costo": precio * rnd.uniform(0.3, 0.85), "precio": precio, "activo": True})
        base = rnd.choice([0.3, 1, 3, 10, 40])
        for canal in rnd.sample(CANALES, rnd.choice([1, 2, 2, 3])):
            for m in meses:
                q = max(0, int(rnd.gauss(base, base * 0.6)))
                if q == 0:
                    continue
                for _ in range(rnd.choice([1, 1, 2, 3])):
                    ref += 1
                    q = q * 15 if rnd.random() < 0.003 else q     # algunos pedidos extraordinarios
                    ventas.append({"erp_origen": "ODOO", "ref_origen": f"L{ref}", "fecha": date(int(m[:4]), int(m[5:7]), 10), "periodo": m, "sku": sku, "canal": canal,
                                   "almacen": "PT", "cliente": f"Cliente {rnd.randint(1, 900)}", "documento": f"S{ref}", "cantidad": q, "monto": q * precio,
                                   "vendedor": f"Vendedor {rnd.randint(1, 25)}"})
        stock.append({"fecha": hoy(), "erp_origen": "ODOO", "sku": sku, "almacen": "PT", "cantidad": rnd.randint(0, int(base * 8) + 1), "reservado": 0})
        if rnd.random() < 0.6:
            ss.append({"erp_origen": "ODOO", "sku": sku, "almacen": "PT", "minimo": int(base * 2), "maximo": int(base * 6), "disparador": "manual"})
        if rnd.random() < 0.3:
            oc.append({"erp_origen": "ODOO", "referencia": f"P{i}", "sku": sku, "almacen": "PT", "cantidad_pendiente": int(base * 4) + 1, "fecha_esperada": date(2027, 3, 1), "proveedor": "Prov"})
    async with AsyncSessionLocal() as db:
        for tabla, filas in ((Producto, prods), (Venta, ventas), (StockFoto, stock), (StockSeguridad, ss), (OcAbierta, oc)):
            for k in range(0, len(filas), 5000):
                await db.execute(insert(tabla), filas[k:k + 5000])
        await db.commit()
    print(f"sembrado: {N_SKU} SKU, {len(ventas)} lineas de venta")


async def medir():
    from tests.fc_harness import app
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t", timeout=600) as c:
            H = {"Authorization": "Bearer " + (await c.post("/api/fc/auth/login", json={"usuario": "admin", "password": "clave-segura-1"})).json()["token"]}
            async def t(nombre, metodo, ruta):
                t0 = time.perf_counter()
                r = await c.request(metodo, ruta, headers=H)
                print(f"{nombre:32s} {time.perf_counter() - t0:7.2f} s  {r.status_code}  {len(r.content) / 1024:8.0f} KB")
            if "--sin-forecast" not in sys.argv:
                await t("calcular forecast", "POST", "/api/fc/forecast/correr")
            for vuelta in (1, 2):
                print(f"-- vuelta {vuelta}")
                await t("tablero", "GET", "/api/fc/tablero")
                await t("plan (sin filtro)", "GET", "/api/fc/forecast/plan")
                await t("plan SKU", "GET", "/api/fc/forecast/plan?sku=SKU00010")
                await t("compras (alertas)", "GET", "/api/fc/forecast/compras?solo_alertas=true")
                await t("compras (todo)", "GET", "/api/fc/forecast/compras")
                await t("reporte resumen", "GET", "/api/fc/reportes/resumen")
                await t("reporte precision", "GET", "/api/fc/reportes/precision")
                await t("reporte inventario", "GET", "/api/fc/reportes/inventario")
                await t("reporte margen", "GET", "/api/fc/reportes/margen")
                await t("reporte abc-xyz", "GET", "/api/fc/reportes/abc-xyz")
                await t("serie", "GET", "/api/fc/forecast/serie?sku=SKU00010")
                await t("plan paginado", "GET", "/api/fc/forecast/series?por_pagina=50")
                await t("plan paginado busqueda", "GET", "/api/fc/forecast/series?texto=prueba%2012")
                await t("clientes atipicos 3m", "GET", "/api/fc/reportes/clientes-atipicos?meses=3")
                await t("clientes atipicos 12m", "GET", "/api/fc/reportes/clientes-atipicos?meses=12")


async def principal():
    if "--sembrar" in sys.argv:
        await sembrar()
    await medir()


if __name__ == "__main__":
    asyncio.run(principal())
