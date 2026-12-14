"""Calculadora de Pesos y Medidas: peso, volumen, unidad recomendada y Excel para el complemento Carta Porte 3.1.
Usa el catalogo del sistema (tabla `catalogo`), no una hoja aparte. Solo lee el catalogo; las unidades se administran aqui."""
import io, csv, os, httpx
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select, or_, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import CatalogoItem, CalcUnidad
from services.permisos import usuario_actual
from services import odoo as odoo_svc

router = APIRouter()
HOLGURA = 0.85


async def calc_user(user: dict = Depends(usuario_actual)):
    rol = user["modulos"].get("calculadora")
    if not rol:
        raise HTTPException(403, "No tienes acceso a la calculadora de pesos y medidas")
    return {**user, "rol": rol}


def _gerente(u):
    if u["rol"] not in ("gerente", "admin"):
        raise HTTPException(403, "Solo la jefatura administra las unidades")


def _f(v):
    try:
        return float(str(v).replace(",", "").strip() or 0)
    except Exception:
        return 0.0


def _u(x):
    return {"id": x.id, "nombre": x.nombre, "largo_m": x.largo_m, "ancho_m": x.ancho_m, "alto_m": x.alto_m,
            "vol_total_m3": x.vol_total_m3, "vol_disp_m3": x.vol_disp_m3, "peso_max_kg": x.peso_max_kg,
            "tarimas": x.tarimas, "activa": bool(x.activa)}


class UnidadIn(BaseModel):
    nombre: str
    largo_m: float = 0
    ancho_m: float = 0
    alto_m: float = 0
    vol_total_m3: float = 0
    vol_disp_m3: float = 0
    peso_max_kg: float
    tarimas: int = 0
    activa: bool = True


