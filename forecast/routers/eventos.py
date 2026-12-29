"""Politica 12 (eventos extraordinarios avisados por los canales) y ventas atipicas detectadas por el sistema."""
from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import Evento, Atipica, Usuario, VentaPerdida, Producto, Canal
from forecast.auth import propone, planeacion, captura, lectura, bitacora, puede_canal, canales_de
from forecast.services import forecast
from forecast.services.util import fecha

router = APIRouter()
TIPOS = ("licitacion", "full", "gobierno", "extraordinaria", "otro")
CLASES = {"evento_unico": "topar", "error": "topar", "promocion": "conservar", "tendencia": "conservar",
          # caida por falta de existencias: el hueco se llena con una venta perdida (la demanda real no bajo)
          "falta_stock": "conservar"}


def ser_e(e: Evento) -> dict:
    return {"id": e.id, "tipo": e.tipo, "canal": e.canal, "sku": e.sku, "cantidad": e.cantidad, "probabilidad": e.probabilidad,
            "fecha_estimada": e.fecha_estimada.isoformat() if e.fecha_estimada else None, "motivo": e.motivo, "estado": e.estado,
            "creado_por": e.creado_por, "creado_en": e.creado_en.isoformat() if e.creado_en else None}


@router.post("")
async def crear(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(propone)):
    tipo, canal, sku = body.get("tipo"), str(body.get("canal", "")).strip(), str(body.get("sku", "")).strip().upper()
    try:
        cantidad = float(body.get("cantidad"))
        prob = int(body.get("probabilidad") or 100)
    except (TypeError, ValueError):
        raise HTTPException(400, "Cantidad y probabilidad deben ser números.")
    if tipo not in TIPOS or not canal or not sku or cantidad <= 0 or not 0 < prob <= 100:
        raise HTTPException(400, "Tipo, canal, SKU, cantidad mayor a cero y probabilidad (1 a 100) son obligatorios.")
    if not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    e = Evento(tipo=tipo, canal=canal, sku=sku, cantidad=cantidad, probabilidad=prob, fecha_estimada=fecha(body.get("fecha_estimada")),
               motivo=str(body.get("motivo") or "")[:2000], creado_por=u.usuario)
    db.add(e)
    await db.commit()
    await bitacora(db, u.usuario, "evento", f"{tipo} {canal} {sku} {cantidad} ({prob} %)")
    return ser_e(e)


