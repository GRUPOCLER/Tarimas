"""Proyeccion de stock: existencia de hoy + ordenes en camino - ventas pronosticadas, mes a mes.

Responde: ¿cuando toco el stock de seguridad, cuando me quedo en cero y cuando debo ORDENAR para no quedarme corto?
Tres escenarios de demanda: bajo (p10), esperado (plan) y alto (p90); y simulacion por area (canal) con factor.
Solo lee: nada se escribe en Odoo. La llegada de las OC usa su fecha esperada.
  fecha de ordenar = primer mes en que el stock proyectado <= stock de seguridad + demanda del tiempo de entrega
  llegada de esa orden = fecha de ordenar + tiempo de entrega"""
import calendar
from collections import defaultdict
from datetime import date, timedelta
from sqlalchemy import select
from forecast.models import OcAbierta
from forecast.services import forecast
from forecast.services.util import hoy, periodo, sumar_meses, rango_periodos

ESCENARIOS = {"bajo": "p10", "esperado": "plan", "alto": "p90"}


def _frac_mes(d: date) -> float:
    n = calendar.monthrange(d.year, d.month)[1]
    return d.day / n


def _fecha(p: str, frac: float) -> date:
    a, m = int(p[:4]), int(p[5:7])
    n = calendar.monthrange(a, m)[1]
    return date(a, m, 1) + timedelta(days=min(n - 1, max(0, int(round(frac * n)))))


def proyectar(*, stock0: float, periodos: list, demanda: dict, llegadas: dict, ss: float, lt: float, hoy_: date | None = None) -> dict:
    """demanda y llegadas: {periodo: piezas}. El mes en curso solo cuenta lo que falta del mes."""
    hoy_ = hoy_ or hoy()
    p0 = periodo(hoy_)
    dem = []
    for p in periodos:
        d = float(demanda.get(p, 0.0))
        dem.append(d * (1 - _frac_mes(hoy_)) if p == p0 else d)
    prom = sum(dem) / len(dem) if dem else 0.0
    n_lt = max(1, int(round(lt)))
    serie, s = [], max(0.0, stock0)
    faltante_total = 0.0
    hitos = {"seguridad": None, "cero": None, "ordenar": None, "llegada_orden": None, "ordenar_ya": False}
    for i, p in enumerate(periodos):
        d, ll = dem[i], float(llegadas.get(p, 0.0))
        ini = s
        s_fin = ini + ll - d
        falt = max(0.0, -s_fin)
        s_fin = max(0.0, s_fin)
        resto = [dem[j] if j < len(dem) else prom for j in range(i, i + n_lt + 1)]
        umbral_ro = ss + sum(resto[:n_lt])
        # fechas de cruce dentro del mes (consumo lineal)
        def cruce(umbral):
            base = ini + ll
            if d <= 0 or base <= umbral:
                return _fecha(p, 0.0) if base <= umbral else None
            return _fecha(p, (base - umbral) / d)
        if hitos["cero"] is None and falt > 0:
            c = cruce(0) or _fecha(p, 0.0)
            hitos["cero"] = max(c, hoy_).isoformat()
        if hitos["seguridad"] is None and ss > 0 and s_fin <= ss:
            c = cruce(ss)
            hitos["seguridad"] = max(c or _fecha(p, 0.0), hoy_).isoformat()
        if hitos["ordenar"] is None and s_fin <= umbral_ro:
            c = cruce(umbral_ro)
            f = c if c else _fecha(p, 0.0)
            if f <= hoy_:
                hitos["ordenar_ya"], f = True, hoy_
            hitos["ordenar"] = f.isoformat()
            hitos["llegada_orden"] = (f + timedelta(days=int(lt * 30.44))).isoformat()
        faltante_total += falt
        serie.append({"periodo": p, "demanda": round(d, 1), "llegada": round(ll, 1), "stock": round(s_fin, 1), "faltante": round(falt, 1),
                      "bajo_seguridad": bool(ss > 0 and s_fin <= ss)})
        s = s_fin
    # sin orden nueva: el stock llega a cero mucho despues del horizonte
    return {"serie": serie, "hitos": hitos, "faltante_total": round(faltante_total, 1)}


async def _llegadas(db, skus=None) -> dict:
    out = defaultdict(lambda: defaultdict(float))
    q = select(OcAbierta)
    if skus:
        q = q.where(OcAbierta.sku.in_(list(skus)))
    p0 = periodo(hoy())
    from forecast.services import politica
    par = await politica.leer(db)
    for o in (await db.execute(q)).scalars():
        pend = politica.cantidad_en_camino(o, par, hoy())
        if pend <= 0:
            continue
        per = periodo(o.fecha_esperada) if o.fecha_esperada else p0
        out[o.sku][max(per, p0)] += pend      # lo atrasado se espera este mes
    return out