@router.get("/unidades")
async def unidades(todas: bool = False, db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    q = select(CalcUnidad).order_by(CalcUnidad.vol_disp_m3)
    if not todas:
        q = q.where(CalcUnidad.activa.is_(True))
    return [_u(x) for x in (await db.execute(q)).scalars()]


def _aplicar(x, d: UnidadIn):
    if d.peso_max_kg <= 0:
        raise HTTPException(422, "El peso maximo debe ser mayor a cero")
    x.nombre = d.nombre.strip()
    x.largo_m, x.ancho_m, x.alto_m = d.largo_m, d.ancho_m, d.alto_m
    x.vol_total_m3 = d.vol_total_m3 or round(d.largo_m * d.ancho_m * d.alto_m, 3)
    x.vol_disp_m3 = d.vol_disp_m3 or x.vol_total_m3
    x.peso_max_kg, x.tarimas, x.activa = d.peso_max_kg, d.tarimas, d.activa


@router.post("/unidades")
async def crear_unidad(d: UnidadIn, db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    _gerente(user)
    if (await db.execute(select(CalcUnidad).where(CalcUnidad.nombre == d.nombre.strip()))).scalar_one_or_none():
        raise HTTPException(409, "Ya existe una unidad con ese nombre")
    x = CalcUnidad(); _aplicar(x, d); db.add(x); await db.commit()
    return _u(x)


@router.put("/unidades/{uid}")
async def editar_unidad(uid: int, d: UnidadIn, db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    _gerente(user)
    x = await db.get(CalcUnidad, uid)
    if not x:
        raise HTTPException(404, "Unidad no encontrada")
    _aplicar(x, d); await db.commit()
    return _u(x)


@router.delete("/unidades/{uid}")
async def borrar_unidad(uid: int, db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    _gerente(user)
    x = await db.get(CalcUnidad, uid)
    if not x:
        raise HTTPException(404, "Unidad no encontrada")
    await db.delete(x); await db.commit()
    return {"ok": True}


@router.post("/unidades/importar-hoja")
async def importar_unidades(db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    """Copia las unidades de la hoja actual (pestana Unidades, K3:R17) la primera vez. Solo lee la hoja."""
    _gerente(user)
    sid = os.getenv("GOOGLE_SHEET_CATALOGO_ID", "12Ewr2SvJXRt-g5HqGo-JrnJ07mv3vXboHU7Y2Gfkedw")
    url = f"https://docs.google.com/spreadsheets/d/{sid}/gviz/tq?tqx=out:csv&sheet=Unidades&range=K3:R17"
    async with httpx.AsyncClient(timeout=30) as c:
        try:
            r = await c.get(url, follow_redirects=True)
        except Exception as e:
            raise HTTPException(502, f"No se pudo conectar a Google Sheets: {e}")
    if r.status_code != 200 or "<html" in r.text[:200].lower():
        raise HTTPException(502, "No se pudo leer la hoja Unidades (revisa que siga compartida)")
    nuevas = actualizadas = 0
    for f in csv.reader(io.StringIO(r.content.decode("utf-8-sig", errors="ignore"))):
        if len(f) < 7 or not f[0].strip():
            continue
        ancho, alto, largo, peso = _f(f[1]), _f(f[2]), _f(f[3]), _f(f[6])
        if not (ancho and alto and largo and peso):
            continue
        d = UnidadIn(nombre=f[0], largo_m=largo, ancho_m=ancho, alto_m=alto, vol_total_m3=_f(f[4]),
                     vol_disp_m3=_f(f[5]), peso_max_kg=peso, tarimas=int(_f(f[7])) if len(f) > 7 else 0)
        x = (await db.execute(select(CalcUnidad).where(CalcUnidad.nombre == d.nombre.strip()))).scalar_one_or_none()
        if x:
            actualizadas += 1
        else:
            x = CalcUnidad(); db.add(x); nuevas += 1
        _aplicar(x, d)
    await db.commit()
    return {"ok": True, "nuevas": nuevas, "actualizadas": actualizadas}


@router.get("/buscar")
async def buscar(q: str, db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    q = q.strip()
    if len(q) < 2:
        return []
    like = f"%{q}%"
    rs = await db.execute(select(CatalogoItem).where(or_(CatalogoItem.sku.ilike(like), CatalogoItem.descripcion.ilike(like)))
                          .order_by(func.length(CatalogoItem.sku)).limit(25))
    return [{"codigo": i.sku, "descripcion": i.descripcion, "peso": i.peso_unit or 0, "sat": i.sat_codigo} for i in rs.scalars()]


@router.get("/ov/buscar")
async def ov_buscar(q: str, user=Depends(calc_user)):
    """Busca OV en Odoo por numero o cliente (solo lectura)."""
    q = q.strip()
    if len(q) < 2:
        return []
    try:
        ovs = await odoo_svc._rpc("sale.order", "search_read",
            [[["state", "in", ["sale", "done"]], "|", ["name", "ilike", q], ["partner_id", "ilike", q]]],
            {"fields": ["name", "partner_id", "date_order", "picking_ids"], "order": "date_order desc", "limit": 15})
    except Exception as e:
        raise HTTPException(502, f"No se pudo consultar Odoo: {e}")
    return [{"num_ov": o["name"], "cliente": o["partner_id"][1] if o.get("partner_id") else "",
             "fecha": (o.get("date_order") or "")[:10], "con_entrega": bool(o.get("picking_ids"))} for o in ovs]


class OVIn(BaseModel):
    num_ov: str


@router.post("/ov")
async def ov_cargar(d: OVIn, user=Depends(calc_user)):
    """Trae de Odoo las piezas de la salida de una OV. Los pesos y medidas salen del catalogo del sistema."""
    try:
        ovs = await odoo_svc._rpc("sale.order", "search_read", [[["name", "=", d.num_ov.strip()]]],
                                  {"fields": ["name", "picking_ids"], "limit": 1})
        if not ovs:
            raise HTTPException(404, "Esa OV no existe en Odoo")
        if not ovs[0].get("picking_ids"):
            raise HTTPException(422, "La OV todavia no tiene entrega en Odoo")
        e = await odoo_svc.cargar_entrega(ovs[0]["picking_ids"])
    except HTTPException:
        raise
    except Exception as ex:
        raise HTTPException(502, str(ex))
    return {"lineas": [{"codigo": p["clave"], "descripcion": p["descripcion"], "cantidad": p["cantidad_total"]} for p in e["productos"]],
            "avisos": e.get("avisos", []),
            "meta": {"OV": e.get("orden") or d.num_ov, "Entrega": e.get("num_entrega"), "Cliente": e.get("nombre_cliente"),
                     "Destino": e.get("direccion")}}


class Linea(BaseModel):
    codigo: str = ""
    cantidad: float = 1
    descripcion: str = ""
    clave_sat: str = ""
    clave_unidad: str = ""
    unidad: str = ""
    importe: float = 0
    valor_unitario: float = 0
    # captura libre (sin catalogo)
    peso: float = 0
    largo: float = 0
    ancho: float = 0
    alto: float = 0


class Envio(BaseModel):
    lineas: list[Linea]
    moneda: str = "MXN"
    meta: dict = {}


def _vol(i):
    v = i.m3_unit or 0
    if not v and i.lr_unit and i.an_unit and i.al_unit:
        v = i.lr_unit * i.an_unit * i.al_unit / 1_000_000
    return v


async def _evaluar(env: Envio, db):
    codigos = {l.codigo.strip().upper() for l in env.lineas if l.codigo.strip()}
    cat = {}
    if codigos:
        for i in (await db.execute(select(CatalogoItem).where(func.upper(CatalogoItem.sku).in_(codigos)))).scalars():
            cat[i.sku.upper()] = i
    filas, negados = [], []
    for n, l in enumerate(env.lineas, 1):
        cod = l.codigo.strip().upper()
        i = cat.get(cod)
        if l.peso or l.largo:                       # captura libre
            lr, an, al = l.largo, l.ancho, l.alto
            peso, m3 = l.peso, round(lr * an * al / 1_000_000, 6)
            origen, desc, sat = "Manual", l.descripcion or cod, l.clave_sat
        elif i:
            lr, an, al, peso, m3 = i.lr_unit or 0, i.an_unit or 0, i.al_unit or 0, i.peso_unit or 0, _vol(i)
            origen, desc, sat = "Catálogo", i.descripcion or "", i.sat_codigo or l.clave_sat
        else:
            negados.append(cod)
            filas.append({"n": n, "codigo": cod, "descripcion": l.descripcion, "sat": l.clave_sat, "cantidad": l.cantidad,
                          "peso": None, "m3": None, "importe": l.importe, "estado": "NEGADO"})
            continue
        filas.append({"n": n, "codigo": cod, "descripcion": desc, "sat": sat, "cantidad": l.cantidad, "peso": peso,
                      "lr": lr, "an": an, "al": al, "m3": m3, "peso_total": round(peso * l.cantidad, 3),
                      "m3_total": round(m3 * l.cantidad, 6), "importe": l.importe, "origen": origen,
                      "clave_unidad": l.clave_unidad, "unidad": l.unidad, "valor_unitario": l.valor_unitario,
                      "sin_peso": not peso, "sin_medidas": not m3, "estado": "OK"})
    ok = [f for f in filas if f["estado"] == "OK"]
    peso_t = sum(f["peso_total"] for f in ok)
    vol_t = sum(f["m3_total"] for f in ok)
    unis = (await db.execute(select(CalcUnidad).where(CalcUnidad.activa.is_(True)).order_by(CalcUnidad.vol_disp_m3))).scalars().all()
    evals = []
    for u in unis:
        pu = peso_t / u.peso_max_kg if u.peso_max_kg else 0
        vu = vol_t / u.vol_disp_m3 if u.vol_disp_m3 else 0
        slot = sorted([u.largo_m, u.ancho_m, u.alto_m], reverse=True)
        exc = [f["codigo"] for f in ok if f.get("m3") and any(
            a > b for a, b in zip(sorted([f["lr"] / 100, f["an"] / 100, f["al"] / 100], reverse=True), slot))] if all(slot) else []
        est = "no" if (pu > 1 or vu > 1 or exc) else ("justo" if (pu > HOLGURA or vu > HOLGURA) else "holgado")
        evals.append({"unidad": _u(u), "uso_peso": round(pu, 4), "uso_vol": round(vu, 4), "excedidas": exc, "estado": est})
    rec = next((k for k, e in enumerate(evals) if e["estado"] == "holgado"), None)
    if rec is None:
        rec = next((k for k, e in enumerate(evals) if e["estado"] == "justo"), None)
    viajes = None
    if rec is None and unis:
        g = max(unis, key=lambda u: u.vol_disp_m3)
        viajes = {"unidad": g.nombre, "n": max(-(-peso_t // g.peso_max_kg), -(-vol_t // g.vol_disp_m3))}
        viajes["n"] = int(viajes["n"])
    return {"lineas": filas, "negados": negados, "recomendada": rec, "unidades": evals, "viajes": viajes,
            "totales": {"skus": len(ok), "piezas": sum(f["cantidad"] for f in ok), "peso": round(peso_t, 3),
                        "m3": round(vol_t, 4), "valor": round(sum(l.importe or 0 for l in env.lineas), 2), "moneda": env.moneda},
            "sin_dato": [f["codigo"] for f in ok if f["sin_peso"] or f["sin_medidas"]]}


@router.post("/calcular")
async def calcular(env: Envio, db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    if not env.lineas:
        raise HTTPException(422, "Agrega al menos un articulo")
    if len(env.lineas) > 3000:
        raise HTTPException(422, "Maximo 3,000 lineas por calculo")
    return await _evaluar(env, db)


@router.post("/exportar")
async def exportar(env: Envio, db: AsyncSession = Depends(get_db), user=Depends(calc_user)):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    r = await _evaluar(env, db)
    t = r["totales"]
    wb = Workbook()
    ws = wb.active; ws.title = "Items"
    ws.append(["#", "Código", "Clave SAT", "Descripción", "Origen", "Cantidad", "Clave Unidad SAT", "Unidad", "Peso unit. (kg)",
               "Peso total (kg)", "Largo (cm)", "Ancho (cm)", "Alto (cm)", "Volumen unit. (m³)", "Volumen total (m³)",
               "Valor unit.", "Importe", "Moneda", "Estado"])
    for f in r["lineas"]:
        ok = f["estado"] == "OK"
        ws.append([f["n"], f["codigo"], f["sat"], f["descripcion"], f.get("origen", "XML"), f["cantidad"], f.get("clave_unidad", ""),
                   f.get("unidad", ""), f["peso"], f.get("peso_total"), f.get("lr"), f.get("an"), f.get("al"), f["m3"],
                   f.get("m3_total"), f.get("valor_unitario") or None, f["importe"] or None, env.moneda,
                   "OK" if ok else "NEGADO - No en catálogo"])
    ws.append([]); ws.append(["", "", "", "", "TOTALES", t["piezas"], "", "", "", t["peso"], "", "", "", "", t["m3"], "", t["valor"], env.moneda])
    cp = wb.create_sheet("Carta Porte")
    cp.append(["No.", "BienesTransp (Clave SAT)", "Descripción", "Cantidad", "ClaveUnidad", "Unidad", "Dimensiones (LxAxA cm)",
               "PesoEnKg", "PesoTotalEnKg", "ValorMercancia", "Moneda", "Material Peligroso", "Embalaje", "Fracción Arancelaria", "UUID Comercio Ext."])
    for f in r["lineas"]:
        ok = f["estado"] == "OK"
        cp.append([f["n"], f["sat"], f["descripcion"] or f["codigo"], f["cantidad"], f.get("clave_unidad", ""), f.get("unidad", ""),
                   f"{f['lr']} x {f['an']} x {f['al']}" if ok else "", f["peso"] if ok else "", f.get("peso_total") if ok else "",
                   f["importe"] or None, env.moneda, "No", "", "", ""])
    cp.append([]); cp.append(["PESO BRUTO TOTAL (kg)", "", "", "", "", "", "", "", t["peso"]])
    cp.append(["VALOR TOTAL MERCANCÍA", "", "", "", "", "", "", "", "", t["valor"], env.moneda])
    cp.append(["UNIDAD DE PESO", "", "KGM (kilogramos)"])
    if env.meta:
        cp.append([]); cp.append(["DATOS DEL COMPROBANTE ORIGEN"])
        for k, v in env.meta.items():
            if v:
                cp.append([str(k), str(v)])
    un = wb.create_sheet("Unidades")
    un.append(["Unidad", "Peso máx (kg)", "Volumen disp (m³)", "% Peso usado", "% Volumen usado", "Estado", "Recomendada"])
    for k, e in enumerate(r["unidades"]):
        un.append([e["unidad"]["nombre"], e["unidad"]["peso_max_kg"], e["unidad"]["vol_disp_m3"], round(e["uso_peso"] * 100, 1),
                   round(e["uso_vol"] * 100, 1), {"no": "No cabe", "justo": "Justo", "holgado": "Holgado"}[e["estado"]],
                   "★ SÍ" if k == r["recomendada"] else ""])
    rs = wb.create_sheet("Resumen")
    for row in (["ASISTENTE DE CARTA PORTE"], ["Generado:", datetime.now().strftime("%d/%m/%Y %H:%M")], [], ["SKUs distintos", t["skus"]],
                ["Piezas totales", t["piezas"]], ["Peso total (kg)", t["peso"]], ["Volumen total (m³)", t["m3"]],
                ["Productos negados", len(r["negados"])], ["Valor de mercancía", t["valor"], env.moneda]):
        rs.append(row)
    for w in (ws, cp, un, rs):
        for c in w[1]:
            c.font = Font(bold=True)
    buf = io.BytesIO(); wb.save(buf)
    nombre = "asistente_cartaporte_" + datetime.now().strftime("%Y%m%d_%H%M") + ".xlsx"
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}"'})
