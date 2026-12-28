"""Inventario: analisis del reporte final (hallazgos y recomendaciones por reglas) y pulido opcional con Claude.
Solo trabaja con cifras agregadas; no modifica nada."""
import json
import os

import httpx

from services.inv_core import r1

CAUSA_TXT = {"ov": "salidas por orden de venta", "traslado": "traslados internos", "entrada": "entradas o recepciones", "ajuste": "ajustes de inventario",
             "cruce": "compensacion entre ubicaciones", "ov_fuera": "OV surtidas desde otra ubicacion", "sin": "sin explicar"}


def _m(x):
    return f"${abs(x):,.0f}"


def analizar(r):
    """r: respuesta de /final (ajustado=True, idealmente con movimientos). Devuelve titular, hallazgos y recomendaciones."""
    real, v = r.get("real"), r["valor"]
    d0 = (real["puente"][0]["valor"] if real else v["diferencia"]); dr = real["diferencia"] if real else v["diferencia"]
    sis = real["valor_sistema"] if real else v["valor_sistema"]
    # cifra que realmente no cuadra: faltante y sobrante ya compensados, sin lo que solo falta acomodar en Odoo (igual que el resumen de pantalla)
    comp, pa = r.get("compensados") or {}, r.get("por_acomodar")
    falt = abs(real["faltante"]) if real else abs(comp.get("faltante_neto_valor", v["faltante"]))
    sobr = abs(real["sobrante"]) if real else abs(comp.get("sobrante_neto_valor", v["sobrante"]))
    if pa: sobr = max(0.0, sobr - pa.get("valor", 0))
    nocuadra = falt + sobr; bruta = abs(v["faltante"]) + abs(v["sobrante"])
    pct = nocuadra * 100 / sis if sis else 0
    H, R = [], []

    def h(nivel, titulo, texto): H.append({"nivel": nivel, "titulo": titulo, "texto": texto})
    def rec(prio, accion, motivo): R.append({"prioridad": prio, "accion": accion, "motivo": motivo})

    if nocuadra < 0.005: titular = "El inventario cuadra: no hay diferencia real que investigar."
    else: titular = f"Lo que realmente no cuadra es {_m(nocuadra)} ({pct:.2f}% del valor del sistema): faltan {_m(falt)} y sobran {_m(sobr)}, ya descontando lo compensado entre ubicaciones, lo por acomodar y los ajustes."
    av = r.get("avance") or {}
    if av and not av.get("completo"):
        h("alto", "El conteo esta incompleto", f"Se contaron {av['contadas']} de {av['ubicaciones']} ubicaciones: las cifras son parciales.")
        rec("Alta", "Terminar de contar las ubicaciones pendientes antes de ajustar", "Un ajuste sobre un conteo parcial se tiene que rehacer.")
    if bruta > 0.005:
        expl = max(0, min(100, (1 - nocuadra / bruta) * 100))
        h("info" if expl >= 50 else "medio", "Que tanto esta explicado", f"Sumando faltantes y sobrantes de cada ubicacion por separado hay {_m(bruta)}; con la compensacion entre ubicaciones, lo por acomodar y los ajustes quedan {_m(nocuadra)}. Esta explicado el {expl:.0f}%.")
        if real and not real["completos"].get("movimientos"):
            rec("Media", "Recalcular incluyendo los movimientos de Odoo", "Sin movimientos no se puede separar lo que fue venta o traslado de lo que es un faltante real.")
    top = (real or {}).get("top") or []
    if top:
        tt = sum(abs(x["valor"]) for x in top); t3 = sum(abs(x["valor"]) for x in top[:3])
        h("medio", "Donde se concentra", f"{real['productos']['con_dif']} de {real['productos']['total']} productos siguen con diferencia; los 3 mayores ({', '.join(x['producto'] for x in top[:3])}) suman {(t3 * 100 / tt) if tt else 0:.0f}% del valor listado.")
        rec("Alta", f"Revisar en piso primero: {', '.join(x['producto'] for x in top[:5])}", "Son los que mas valor mueven; resolverlos reduce la diferencia mas rapido.")
    mv = r.get("movimientos")
    if mv:
        cats = {c["clave"]: c for c in mv["causas"]["categorias"]}; tot = sum(abs(c["valor"]) for c in cats.values()) or 0
        if tot:
            mayor = max((c for k, c in cats.items() if k != "sin"), key=lambda c: abs(c["valor"]), default=None)
            sin = abs(cats.get("sin", {}).get("valor", 0))
            h("alto" if sin / tot > 0.5 else "medio", "De donde viene la diferencia", f"{sin * 100 / tot:.0f}% no tiene movimiento que la explique." + (f" La causa explicada mas grande son {CAUSA_TXT.get(mayor['clave'], mayor['nombre'])} ({_m(mayor['valor'])})." if mayor and abs(mayor["valor"]) > 0.005 else ""))
            if sin / tot > 0.5: rec("Alta", "Auditar en piso las diferencias sin explicar: ubicacion fisica, producto con otra clave y mercancia sin registrar", "Mas de la mitad de la diferencia no tiene respaldo en Odoo.")
            for k, txt, accion in (("cruce", "compensacion entre ubicaciones", "Reubicar el producto que esta en una ubicacion distinta a la del sistema y corregir el acomodo"),
                                   ("ov_fuera", "OV surtidas desde otra ubicacion", "Reforzar el surtido por ubicacion sugerida: se esta tomando producto de lugares que no corresponden")):
                if k in cats and abs(cats[k]["valor"]) > 0.005: rec("Media", accion, f"{_m(cats[k]['valor'])} de la diferencia viene de {txt}.")
    for par, nom in (("por_zona", "zona"), ("por_bodega", "bodega")):
        g = [x for x in v.get(par, []) if x["nombre"] not in ("", "—")]
        if len(g) > 1:
            peor = max(g, key=lambda x: abs(x["diferencia"]))
            if abs(peor["diferencia"]) > 0.005: h("info", f"Mayor diferencia por {nom}", f"{peor['nombre']}: {'faltan' if peor['diferencia'] < 0 else 'sobran'} {_m(peor['diferencia'])}.")
    cp = r.get("compensados") or {}
    if cp.get("productos"): h("info", "Faltantes compensados", f"{cp['productos']} producto(s) faltan en una ubicacion y sobran en otra ({_m(cp['valor_compensado'])}): suelen ser error de ubicacion, no perdida.")
    inc = r.get("incidencias") or {}
    if inc.get("abiertas"):
        h("medio", "Incidencias abiertas", f"{inc['abiertas']} de {inc['total']} incidencias siguen abiertas" + (": " + ", ".join(f"{t['tipo_txt']} ({t['abiertas']})" for t in inc.get("por_tipo", []) if t["abiertas"]) if inc.get("por_tipo") else "") + ".")
        rec("Media", f"Resolver las {inc['abiertas']} incidencias abiertas antes de cerrar", "Pueden cambiar la cifra final.")
    df = r.get("defectuosos") or {}
    if df.get("piezas"):
        h("medio", "Inventario defectuoso", f"{df['piezas']:,.0f} pieza(s) por {_m(df['valor'])} no son vendibles.")
        rec("Media", "Definir el destino del producto defectuoso (reparacion, devolucion a proveedor o baja)", "Esta contado en el inventario pero no genera venta.")
    ou = r.get("otras_un") or {}
    if ou.get("productos"):
        h("info", "Mercancia de otras unidades de negocio", f"{ou['productos']} producto(s) / {ou['unidades']:,.0f} pzs estan en el almacen sin ser de esta operacion; no cuentan como sobrante.")
        rec("Baja", "Entregar o reubicar la mercancia de otras unidades de negocio", "Ocupa espacio y distorsiona el sobrante.")
    if r.get("sin_costo"):
        h("medio", "Productos sin costo", f"{len(r['sin_costo'])} producto(s) valen $0 en Odoo, asi que su diferencia no se refleja en pesos.")
        rec("Media", "Asignar costo en Odoo a los productos sin costo y recalcular", "Si no, el valor de la diferencia queda subestimado.")
    if abs(dr) >= 0.005 and (not av or av.get("completo")):
        rec("Alta", f"Aprobar el ajuste de inventario por {_m(dr)} neto ({'faltante' if dr < 0 else 'sobrante'}) una vez resueltos los pendientes", "Es la cifra real despues de todos los ajustes.")
    if not R: rec("Baja", "Sin pendientes: la cifra esta lista para aprobacion", "No hay hallazgos que bloqueen el cierre.")
    orden = {"Alta": 0, "Media": 1, "Baja": 2}; R.sort(key=lambda x: orden[x["prioridad"]])
    return {"titular": titular, "hallazgos": H, "recomendaciones": R, "pct_diferencia": r1(pct), "explicado_pct": r1(max(0, min(100, (1 - abs(dr) / abs(d0)) * 100))) if abs(d0) > 0.005 else 100.0}


