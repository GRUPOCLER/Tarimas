"""Resumen de inicio por perfil: lo que cada quien necesita ver al entrar.
- compras: estado de la compra (quiebres, urgentes, monto a comprar, lo primero que hay que ordenar).
- canal (gerente, captura, consulta con canales): cuanto se cumple el plan de sus canales y que productos que SU canal vende estan por quebrar.
- direccion: cumplimiento de toda la empresa y estrellas en riesgo.
- planeacion: ambos.
El stock de un producto se muestra solo si el canal del usuario lo vende; nunca costos ni montos de compra."""
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.models import Venta, Ajuste, Atipica, Usuario
from forecast.auth import canales_de, ve_empresa
from forecast.services import forecast, cumplimiento
from forecast.services.util import ultimo_mes_cerrado, sumar_meses

ORDEN_POL = ["quiebre", "urge_anticipar", "critico", "ordenar", "ok", "sobreinventario", "sin_dato"]
RIESGO = ("sin_stock", "en_seguridad", "reordenar")


def perfil_de(u: Usuario) -> str:
    if u.rol == "compras":
        return "compras"
    if u.rol == "director" and canales_de(u) is None:
        return "direccion"
    if u.rol in ("admin", "planeacion"):
        return "planeacion"
    return "canal"


async def _cumplimiento(db, canales):
    r = await cumplimiento.resumen(db, meses=3, canales=canales)
    t = r["total"]
    if t["plan_q"] <= 0 and t["plan_m"] <= 0:
        return {"disponible": False, "motivo": r["lecturas"][0] if r["lecturas"] else "Sin plan con qué comparar"}
    mes = r["meses"][-1] if r["meses"] else None
    return {
        "disponible": True, "periodos": r["periodos"], "tolerancia": r["tolerancia"],
        "total": {k: t[k] for k in ("plan_q", "real_q", "cumpl_q", "plan_m", "real_m", "cumpl_m", "estado", "estado_txt")},
        "mes": mes, "tendencia": r["meses"],
        "rezagados": [{"canal": c["canal"], "cumpl_q": c["cumpl_q"], "cumpl_m": c["cumpl_m"], "estado": c["estado"]}
                      for c in sorted(r["canales"], key=lambda c: (c["cumpl_m"] if c["cumpl_m"] is not None else 9))[:5]],
        "lecturas": r["lecturas"][:3],
    }


async def _quiebre_de_mis_productos(db, canales, limite=8):
    """Productos que vende el canal (ultimos 12 meses) cuyo stock esta en riesgo. Solo estado y existencia; sin costos."""
    desde = sumar_meses(ultimo_mes_cerrado(), -11)
    q = select(Venta.sku, func.sum(Venta.cantidad)).where(Venta.periodo >= desde).group_by(Venta.sku)
    if canales is not None:
        q = q.where(Venta.canal.in_(list(canales)))
    vendido = {s: float(c or 0) for s, c in (await db.execute(q)).all() if (c or 0) > 0}
    if not vendido:
        return {"total": 0, "items": []}
    req = await forecast.requerimiento(db, solo_alertas=True)
    filas = [f for f in req["filas"] if f["sku"] in vendido and f["semaforo"] in RIESGO]
    filas.sort(key=lambda f: (RIESGO.index(f["semaforo"]), -vendido[f["sku"]]))
    return {"total": len(filas), "items": [{"sku": f["sku"], "descripcion": f["descripcion"], "semaforo": f["semaforo"], "disponible": f["disponible"],
                                            "en_camino": f["en_camino"], "vendido_12m": round(vendido[f["sku"]]), "estrella": f.get("cuadrante") == "estrella"} for f in filas[:limite]]}


async def _compras(db, limite=6):
    req = await forecast.requerimiento(db)
    conteo, monto_compra = {}, 0.0
    for f in req["filas"]:
        p = f["politica"]
        c = conteo.setdefault(p["estado"], {"n": 0, "monto": 0.0})
        c["n"] += 1
        c["monto"] += p["valor_exceso"] if p["estado"] == "sobreinventario" else p["valor_compra"]
        if p["estado"] in ("quiebre", "urge_anticipar", "critico", "ordenar"):
            monto_compra += p["valor_compra"]
    urg = sorted((f for f in req["filas"] if f["politica"]["estado"] in ("quiebre", "urge_anticipar", "critico")),
                 key=lambda f: (ORDEN_POL.index(f["politica"]["estado"]), f.get("cuadrante") != "estrella", -f["politica"]["valor_compra"]))
    return {"conteo": {k: {"n": v["n"], "monto": round(v["monto"], 2)} for k, v in conteo.items()}, "monto_a_comprar": round(monto_compra, 2),
            "primeros": [{"sku": f["sku"], "descripcion": f["descripcion"], "estado": f["politica"]["estado"], "disponible": f["disponible"], "en_camino": f["en_camino"],
                          "comprar": f["politica"]["compra_sugerida"], "valor": f["politica"]["valor_compra"], "estrella": f.get("cuadrante") == "estrella"} for f in urg[:limite]]}


async def _mios(db, u, canales):
    """Lo que el usuario tiene pendiente: ajustes propuestos por el y atipicas de sus canales."""
    qa = select(func.count()).select_from(Ajuste).where(Ajuste.estado == "borrador")
    if u.rol in ("gerente", "captura"):
        qa = qa.where(Ajuste.creado_por == u.usuario)
    if canales is not None:
        qa = qa.where(Ajuste.canal.in_(list(canales)))
    qt = select(func.count()).select_from(Atipica).where(Atipica.estado == "pendiente")
    if canales is not None:
        qt = qt.where(Atipica.canal.in_(list(canales)))
    return {"ajustes_pendientes": (await db.execute(qa)).scalar(), "atipicas_pendientes": (await db.execute(qt)).scalar()}


async def mi_resumen(db: AsyncSession, u: Usuario) -> dict:
    perfil = perfil_de(u)
    canales = canales_de(u)
    out = {"perfil": perfil, "alcance": "Todos los canales" if canales is None else "Tus canales: " + ", ".join(sorted(canales)), "periodo_ref": ultimo_mes_cerrado()}
    if perfil in ("canal", "direccion", "planeacion"):
        out["cumplimiento"] = await _cumplimiento(db, canales)
    if perfil in ("canal", "direccion", "planeacion"):
        out["quiebre"] = await _quiebre_de_mis_productos(db, canales)
    if perfil in ("compras", "planeacion") and ve_empresa(u):
        out["compras"] = await _compras(db)
    out["pendientes"] = await _mios(db, u, canales)
    return out
