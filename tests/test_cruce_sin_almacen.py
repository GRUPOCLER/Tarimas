import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services.inv_analisis import compensar_mal_surtido
def d(c, p, x): return {"codigo": c, "producto": p, "diferencia_sin_explicar": x, "estado": "sin_explicar", "posible_origen": []}
F = []
r = compensar_mal_surtido([d("MAT-EMP/Existencias · L1", "EMP-GRAC", 138000), d("MAT-EMP/Existencias · L3", "EMP-GRAC", -122020), d("EXT-X|EXTERNO", "RMK", 57981)], {}, [])
if r[1]["estado"] != "mal_surtido" or r[1]["diferencia_sin_explicar"] != 0: F.append("L3 no compensa")
if r[0]["diferencia_sin_explicar"] != 15980 or r[0]["estado"] != "mal_surtido_parcial": F.append("L1 no queda con 15980")
if r[2]["estado"] != "sin_explicar": F.append("la hoja externa no debe compensar")
print("FALLAS:", F or "ninguna")
