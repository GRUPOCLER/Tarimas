"""Modulo Comercial: lo que necesita el area de ventas en un solo lugar.
- Ofertas de rehabilitados: tarimas en almacen listas para vender, con precio por producto y por tarima.
- Rastreo de OV (por ahora solo Refacciones), con el mismo avance que el portal de OV.
- Guias de paqueteria capturadas en la hoja de Embarques, como tracking.
Todo es lectura: no modifica rehabilitados, Odoo ni SAP."""
import os
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from datetime import datetime as _dt
from models.models import RehabEquipo, GuiaEnvio, Usuario, RehabConfig
from routers.guias import guias_de, norm
from routers.portal_ov import _ov_por_num, _limite
from routers.seguimiento import armar_seguimiento
from services.inv_core import txt
from services.permisos import acceso_modulo
from services.rehab_core import GRADOS

router = APIRouter()
get_user = acceso_modulo("comercial")
APARTADO_DIAS = int(os.getenv("APARTADO_DIAS_MAX", "7"))        # vigencia maxima de un apartado
GERENCIA = ("admin", "comercial", "gerente_comercial")      # ven listados completos; el vendedor busca por numero exacto


# ───────────────────────── ofertas de rehabilitados ─────────────────────────
def _libre(e) -> bool:
    return txt(e.validacion) in ("", "validado")