async def _base(db, sku=None, canales=None, factor=1.0, canal_factor=None, horizonte=12, texto=None):
    """Junta plan, stock, SS y llegadas. Devuelve (periodos, filas_requerimiento, plan_por_sku, llegadas)."""
    p0 = periodo(hoy())
    periodos = rango_periodos(p0, sumar_meses(p0, horizonte - 1))
    req = await forecast.requerimiento(db, sku=sku, texto=texto)
    pl = await forecast.plan(db, sku=sku, canales=canales, desde=p0, hasta=periodos[-1], texto=texto, limite=400000)
    por = defaultdict(lambda: {"p10": defaultdict(float), "plan": defaultdict(float), "p90": defaultdict(float), "canales": defaultdict(lambda: defaultdict(float))})
    for f in pl["filas"]:
        m = factor if canal_factor in (None, "", f["canal"]) else 1.0
        x = por[f["sku"]]
        x["p10"][f["periodo"]] += (f["p10"] or 0) * m
        x["plan"][f["periodo"]] += (f["plan"] or 0) * m
        x["p90"][f["periodo"]] += (f["p90"] or 0) * m
        x["canales"][f["canal"]][f["periodo"]] += (f["plan"] or 0) * m
    ll = await _llegadas(db, sku and [sku])
    return periodos, req["filas"], por, ll


def _umbral(f) -> float:
    return float(f["stock_seguridad"] or 0) or float(f["ss_sugerido"] or 0)


async def detalle(db, sku: str, canales=None, factor: float = 1.0, canal_factor: str | None = None, horizonte: int = 12) -> dict:
    periodos, filas, por, ll = await _base(db, sku=sku, canales=canales, factor=factor, canal_factor=canal_factor, horizonte=horizonte)
    f = next((x for x in filas if x["sku"] == sku), None)
    if not f:
        return {"sku": sku, "sin_datos": True}
    d = por.get(sku)
    ss, lt = _umbral(f), float(f["lead_time_meses"] or 3.5)
    out = {"sku": sku, "descripcion": f["descripcion"], "stock_hoy": f["disponible"], "en_camino": f["en_camino"], "en_camino_cotizado": f.get("en_camino_cotizado", 0), "stock_seguridad": ss,
           "fuente_ss": "odoo" if f["stock_seguridad"] else "politica", "lead_time_meses": lt, "factor": factor, "canal_factor": canal_factor,
           "periodos": periodos, "escenarios": {}, "canales": []}
    if not d:
        out["sin_pronostico"] = True
        return out
    for nombre, k in ESCENARIOS.items():
        out["escenarios"][nombre] = proyectar(stock0=f["disponible"], periodos=periodos, demanda=d["p10" if k == "p10" else "p90" if k == "p90" else "plan"],
                                             llegadas=ll.get(sku, {}), ss=ss, lt=lt)
    tot = sum(sum(c.values()) for c in d["canales"].values()) or 1.0
    out["canales"] = sorted(({"canal": c, "demanda_12m": round(sum(v.values()), 1), "porcentaje": round(sum(v.values()) / tot, 3),
                              "mensual": [round(v.get(p, 0.0), 1) for p in periodos]} for c, v in d["canales"].items()), key=lambda x: -x["demanda_12m"])
    return out


def _estado(h: dict) -> str:
    if h["cero"]:
        return "agota"
    if h["ordenar_ya"]:
        return "ordenar_ya"
    if h["ordenar"]:
        return "ordenar_pronto"
    return "ok"


async def resumen(db, canales=None, factor: float = 1.0, canal_factor: str | None = None, texto: str | None = None, horizonte: int = 12) -> dict:
    """Calendario de reabasto de todos los SKU con pronostico: cuando toca ordenar en cada escenario."""
    periodos, filas, por, ll = await _base(db, canales=canales, factor=factor, canal_factor=canal_factor, horizonte=horizonte, texto=texto)
    out = []
    for f in filas:
        d = por.get(f["sku"])
        if not d or sum(d["plan"].values()) <= 0:
            continue
        ss, lt = _umbral(f), float(f["lead_time_meses"] or 3.5)
        e = {n: proyectar(stock0=f["disponible"], periodos=periodos, demanda=d["p10" if k == "p10" else "p90" if k == "p90" else "plan"],
                          llegadas=ll.get(f["sku"], {}), ss=ss, lt=lt)["hitos"] for n, k in ESCENARIOS.items()}
        out.append({"sku": f["sku"], "descripcion": f["descripcion"], "stock_hoy": f["disponible"], "en_camino": f["en_camino"], "stock_seguridad": ss,
                    "lead_time_meses": lt, "cuadrante": f.get("cuadrante"), "estado": _estado(e["esperado"]), "estado_alto": _estado(e["alto"]),
                    "esperado": e["esperado"], "bajo": e["bajo"], "alto": e["alto"],
                    "demanda_mensual": round(sum(d["plan"].values()) / max(1, len(periodos)), 1)})
    orden = {"agota": 0, "ordenar_ya": 1, "ordenar_pronto": 2, "ok": 3}
    out.sort(key=lambda r: (orden[r["estado"]], r["esperado"]["ordenar"] or "9999", r["sku"]))
    conteo = defaultdict(int)
    for r in out:
        conteo[r["estado"]] += 1
    return {"hoy": hoy().isoformat(), "horizonte": horizonte, "factor": factor, "canal_factor": canal_factor, "conteo": dict(conteo), "filas": out}
