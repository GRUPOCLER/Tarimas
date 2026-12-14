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
SUELTOS_POR_ESPACIO = int(os.getenv("REHAB_SUELTOS_POR_ESPACIO", "1") or 1)   # equipos sueltos que caben en un espacio de tarima
# TEMPORAL: acepta mas tarimas de las que caben en una ubicacion (sigue sin mezclar grados). Con REHAB_ACEPTA_EXCESO=0 vuelve a exigir espacio libre.
ACEPTA_EXCESO = os.getenv("REHAB_ACEPTA_EXCESO", "1") != "0"
AREA_D = [p.strip().upper() for p in os.getenv("REHAB_AREA_D", "").split(",") if p.strip()]   # prefijos de ubicaciones para los D


# Respaldo para auditoria: de donde sale cada equipo y a que unidad de negocio pertenece
ORIGENES = {"devolucion": "Devolución", "rehabilitacion": "Rehabilitación", "servicio": "Servicio", "garantia": "Garantía", "traslado": "Traslado", "otro": "Otro"}
UNIDADES = {  # nombre oficial: alias aceptados (se comparan sin acentos ni simbolos)
    "Raiker": ("raiker",), "ECOR": ("ecor", "equipos coreanos"), "Korei": ("korei",), "TDK Machinery": ("tdk", "tdk machinery"),
    "Hyundai Energy": ("hyundai", "hyundai energy", "hyundai potencia", "hyundai energy potencia", "potencia"),
    "Surtidora del Pastelero": ("surtidora", "surtidora del pastelero", "pastelero"), "Reliant": ("reliant",),
}


def _k(v):
    import unicodedata, re
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in unicodedata.normalize("NFD", txt(v).lower()) if unicodedata.category(c) != "Mn"))


def norm_origen(v):
    k = _k(v)
    for c, nombre in ORIGENES.items():
        if k in (c, _k(nombre)):
            return c
    return ""


def norm_unidad(v):
    k = _k(v)
    for nombre, alias in UNIDADES.items():
        if k == _k(nombre) or k in {_k(a) for a in alias}:
            return nombre
    return ""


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
    for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.estado.in_(("ubicado", "vendido"))))).scalars():   # lo vendido sigue ocupando su lugar hasta que Almacen confirma la salida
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
