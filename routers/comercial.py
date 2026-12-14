"""Modulo Comercial: lo que necesita el area de ventas en un solo lugar.
- Ofertas de rehabilitados: tarimas en almacen listas para vender, con precio por producto y por tarima.
- Rastreo de OV (por ahora solo Refacciones), con el mismo avance que el portal de OV.
- Guias de paqueteria capturadas en la hoja de Embarques, como tracking.
Todo es lectura: no modifica rehabilitados, Odoo ni SAP."""
import re
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import RehabEquipo, GuiaEnvio
from routers.guias import guias_de, norm
from routers.portal_ov import _ov_por_num, _limite
from routers.seguimiento import armar_seguimiento
from services.inv_core import txt
from services.permisos import acceso_modulo
from services.rehab_core import GRADOS

router = APIRouter()
get_user = acceso_modulo("comercial")
GERENCIA = ("admin", "comercial", "gerente_comercial")      # ven listados completos; el vendedor busca por numero exacto


# ───────────────────────── ofertas de rehabilitados ─────────────────────────
def _libre(e) -> bool:
    return txt(e.validacion) in ("", "validado")


@router.get("/ofertas")
async def ofertas(q: str = "", grado: str = "", unidad: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Tarimas ofertadas = equipos ubicados y validados, grado A-C/AA, con unidad de negocio y con precio de lista en TODOS sus equipos.
    Lo que no cumple se enlista aparte (solo para Comercial) con la razon, para completarlo."""
    from routers.rehab import _precios_lista
    precios = await _precios_lista(db)
    eqs = [e for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado").order_by(RehabEquipo.tarima, RehabEquipo.modelo, RehabEquipo.id))).scalars() if _libre(e)]
    por, sueltos = defaultdict(list), []
    for e in eqs:
        (por[txt(e.tarima)] if txt(e.tarima) else sueltos).append(e)

    def partidas(lista):
        g = {}
        for e in lista:
            k = (txt(e.modelo), txt(e.grado))
            p = g.setdefault(k, {"modelo": k[0], "descripcion": txt(e.descripcion), "grado": k[1], "cantidad": 0, "precio": precios.get(k), "subtotal": 0.0})
            p["cantidad"] += 1
            if p["precio"] is not None:
                p["subtotal"] = round(p["precio"] * p["cantidad"], 2)
        return sorted(g.values(), key=lambda p: (p["modelo"], p["grado"]))

    def razon(lista):
        r = []
        if any(txt(e.grado) == "D" for e in lista):
            r.append("Tiene equipos grado D (no aptos para venta)")
        sp = sum(1 for e in lista if txt(e.grado) != "D" and precios.get((txt(e.modelo), txt(e.grado))) is None)
        if sp:
            r.append(f"Falta precio de lista en {sp} equipo(s)")
        if any(not txt(e.unidad_negocio) for e in lista):
            r.append("Falta la unidad de negocio")
        return r

    qn, gq, uq = txt(q).lower(), txt(grado).upper(), txt(unidad).lower()

    def pasa(lista):
        if gq and not any(txt(e.grado) == gq for e in lista):
            return False
        if uq and not any(uq in txt(e.unidad_negocio).lower() for e in lista):
            return False
        if qn and not any(qn in " ".join((txt(e.modelo), txt(e.descripcion), txt(e.tarima_nombre), txt(e.tarima))).lower() for e in lista):
            return False
        return True

    tarimas, no_ofertadas = [], []
    for clave, lista in por.items():
        if not pasa(lista):
            continue
        ps, rz = partidas(lista), razon(lista)
        nombre = txt(lista[0].tarima_nombre) or clave
        if rz:
            no_ofertadas.append({"tarima": clave, "nombre": nombre, "equipos": len(lista), "razones": rz})
            continue
        tarimas.append({"tarima": clave, "nombre": nombre, "equipos": len(lista), "ubicaciones": sorted({txt(e.ubicacion) for e in lista if e.ubicacion}),
                        "unidades": sorted({txt(e.unidad_negocio) for e in lista}), "grados": sorted({txt(e.grado) for e in lista}, key=lambda g: GRADOS.index(g) if g in GRADOS else 9),
                        "partidas": ps, "total": round(sum(p["subtotal"] for p in ps), 2)})
    vendibles = [e for e in sueltos if pasa([e]) and txt(e.grado) != "D" and txt(e.unidad_negocio) and precios.get((txt(e.modelo), txt(e.grado))) is not None]
    sp = partidas(vendibles)
    ubic = defaultdict(set)
    for e in vendibles:
        if e.ubicacion:
            ubic[(txt(e.modelo), txt(e.grado))].add(txt(e.ubicacion))
    for p in sp:
        p["ubicaciones"] = sorted(ubic[(p["modelo"], p["grado"])])
    tarimas.sort(key=lambda t: t["nombre"])
    out = {"tarimas": tarimas, "sueltos": sp,
           "totales": {"tarimas": len(tarimas), "equipos": sum(t["equipos"] for t in tarimas), "valor": round(sum(t["total"] for t in tarimas), 2),
                       "sueltos": sum(p["cantidad"] for p in sp), "valor_sueltos": round(sum(p["subtotal"] for p in sp), 2)}}
    if u["rol"] in GERENCIA:
        out["no_ofertadas"] = no_ofertadas
    return out


@router.get("/pendientes")
async def pendientes(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Aviso para Comercial: modelos/grados de rehabilitados que ya estan en almacen (o van en camino) y no tienen precio de lista.
    Sin precio no se pueden ofertar ni vender."""
    if u["rol"] not in GERENCIA:
        return {"visible": False, "total": 0, "equipos": 0, "por_llegar": 0, "tarimas": 0, "filas": []}
    from routers.rehab import _precios_lista
    precios = await _precios_lista(db)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.estado.in_(("ubicado", "por_recibir"))))).scalars().all()
    ahora = datetime.now()
    g, tarimas = {}, set()
    for e in eqs:
        if e.estado == "ubicado" and not _libre(e):
            continue
        gr = txt(e.grado) or txt(e.grado_servicio)
        if gr == "D" or precios.get((txt(e.modelo), gr)) is not None or not txt(e.modelo):
            continue
        f = g.setdefault((txt(e.modelo), gr), {"modelo": txt(e.modelo), "descripcion": txt(e.descripcion), "grado": gr, "en_almacen": 0, "por_llegar": 0, "tarimas": set(), "desde": None})
        f["en_almacen" if e.estado == "ubicado" else "por_llegar"] += 1
        if txt(e.tarima):
            f["tarimas"].add(txt(e.tarima))
            if e.estado == "ubicado":
                tarimas.add(txt(e.tarima))
        d = e.recibido_en or e.creado_en
        if d and (f["desde"] is None or d < f["desde"]):
            f["desde"] = d
    filas = [{**f, "tarimas": len(f["tarimas"]), "desde": f["desde"].strftime("%Y-%m-%d") if f["desde"] else "",
              "nuevo": bool(f["desde"] and (ahora - f["desde"]).days <= 3)} for f in g.values()]
    filas.sort(key=lambda f: (f["en_almacen"] == 0, f["desde"] or "9999", f["modelo"]))
    return {"visible": True, "total": len(filas), "equipos": sum(f["en_almacen"] for f in filas), "por_llegar": sum(f["por_llegar"] for f in filas),
            "tarimas": len(tarimas), "filas": filas}