def hay_llave(): return bool(os.getenv("ANTHROPIC_API_KEY", "").strip())


async def pulir_con_claude(nombre, analisis, cifras):
    """Pide a Claude un texto ejecutivo a partir del analisis por reglas. No envia nombres de personas, solo cifras y claves de producto."""
    key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    if not key: raise RuntimeError("Falta configurar ANTHROPIC_API_KEY en el servidor")
    modelo = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    sistema = ("Eres analista de auditoria de inventarios de un grupo que vende maquinaria agricola y refacciones. Recibes un analisis ya calculado y debes redactarlo "
               "para la Direccion en espanol claro. Reglas: usa SOLO las cifras recibidas, no inventes datos ni causas; si algo no esta en los datos, dilo; "
               "distingue lo comprobado de lo que es hipotesis. Estructura: 1) Conclusion en 2 lineas, 2) Hallazgos clave (max 5), 3) Riesgos, "
               "4) Recomendaciones priorizadas con responsable sugerido por area (Almacen, Auditoria, Compras, Sistemas), 5) Que decision se le pide a la Direccion. Maximo 350 palabras.")
    cuerpo = {"conteo": nombre, "analisis": analisis, "cifras": cifras}
    async with httpx.AsyncClient(timeout=90) as c:
        r = await c.post("https://api.anthropic.com/v1/messages", headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                         json={"model": modelo, "max_tokens": 1400, "system": sistema, "messages": [{"role": "user", "content": json.dumps(cuerpo, ensure_ascii=False)}]})
    if r.status_code >= 300:
        try: det = (r.json().get("error") or {}).get("message", "")
        except Exception: det = ""
        raise RuntimeError(f"Claude respondio {r.status_code}" + (f": {det[:220]}" if det else ""))
    return "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text").strip(), modelo