@router.get("")
async def listar(estado: str = "abierto", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    q = select(Evento)
    if estado:
        q = q.where(Evento.estado == estado)
    permitidos = canales_de(u)
    if permitidos is not None:
        q = q.where(Evento.canal.in_(list(permitidos)))
    return [ser_e(e) for e in (await db.execute(q.order_by(Evento.id.desc()).limit(300))).scalars()]


@router.post("/{eid}/cerrar")
async def cerrar(eid: int, db: AsyncSession = Depends(get_db), u: Usuario = Depends(propone)):
    e = (await db.execute(select(Evento).where(Evento.id == eid))).scalar_one_or_none()
    if not e or not puede_canal(u, e.canal):
        raise HTTPException(404, "Evento no encontrado.")
    e.estado = "cerrado"
    await db.commit()
    return ser_e(e)


def ser_a(a: Atipica) -> dict:
    return {"id": a.id, "sku": a.sku, "canal": a.canal, "periodo": a.periodo, "cantidad": a.cantidad, "esperado": a.esperado,
            "umbral": a.umbral, "monto": a.monto, "direccion": a.direccion, "impacto": a.impacto, "notificada": a.notificada, "estado": a.estado,
            "clasificacion": a.clasificacion, "efecto": a.efecto, "nota": a.nota, "revisado_por": a.revisado_por}


@router.get("/atipicas")
async def atipicas(estado: str = "pendiente", direccion: str = "", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """direccion: alta (ventas muy altas) | baja (caidas, posible falta de existencias) | vacio = todas.
    Las caidas traen la evidencia de existencias del mes (fotos diarias de inventario)."""
    q = select(Atipica)
    if estado:
        q = q.where(Atipica.estado == estado)
    if direccion in ("alta", "baja"):
        q = q.where(Atipica.direccion == direccion)
    permitidos = canales_de(u)
    if permitidos is not None:
        q = q.where(Atipica.canal.in_(list(permitidos)))
    filas = [ser_a(a) for a in (await db.execute(q.order_by(Atipica.periodo.desc(), func.coalesce(Atipica.impacto, Atipica.monto).desc()).limit(500))).scalars()]
    ev = await forecast.existencia_en_mes(db, [(f["sku"], f["periodo"]) for f in filas if f["direccion"] == "baja"])
    for f in filas:
        if f["direccion"] == "baja":
            f["existencia"] = ev.get((f["sku"], f["periodo"]))
    return filas


@router.get("/atipicas/{aid}/clientes")
async def atipica_clientes(aid: int, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Quien compro en el mes atipico: principales clientes y su vendedor."""
    from forecast.services import clientes
    a = await db.get(Atipica, aid)
    if not a or not puede_canal(u, a.canal):
        raise HTTPException(404, "No encontrada.")
    return await clientes.quien_explica(db, a.sku, a.canal, a.periodo, 5)


@router.post("/atipicas/detectar")
async def detectar(periodo: str = "", db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    return await forecast.detectar_atipicas(db, periodo or None)


@router.post("/atipicas/{aid}/revisar")
async def revisar(aid: int, body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    a = (await db.execute(select(Atipica).where(Atipica.id == aid))).scalar_one_or_none()
    if not a:
        raise HTTPException(404, "No encontrada.")
    clase = body.get("clasificacion")
    if clase not in CLASES:
        raise HTTPException(400, "Clasificación inválida: evento_unico, tendencia, promocion, error o falta_stock.")
    nota = str(body.get("nota") or "").strip()
    if len(nota) < 5:
        raise HTTPException(400, "Escribe por qué se clasificó así (queda en la bitácora).")
    vp = None
    if clase == "falta_stock":
        try:
            cant = float(body["cantidad"]) if body.get("cantidad") not in (None, "") else max(0.0, (a.esperado or 0) - (a.cantidad or 0))
        except (TypeError, ValueError):
            raise HTTPException(400, "La cantidad perdida debe ser un número.")
        if cant <= 0:
            raise HTTPException(400, "Indica cuántas piezas se dejaron de vender por falta de existencias.")
        vp = await _registrar_perdida(db, a.sku, a.canal, a.periodo, cant, nota, u.usuario, a.id)
    a.clasificacion, a.efecto, a.nota = clase, body.get("efecto") or CLASES[clase], nota
    a.estado, a.revisado_por, a.revisado_en = "revisada", u.usuario, datetime.utcnow()
    await db.commit()
    await bitacora(db, u.usuario, "atipica", f"#{a.id} {a.sku}/{a.canal}/{a.periodo}: {clase} ({a.efecto}). {nota}"
                   + (f" Venta perdida #{vp.id}: {vp.cantidad:g} pzas." if vp else "")[:500])
    return {**ser_a(a), "venta_perdida": {"id": vp.id, "cantidad": vp.cantidad} if vp else None}


def _fin_de_mes(per: str):
    from datetime import date, timedelta
    a, m = int(per[:4]), int(per[5:7])
    return date(a + (m == 12), m % 12 + 1, 1) - timedelta(days=1)


async def _registrar_perdida(db, sku, canal, per, cant, nota, usuario, atipica_id=None):
    """Venta perdida por falta de existencias en un mes ya cerrado. Si ya existe la de esa atipica, se actualiza."""
    vp = None
    if atipica_id:
        vp = (await db.execute(select(VentaPerdida).where(VentaPerdida.atipica_id == atipica_id))).scalar_one_or_none()
    if not vp:
        vp = VentaPerdida(fecha=_fin_de_mes(per), periodo=per, canal=canal, sku=sku, tipo="perdida", motivo="sin_stock",
                          estado="cerrado", capturado_por=usuario, atipica_id=atipica_id, cantidad=0)
        db.add(vp)
    vp.cantidad = round(float(cant), 2)
    vp.comentario = ("Caída por falta de existencias. " + (nota or "")).strip()[:1000]
    await db.flush()
    return vp


async def _esperado(db, sku, canal, per) -> dict:
    """Cuanto se esperaba vender ese mes: forecast oficial de ese mes si existe; si no, promedio de los 12 meses previos."""
    from forecast.models import ForecastCorrida, ForecastValor, Venta
    from sqlalchemy import func, and_
    from forecast.services.util import sumar_meses
    real = float((await db.execute(select(func.sum(Venta.cantidad)).where(and_(Venta.sku == sku, Venta.canal == canal, Venta.periodo == per)))).scalar() or 0)
    c = (await db.execute(select(ForecastCorrida).where(ForecastCorrida.ultimo_mes_cerrado == sumar_meses(per, -1))
                          .order_by(ForecastCorrida.oficial.desc(), ForecastCorrida.id))).scalars().first()
    if c:
        v = (await db.execute(select(ForecastValor.p50).where(and_(ForecastValor.corrida_id == c.id, ForecastValor.sku == sku,
                                                                   ForecastValor.canal == canal, ForecastValor.periodo == per)))).scalar()
        if v is not None:
            return {"real": real, "esperado": round(float(v), 2), "base": "forecast oficial de ese mes"}
    _, series, _ = await forecast.historia(db, hasta=sumar_meses(per, -1), meses=12, sku=sku, canal=canal, con_perdidas=False)
    y = series.get((sku, canal), [])
    return {"real": real, "esperado": round(sum(y) / 12, 2) if y else 0.0, "base": "promedio de los 12 meses anteriores"}


@router.get("/caida-sugerida")
async def caida_sugerida(sku: str, canal: str, periodo: str, db: AsyncSession = Depends(get_db), u: Usuario = Depends(captura)):
    """Para capturar una caida por falta de existencias: lo vendido ese mes, lo esperado y la venta perdida sugerida."""
    if not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    e = await _esperado(db, sku.strip().upper(), canal, periodo)
    return {**e, "sugerida": round(max(0.0, e["esperado"] - e["real"]), 1)}


@router.post("/caida-sin-stock")
async def caida_sin_stock(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(captura)):
    """Mes sin venta (o con venta baja) porque no habia existencias, aunque el sistema no lo haya marcado como atipico.
    Genera una venta perdida (motivo sin_stock) para que la demanda real no se lea como caida."""
    from forecast.services.util import norm, ultimo_mes_cerrado
    sku, canal, per = norm(body.get("sku")), str(body.get("canal") or "").strip(), str(body.get("periodo") or "")
    nota = str(body.get("nota") or "").strip()
    if not (await db.execute(select(Producto.sku).where(Producto.sku == sku))).scalar():
        raise HTTPException(400, f"El SKU {sku or '(vacío)'} no existe.")
    if not (await db.execute(select(Canal.id).where(Canal.nombre == canal))).scalar() or not puede_canal(u, canal):
        raise HTTPException(400, "Elige un canal válido.")
    if len(per) != 7 or per > ultimo_mes_cerrado():
        raise HTTPException(400, "Elige un mes ya cerrado (AAAA-MM).")
    if len(nota) < 5:
        raise HTTPException(400, "Escribe qué pasó (queda en la bitácora).")
    try:
        cant = float(body.get("cantidad"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Indica cuántas piezas se dejaron de vender.")
    if cant <= 0:
        raise HTTPException(400, "La cantidad perdida debe ser mayor a cero.")
    a = (await db.execute(select(Atipica).where(Atipica.sku == sku, Atipica.canal == canal, Atipica.periodo == per))).scalar_one_or_none()
    vp = await _registrar_perdida(db, sku, canal, per, cant, nota, u.usuario, a.id if a else None)
    if a and a.estado == "pendiente":
        a.clasificacion, a.efecto, a.nota, a.estado, a.revisado_por, a.revisado_en = "falta_stock", "conservar", nota, "revisada", u.usuario, datetime.utcnow()
    await db.commit()
    await bitacora(db, u.usuario, "caida_sin_stock", f"{sku}/{canal}/{per}: {cant:g} pzas perdidas. {nota}"[:500])
    return {"ok": True, "venta_perdida": {"id": vp.id, "cantidad": vp.cantidad, "periodo": per}}