# ───────────────────────── rastreo de OV ─────────────────────────
@router.get("/ov/{num}")
async def rastrear_ov(num: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Mismo avance que ve el vendedor en el portal de OV (etapas, partidas, guias), sin precios. Solo OV de Refacciones."""
    _limite(u)
    ov = await _ov_por_num(db, num)
    return await armar_seguimiento(db, ov)


# ───────────────────────── guias ─────────────────────────
# Enlaces al rastreo oficial. FedEx y DHL aceptan la guia en la liga; en las demas se abre su pagina de rastreo y se copia la guia.
RASTREO = {
    "FEDEX": ("https://www.fedex.com/fedextrack/?trknbr={g}", True),
    "DHL": ("https://www.dhl.com/mx-es/home/tracking/tracking-express.html?submit=1&tracking-id={g}", True),
    "ESTAFETA": ("https://www.estafeta.com/rastrear-envio?rastreo=true", False),
    "PAQUETEXPRESS": ("https://www.paquetexpress.com.mx/rastreo", False),
    "TRESGUERRAS": ("https://www.tresguerras.com.mx/3G/tracking.php", False),
    "CASTORES": ("https://www.castores.com.mx/rastrear.html?guide_numbers={g}", True),
}


def _rastreo(paq: str, guia: str):
    k = re.sub(r"[^A-Z]", "", (paq or "").upper())
    for nombre, (url, directo) in RASTREO.items():
        if nombre in k:
            return {"url": url.format(g=quote(guia or "")), "directo": directo}
    return None


def _fecha(s):
    s = txt(s)
    for f in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:19] if "%S" in f else s[:16] if "%H" in f else s[:10], f)
        except ValueError:
            continue
    return None


def _guia(g: GuiaEnvio) -> dict:
    f = _fecha(g.fecha_envio)
    dias = max((datetime.now() - f).days, 0) if f else None
    est = ("Enviada hoy" if dias == 0 else f"Enviada hace {dias} día(s)") if dias is not None else "Sin fecha de envío"
    return {"paqueteria": txt(g.paqueteria), "guia": txt(g.guia), "bultos": g.bultos, "origen": txt(g.origen),
            "destino": ", ".join(x for x in (txt(g.municipio), txt(g.estado)) if x), "cp": txt(g.cp), "cliente": txt(g.cliente),
            "vendedor": txt(g.vendedor), "orden": txt(g.orden), "factura": txt(g.factura),
            "fecha_envio": f.strftime("%Y-%m-%d") if f else txt(g.fecha_envio), "dias": dias, "estatus": est,
            "rastreo": _rastreo(g.paqueteria, g.guia), "_f": f or datetime.min}


@router.get("/guias/buscar")
async def guias_buscar(q: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Busqueda exacta por OV, factura, entrega o numero de guia (lo que usa el vendedor)."""
    _limite(u)
    q = txt(q)
    if len(q) < 3:
        raise HTTPException(400, "Escribe el numero completo de OV, factura o guia.")
    ids = {g["guia"] for g in await guias_de(db, [q])}
    rs = (await db.execute(select(GuiaEnvio).where(func.upper(GuiaEnvio.guia) == q.upper()))).scalars().all()
    por_ov = list((await db.execute(select(GuiaEnvio).where(GuiaEnvio.guia.in_(list(ids))))).scalars()) if ids else []
    vistos, out = set(), []
    for g in [*rs, *por_ov]:
        if g.id not in vistos:
            vistos.add(g.id); out.append(_guia(g))
    out.sort(key=lambda g: g["_f"], reverse=True)
    for g in out:
        g.pop("_f")
    return {"guias": out}


@router.get("/guias")
async def guias_lista(dias: int = 30, paqueteria: str = "", q: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Listado con filtros para Comercial (el vendedor usa la busqueda exacta)."""
    if u["rol"] not in GERENCIA:
        raise HTTPException(403, "El listado completo es de Comercial; busca por numero de OV, factura o guia.")
    dias = max(1, min(int(dias), 365))
    corte = datetime.now() - timedelta(days=dias)
    rs = (await db.execute(select(GuiaEnvio).order_by(GuiaEnvio.id.desc()).limit(8000))).scalars().all()
    qn, pq = norm(q), txt(paqueteria).upper()
    out = []
    for g in rs:
        x = _guia(g)
        if x["_f"] < corte:
            continue
        if pq and pq not in x["paqueteria"].upper():
            continue
        if qn and qn not in norm(" ".join((x["orden"], x["factura"], x["guia"], x["cliente"], x["vendedor"]))) and txt(q).lower() not in (x["cliente"] + " " + x["vendedor"]).lower():
            continue
        out.append(x)
    out.sort(key=lambda g: g["_f"], reverse=True)
    for g in out:
        g.pop("_f")
    por_paq = defaultdict(lambda: {"guias": 0, "bultos": 0})
    for g in out:
        p = por_paq[g["paqueteria"] or "Sin paquetería"]
        p["guias"] += 1; p["bultos"] += g["bultos"] or 0
    return {"dias": dias, "total": len(out), "bultos": sum(g["bultos"] or 0 for g in out),
            "paqueterias": sorted(({"paqueteria": k, **v} for k, v in por_paq.items()), key=lambda x: -x["guias"]),
            "guias": out[:400], "truncado": len(out) > 400}