@router.get("/ofertas")
async def ofertas(q: str = "", grado: str = "", unidad: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Tarimas ofertadas = equipos ubicados y validados, grado A-C/AA, con unidad de negocio y con precio de lista en TODOS sus equipos.
    Lo que no cumple se enlista aparte (solo para Comercial) con la razon, para completarlo."""
    from routers.comercial_venta import _calcular_precios, cfg_valor, con_iva
    precios, detalle_p, _info = await _calcular_precios(db)
    d_tar = await cfg_valor(db, "desc_tarima")
    tasa = lambda k: detalle_p.get(k, {}).get("iva", 0.16)
    eqs = [e for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado").order_by(RehabEquipo.tarima, RehabEquipo.modelo, RehabEquipo.id))).scalars() if _libre(e)]
    por, sueltos = defaultdict(list), []
    for e in eqs:
        (por[txt(e.tarima)] if txt(e.tarima) else sueltos).append(e)

    def partidas(lista):
        g = {}
        for e in lista:
            k = (txt(e.modelo), txt(e.grado))
            p = g.setdefault(k, {"modelo": k[0], "descripcion": txt(e.descripcion), "grado": k[1], "cantidad": 0, "precio": precios.get(k), "subtotal": 0.0,
                                 "iva": tasa(k), "precio_iva": con_iva(precios.get(k), tasa(k)),
                                 "precio_tarima": None if precios.get(k) is None else round(precios[k] * (1 - d_tar / 100), 2),
                                 "precio_tarima_iva": None if precios.get(k) is None else con_iva(round(precios[k] * (1 - d_tar / 100), 2), tasa(k))})
            p["cantidad"] += 1
            if p["precio"] is not None:
                p["subtotal"] = round(p["precio"] * p["cantidad"], 2)
                p["subtotal_iva"] = round(p["precio_iva"] * p["cantidad"], 2)
        return sorted(g.values(), key=lambda p: (p["modelo"], p["grado"]))

    def razon(lista):
        r = []
        if any(txt(e.grado) == "D" for e in lista):
            r.append("Tiene equipos grado D (no aptos para venta)")
        sp = sum(1 for e in lista if txt(e.grado) != "D" and precios.get((txt(e.modelo), txt(e.grado))) is None)
        if sp:
            r.append(f"Sin precio de lista en {sp} equipo(s) (falta costo en Odoo o descuento de su clasificacion)")
        if any(not txt(e.unidad_negocio) for e in lista):
            r.append("Falta la unidad de negocio")
        return r

    qn, gq, uq = txt(q).lower(), txt(grado).upper(), txt(unidad).lower()
    ahora_ = datetime.now()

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
        ap = next((e for e in lista if e.apartado_hasta and e.apartado_hasta > ahora_), None)
        apartada = {"por": txt(ap.apartado_por), "cliente": txt(ap.apartado_cliente), "hasta": ap.apartado_hasta.strftime("%Y-%m-%d %H:%M"),
                    "mia": txt(ap.apartado_por) == _correo(u)} if ap else None
        tarimas.append({"apartada": apartada, "tarima": clave, "nombre": nombre, "equipos": len(lista), "ubicaciones": sorted({txt(e.ubicacion) for e in lista if e.ubicacion}),
                        "unidades": sorted({txt(e.unidad_negocio) for e in lista}), "grados": sorted({txt(e.grado) for e in lista}, key=lambda g: GRADOS.index(g) if g in GRADOS else 9),
                        "partidas": ps, "total": round(sum(p["subtotal"] for p in ps), 2),
                        "total_iva": round(sum(p.get("subtotal_iva", 0) for p in ps), 2),
                        "descuento_pct": d_tar, "total_con_descuento": round(sum(p["subtotal"] for p in ps) * (1 - d_tar / 100), 2),
                        "total_con_descuento_iva": round(sum((p["precio_tarima_iva"] or 0) * p["cantidad"] for p in ps), 2)})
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
           "totales": {"apartadas": sum(1 for t in tarimas if t["apartada"]), "tarimas": len(tarimas), "equipos": sum(t["equipos"] for t in tarimas), "valor": round(sum(t["total"] for t in tarimas), 2), "valor_con_descuento": round(sum(t["total_con_descuento"] for t in tarimas), 2),
                       "sueltos": sum(p["cantidad"] for p in sp), "valor_sueltos": round(sum(p["subtotal"] for p in sp), 2)}}
    if u["rol"] in GERENCIA:
        out["no_ofertadas"] = no_ofertadas
    return out


def _correo(u) -> str:
    return txt(u.get("sub")).lower()


async def _tarima_equipos(db, clave):
    eqs = [e for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado", RehabEquipo.tarima == clave).with_for_update())).scalars() if _libre(e)]
    if not eqs:
        raise HTTPException(404, "Esa tarima ya no está disponible en almacén")
    return eqs


@router.get("/ofertas/exportar")
async def ofertas_exportar(tarimas: str = "", formato: str = "xlsx", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Excel o CSV para ofrecer tarimas al cliente: una fila por producto de cada tarima elegida (sin elegir, todas las ofertadas).
    Columnas: tarima, SKU, descripcion, clasificacion, piezas, precio de venta sin IVA y con IVA, precio en tarima completa sin IVA y con IVA."""
    import csv, io
    formato = "csv" if txt(formato).lower() == "csv" else "xlsx"
    o = await ofertas(q="", grado="", unidad="", db=db, u=u)
    elegidas = {txt(t) for t in tarimas.split(",") if txt(t)}
    ts = [t for t in o["tarimas"] if not elegidas or t["tarima"] in elegidas]
    if not ts:
        raise HTTPException(404, "No hay tarimas ofertadas con esa seleccion")
    cab = ["Tarima", "SKU", "Descripción", "Clasificación", "Piezas en la tarima",
           "Precio unitario sin IVA", "Precio unitario con IVA", "Precio total sin IVA", "Precio total con IVA",
           "Precio unitario tarima completa sin IVA", "Precio unitario tarima completa con IVA", "Precio total tarima completa sin IVA", "Precio total tarima completa con IVA"]
    m = lambda v, n: None if v is None else round(v * n, 2)
    filas = [[t.get("nombre") or t["tarima"], p["modelo"], p["descripcion"], p["grado"], p["cantidad"],
              p["precio"], p["precio_iva"], m(p["precio"], p["cantidad"]), m(p["precio_iva"], p["cantidad"]),
              p["precio_tarima"], p["precio_tarima_iva"], m(p["precio_tarima"], p["cantidad"]), m(p["precio_tarima_iva"], p["cantidad"])]
             for t in ts for p in t["partidas"]]
    if formato == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cab)
        w.writerows(filas)
        return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="oferta_tarimas.csv"'})
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Oferta"
    ws.append(cab)
    for c in ws[1]:
        c.font = Font(bold=True)
    for f in filas:
        ws.append(f)
    for col, ancho in zip("ABCDEFGHIJKLM", (22, 18, 60, 14, 12, 18, 18, 18, 18, 24, 24, 24, 24)):
        ws.column_dimensions[col].width = ancho
    for row in ws.iter_rows(min_row=2, min_col=6, max_col=13):
        for c in row:
            c.number_format = '"$"#,##0.00'
    out = io.BytesIO()
    wb.save(out)
    return Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": 'attachment; filename="oferta_tarimas.xlsx"'})


