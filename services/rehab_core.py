"""Equipos rehabilitados: reglas compartidas (grados, zonas por grado, ocupacion de ubicaciones)."""
import math, os
from collections import defaultdict
from sqlalchemy import select

from models.models import RehabEquipo
from services.inv_core import txt

GRADOS = ("AA", "A", "B", "C", "D")
GRADO_TXT = {
    "AA": "Tecnicamente nuevo, caja en buen estado",
    "A": "Buen estado, posibles detalles esteticos",
    "B": "Detalles esteticos y rehabilitaciones menores",
    "C": "Rehabilitaciones mayores",
    "D": "No apto para venta",
}
# zona preferida primero; la segunda es alternativa aceptable
ZONAS_GRADO = {"AA": ("ORO", "PLATA"), "A": ("ORO", "PLATA"), "B": ("PLATA", "BRONCE"), "C": ("BRONCE",), "D": ("BRONCE",)}
GRADOS_NOTA = ("C", "D")             # nota de condicion obligatoria
SUELTOS_POR_ESPACIO = int(os.getenv("REHAB_SUELTOS_POR_ESPACIO", "1") or 1)   # equipos sueltos que caben en un espacio de tarima
AREA_D = [p.strip().upper() for p in os.getenv("REHAB_AREA_D", "").split(",") if p.strip()]   # prefijos de ubicaciones para los D


def norm_grado(v):
    g = txt(v).upper().replace(" ", "")
    return g if g in GRADOS else ""


def peor_grado(grados):
    gs = [g for g in grados if g in GRADOS]
    return max(gs, key=GRADOS.index) if gs else ""


def espacios(tarimas, sueltos):
    return len(tarimas) + (math.ceil(sueltos / SUELTOS_POR_ESPACIO) if sueltos else 0)


async def ocupacion_rehab(db):
    """{codigo_ubicacion: {"esp": espacios usados, "grados": {..}, "n": equipos}} con los equipos ya ubicados."""
    t, s, g, n = defaultdict(set), defaultdict(int), defaultdict(set), defaultdict(int)
    for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado"))).scalars():
        c = txt(e.ubicacion)
        if not c:
            continue
        n[c] += 1
        if e.grado:
            g[c].add(e.grado)
        if txt(e.tarima):
            t[c].add(e.tarima)
        else:
            s[c] += 1
    return {c: {"esp": espacios(t[c], s[c]), "grados": g[c], "n": n[c]} for c in n}
