"""Politica de inventario por SKU (tomada de la hoja 'Herramienta Inv_Compras' v4.3 y ajustada a la plataforma).

Idea central: cada SKU merece un nivel de servicio distinto. Si quedarse sin pieza cuesta mucho (margen alto)
y guardarla cuesta poco, conviene un nivel de servicio alto; si es al reves, uno mas bajo.

  Co_ciclo  = costo x tasa de mantener anual x T/12            (cuanto cuesta guardar una pieza un ciclo)
  Cu        = margen unitario real (venta/piezas - costo) x criticidad
  NS optimo = Cu / (Cu + Co_ciclo), acotado entre el piso y el techo de PARAMETROS
  sigma(L+T)= raiz( (L+T) x sigma_d^2  +  d^2 x sigma_L^2 )   (variacion de la demanda y del tiempo de entrega)
  SS        = z(NS) x sigma(L+T)
  Minimo    = d x L + SS        (punto de reorden)
  Maximo    = d x (L+T) + SS    (nivel objetivo)
  Compra    = Maximo - posicion (existencia + en camino), redondeada al multiplo y al MOQ

Diferencia contra la hoja: sigma_d es el ERROR REAL del pronostico (RMSE de la prueba contra meses pasados),
que era la limitacion 6(b) de la hoja. Si no hay prueba, se usa la variacion de la venta de 12 meses.
Nada de esto se escribe en Odoo: es una sugerencia para revisar contra las reglas de reabastecimiento."""
import math
import os
import statistics
from sqlalchemy import select
from forecast.models import Parametro

# clave: (valor por omision, unidad, descripcion)
PARAMETROS = {
    "periodo_revision": (1.0, "meses", "Cada cuánto se revisa y se compra (T). Mensual = 1."),
    "tasa_mantener": (0.238, "% anual", "Costo de mantener inventario (capital, almacén, seguros, merma) como % del costo al año."),
    "ns_piso": (0.80, "%", "Nivel de servicio mínimo para cualquier SKU."),
    "ns_techo": (0.995, "%", "Nivel de servicio máximo para cualquier SKU."),
    "sigma_lead_time": (0.5, "meses", "Variación típica del tiempo de entrega. SUPUESTO hasta tener el histórico de recepciones."),
    "lead_time_defecto": (float(os.getenv("LEAD_TIME_MESES", "3.5")), "meses", "Tiempo de entrega para SKU sin dato del proveedor ni captura manual."),
    "multiplo_defecto": (1.0, "piezas", "Múltiplo de empaque cuando el proveedor no lo ha confirmado."),
    "tolerancia_sobreinventario": (0.20, "% sobre el máximo", "Arriba del máximo más esta tolerancia, el SKU se marca como sobreinventario."),
    "rentabilidad_minima": (1.0, "veces", "Margen anual / costo de almacenar. Abajo de esto, guardar el SKU se come su margen."),
    "rentabilidad_clara": (3.0, "veces", "Desde aquí el SKU es claramente rentable; entre el mínimo y este valor es marginal."),
    "cotizacion_peso": (1.0, "% de la cantidad", "Cuánto de las cotizaciones de compra (RFQ sin confirmar) se cuenta como mercancía en camino. 100 % = todo; 0 % = solo OC en firme."),
    "cotizacion_dias_max": (90.0, "días", "Una cotización más vieja que esto se ignora (se considera abandonada)."),
    "costo_ordenar": (578.0, "MXN por orden", "Referencia informativa (no cambia la compra sugerida)."),
}
PORCENTAJES = {"cotizacion_peso", "tasa_mantener", "ns_piso", "ns_techo", "tolerancia_sobreinventario"}

ESTADOS = {
    "quiebre": ("Quiebre: ordenar ya", "Existencia en cero con demanda activa. Se está perdiendo venta hoy."),
    "urge_anticipar": ("Urge anticipar", "Ya hay orden colocada, pero la existencia se acaba antes de que llegue. Adelantar el embarque, no comprar más."),
    "critico": ("Crítico: bajo stock de seguridad", "Ya se consumió la reserva de seguridad. Ordenar en esta revisión."),
    "ordenar": ("Ordenar: en punto de reorden", "La posición está entre el stock de seguridad y el mínimo. Toca colocar orden."),
    "ok": ("OK: dentro de rango", "Entre el mínimo y el máximo. No requiere acción."),
    "sobreinventario": ("Sobreinventario: no comprar", "Arriba del máximo más la tolerancia. Bloquear compra y considerar reubicar o liquidar."),
    "sin_dato": ("Sin dato", "Sin pronóstico ni existencia. Revisar manualmente."),
}
ORDEN_ESTADO = {k: i for i, k in enumerate(ESTADOS)}


async def leer(db) -> dict:
    guardados = {p.clave: p.valor for p in (await db.execute(select(Parametro))).scalars()}
    return {k: float(guardados.get(k, v[0])) for k, v in PARAMETROS.items()}


async def listar(db) -> list:
    val = await leer(db)
    return [{"clave": k, "valor": val[k], "defecto": d, "unidad": u, "descripcion": t, "porcentaje": k in PORCENTAJES}
            for k, (d, u, t) in PARAMETROS.items()]