@router.get("/config")
async def config_leer(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    from routers.comercial_venta import cfg_valor
    from routers.comercial_venta import MARGENES
    return {"desc_max": await cfg_valor(db, "desc_max"), "apartado_dias": int(await cfg_valor(db, "apartado_dias")), "apartado_max": APARTADO_DIAS,
            "desc_tarima": await cfg_valor(db, "desc_tarima"), "base_div": await cfg_valor(db, "base_div"), "piso_div": await cfg_valor(db, "piso_div"), "descuentos": {g: await cfg_valor(db, "desc_" + g) for g in MARGENES},
            "puede_editar": u["rol"] in ("admin", "gerente_comercial")}


@router.put("/config")
async def config_guardar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Reglas de venta: solo el gerente comercial (o admin)."""
    if u["rol"] not in ("admin", "gerente_comercial"):
        raise HTTPException(403, "Estas reglas las administra el gerente comercial")
    from routers.comercial_venta import MARGENES, cfg_valor
    try:
        dias = int(body.get("apartado_dias"))
        desc = await cfg_valor(db, "desc_max")
        dt = float(body.get("desc_tarima"))
        bd, pd = float(body.get("base_div")), float(body.get("piso_div"))
        mg = {}
        for g in MARGENES:
            v = (body.get("descuentos") or {}).get(g)
            mg["desc_" + g] = -1.0 if v is None or str(v).strip() == "" else float(v)
    except (TypeError, ValueError):
        raise HTTPException(422, "Captura números válidos")
    if not (0 < bd <= 1 and 0 < pd <= 1):
        raise HTTPException(422, "Los divisores deben estar entre 0 y 1 (ej. 0.85 y 0.99)")
    if not 0 <= dt <= 100:
        raise HTTPException(422, "El descuento por tarima completa debe estar entre 0 y 100 %")
    if any(v < -1 or v > 100 for v in mg.values()):
        raise HTTPException(422, "Los descuentos deben estar entre 0 y 100 % (vacío = sin definir)")
    if not 1 <= dias <= APARTADO_DIAS:
        raise HTTPException(422, f"Los días de apartado deben estar entre 1 y {APARTADO_DIAS}")
    from routers.inventario import log
    for k, v in (("desc_max", desc), ("apartado_dias", float(dias)), ("desc_tarima", dt), ("base_div", bd), ("piso_div", pd), *mg.items()):
        r = await db.get(RehabConfig, k)
        if not r:
            r = RehabConfig(clave=k); db.add(r)
        if r.valor != v:
            await log(db, _correo(u), "REHAB_CONFIG", f"{k}: {r.valor} -> {v}")
        r.valor, r.actualizado_por, r.actualizado_en = v, _correo(u), _dt.now()
    await db.commit()
    return {"ok": True}


@router.post("/apartar")
async def apartar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Aparta una tarima ofertada para un cliente por unos dias. Mientras dure, nadie mas la vende (salvo gerente comercial o admin).
    No se factura ni se mueve nada: al vencer vuelve sola a estar ofertada."""
    clave, cliente = txt(body.get("tarima")), txt(body.get("cliente"))[:120]
    try:
        from routers.comercial_venta import cfg_valor
        dias = int(body.get("dias") or await cfg_valor(db, "apartado_dias"))
    except (TypeError, ValueError):
        raise HTTPException(422, "Días no válidos")
    if len(cliente) < 3:
        raise HTTPException(422, "Escribe el cliente para el que se aparta")
    if not 1 <= dias <= APARTADO_DIAS:
        raise HTTPException(422, f"El apartado dura entre 1 y {APARTADO_DIAS} días")
    eqs = await _tarima_equipos(db, clave)
    ahora_ = datetime.now()
    ya = next((e for e in eqs if e.apartado_hasta and e.apartado_hasta > ahora_ and txt(e.apartado_por) != _correo(u)), None)
    if ya and u["rol"] not in ("admin", "gerente_comercial"):
        raise HTTPException(409, f"Ya está apartada por {txt(ya.apartado_por)} para {txt(ya.apartado_cliente) or 'otro cliente'} hasta {ya.apartado_hasta:%d/%m %H:%M}")
    hasta = ahora_ + timedelta(days=dias)
    for e in eqs:
        e.apartado_por, e.apartado_cliente, e.apartado_hasta, e.apartado_en = _correo(u), cliente, hasta, ahora_
    from routers.rehab import _hist
    from routers.inventario import log
    for e in eqs:
        _hist(db, e, {**u, "email": _correo(u)}, "APARTADO", f"Apartada para {cliente} hasta {hasta:%d/%m/%Y %H:%M}")
    await log(db, _correo(u), "REHAB_APARTADO", f"{len(eqs)} equipos; tarima {clave}; {cliente}; {dias} día(s)")
    await db.commit()
    return {"ok": True, "equipos": len(eqs), "hasta": hasta.strftime("%Y-%m-%d %H:%M")}


@router.post("/apartar/liberar")
async def liberar_apartado(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    clave = txt(body.get("tarima"))
    eqs = await _tarima_equipos(db, clave)
    ahora_ = datetime.now()
    act = [e for e in eqs if e.apartado_hasta and e.apartado_hasta > ahora_]
    if not act:
        raise HTTPException(404, "Esa tarima no tiene un apartado vigente")
    if txt(act[0].apartado_por) != _correo(u) and u["rol"] not in ("admin", "gerente_comercial"):
        raise HTTPException(403, "Solo quien apartó, el gerente comercial o el administrador pueden liberarla")
    from routers.rehab import _hist
    from routers.inventario import log
    for e in act:
        _hist(db, e, {**u, "email": _correo(u)}, "APARTADO", "Apartado liberado")
        e.apartado_por = e.apartado_cliente = e.apartado_hasta = e.apartado_en = None
    await log(db, _correo(u), "REHAB_APARTADO_LIBERADO", f"tarima {clave}")
    await db.commit()
    return {"ok": True}


@router.get("/pendientes")
async def pendientes(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Aviso para Comercial: modelos/grados de rehabilitados que ya estan en almacen (o van en camino) y no tienen precio de lista.
    Sin precio no se pueden ofertar ni vender."""
    if u["rol"] not in GERENCIA:
        return {"visible": False, "total": 0, "equipos": 0, "por_llegar": 0, "tarimas": 0, "filas": []}
    from routers.comercial_venta import _precios_lista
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


def _tokens(s) -> set:
    t = unicodedata.normalize("NFD", txt(s).lower())
    return {w for w in re.split(r"[^a-z0-9]+", "".join(c for c in t if unicodedata.category(c) != "Mn")) if len(w) > 1}


def _mismo_nombre(a, b) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return False
    return len(ta & tb) >= min(2, len(ta), len(tb))


async def _mi_nombre(db, u) -> str:
    c = txt(u.get("sub"))
    r = (await db.execute(select(Usuario).where((func.lower(Usuario.usuario) == c.lower()) | (func.lower(Usuario.email) == c.lower())))).scalars().first()
    return txt(r.nombre_display) if r else ""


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
    ocultas = 0
    if u["rol"] == "vendedor":      # el vendedor solo ve las guias donde el vendedor de la hoja es el (por nombre)
        mi = await _mi_nombre(db, u)
        antes = len(out)
        out = [g for g in out if _mismo_nombre(mi, g["vendedor"])]
        ocultas = antes - len(out)
    out.sort(key=lambda g: g["_f"], reverse=True)
    for g in out:
        g.pop("_f")
    return {"guias": out, "ocultas": ocultas}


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
