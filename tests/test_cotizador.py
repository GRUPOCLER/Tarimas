import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from routers.comercial_venta import cotizar_costo, precio_por_costo
F = []
r = cotizar_costo(1000, 10, 0.85, 0.99, 10, 0.16)
# lista = 1000/0.85 = 1176.47; -10 % = 1058.82 -> termina en 5 o 9 = 1059
if r["lista"] != 1176.47 or r["precio"] != 1059 or r["bajo_costo"]: F.append(f"clase A {r}")
if r["precio_con_iva"] != round(1059 * 1.16, 2) or r["precio_tarima"] != round(1059 * 0.9, 2): F.append(f"iva/tarima {r}")
r2 = cotizar_costo(1000, 30, 0.85, 0.99, 10, 0.16)   # 823.53 < costo: piso costo/0.99 = 1010.1 -> 1015
if not r2["bajo_costo"] or r2["precio"] != precio_por_costo(1000, 30): F.append(f"piso {r2}")
if r2["precio"] < 1000: F.append("precio bajo costo")
print("FALLAS:", F or "ninguna")