def _redondear(q, moq, mult):
    if q <= 0:
        return 0.0
    mult = mult if mult and mult > 0 else 1.0
    q = math.ceil(q / mult - 1e-9) * mult
    if moq and q < moq:
        q = math.ceil(moq / mult - 1e-9) * mult
    return float(q)


def calcular(*, d: float, sigma_d: float, fuente_sigma: str, lt: float, costo: float, cu: float | None, criticidad: float,
             moq: float | None, multiplo: float | None, disponible: float, en_camino: float, meses_llegada: float | None,
             p: dict, ns_respaldo: float) -> dict:
    """Todo por SKU, demanda mensual d y sigma_d en piezas por mes. Devuelve el bloque 'politica'."""
    T, sl = p["periodo_revision"], p["sigma_lead_time"]
    crit = criticidad if criticidad and criticidad > 0 else 1.0
    co_ciclo = max(0.0, costo) * p["tasa_mantener"] * T / 12
    if cu is not None and cu > 0 and co_ciclo > 0:
        cu_aj = cu * crit
        ns = cu_aj / (cu_aj + co_ciclo)
        base_ns = "margen"
    elif cu is not None and cu <= 0:
        ns, base_ns = p["ns_piso"], "margen_no_positivo"
    else:
        ns, base_ns = ns_respaldo, "clase_abc"
    ns = min(p["ns_techo"], max(p["ns_piso"], ns))
    z = statistics.NormalDist().inv_cdf(ns)
    sig = math.sqrt(max(0.0, (lt + T) * sigma_d ** 2 + (d ** 2) * sl ** 2)) if d > 0 else 0.0
    ss = math.ceil(z * sig) if sig > 0 else 0
    minimo = d * lt + ss
    maximo = d * (lt + T) + ss
    posicion = disponible + en_camino
    se_agota_antes = bool(en_camino > 0 and d > 0 and meses_llegada is not None and disponible < d * meses_llegada)
    if d <= 0 and posicion <= 0:
        estado = "sin_dato"
    elif d > 0 and disponible <= 0:
        estado = "quiebre"
    elif se_agota_antes:
        estado = "urge_anticipar"
    elif d > 0 and posicion <= ss:
        estado = "critico"
    elif d > 0 and posicion <= minimo:
        estado = "ordenar"
    elif posicion > maximo * (1 + p["tolerancia_sobreinventario"]):
        estado = "sobreinventario"
    else:
        estado = "ok"
    necesaria = max(0.0, maximo - posicion) if estado in ("quiebre", "critico", "ordenar") else 0.0
    m_eff = moq if moq and moq > 0 else None
    mult = multiplo if multiplo and multiplo > 0 else p["multiplo_defecto"]
    compra = _redondear(necesaria, m_eff, mult)
    exceso = max(0.0, posicion - maximo * (1 + p["tolerancia_sobreinventario"])) if estado == "sobreinventario" else 0.0
    # rentabilidad: margen que deja el SKU en un anio contra lo que cuesta tenerlo guardado
    inv_prom = ss + d * T / 2
    costo_almacenar = inv_prom * max(0.0, costo) * p["tasa_mantener"]
    margen_anual = 12 * d * cu if cu is not None else None
    if margen_anual is None or costo_almacenar <= 0:
        ratio, veredicto = None, "sin_dato"
    else:
        ratio = margen_anual / costo_almacenar
        veredicto = "rentable" if ratio >= p["rentabilidad_clara"] else "marginal" if ratio >= p["rentabilidad_minima"] else "no_rentable"
    return {"estado": estado, "nivel_servicio": round(ns, 4), "base_nivel_servicio": base_ns, "z": round(z, 2),
            "sigma_mensual": round(sigma_d, 2), "fuente_sigma": fuente_sigma, "sigma_periodo": round(sig, 2),
            "stock_seguridad": ss, "minimo": round(minimo, 1), "maximo": round(maximo, 1), "posicion": round(posicion, 2),
            "lead_time": round(lt, 2), "meses_a_llegada": round(meses_llegada, 1) if meses_llegada is not None else None,
            "se_agota_antes": se_agota_antes, "compra_necesaria": round(necesaria, 1), "compra_sugerida": compra,
            "sobrecompra_moq": round(max(0.0, compra - necesaria), 1) if compra else 0.0, "moq": m_eff, "multiplo": mult,
            "valor_compra": round(compra * max(0.0, costo), 2), "exceso": round(exceso, 1), "valor_exceso": round(exceso * max(0.0, costo), 2),
            "margen_unitario": round(cu, 2) if cu is not None else None, "criticidad": crit,
            "costo_almacenar_anual": round(costo_almacenar, 2), "margen_anual": round(margen_anual, 2) if margen_anual is not None else None,
            "rentabilidad": round(ratio, 2) if ratio is not None else None, "veredicto": veredicto}


def cantidad_en_camino(o, p: dict, hoy_) -> float:
    """Piezas pendientes de una linea de compra. Las cotizaciones cuentan segun cotizacion_peso y hasta cotizacion_dias_max de antiguedad."""
    pend = float(o.cantidad_pendiente or 0)
    if (getattr(o, "tipo", None) or "firme") == "firme":
        return pend
    if o.fecha_orden and (hoy_ - o.fecha_orden).days > p.get("cotizacion_dias_max", 90):
        return 0.0
    return pend * float(p.get("cotizacion_peso", 1.0))
