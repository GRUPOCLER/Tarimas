"""Asignacion de canales de las ventas de Odoo.

Cada venta guarda el equipo de ventas del pedido y las etiquetas del cliente. Asi, al cambiar una regla, el canal
se recalcula en la base (segundos) sin volver a leer Odoo. Orden de las reglas:
  1. Excepcion por cliente (para casos especiales).
  2. Vendedor del pedido y 3. equipo de ventas del pedido (cual va primero se configura; por omision el vendedor).
  4. Etiqueta (si trae varias con canal distinto, gana la de mayor prioridad y se reporta como conflicto).
  5. SIN CANAL.
SAP y Retail ONE traen el canal en el archivo: no les aplica nada de esto."""
from collections import defaultdict
from sqlalchemy import select, and_, func, text
from forecast.models import Venta, MapeoCanal, Canal
from forecast.services.sincronizar import resolutor_canal, separar_etiquetas, vendedor_primero, SIN_CANAL
from forecast.services.util import norm, sumar_meses, ultimo_mes_cerrado

TIPOS = ("cliente", "vendedor", "equipo", "etiqueta")


async def reaplicar(db) -> dict:
    """Recalcula el canal de las ventas de Odoo con las reglas actuales. Devuelve cuantas lineas cambiaron de canal.
    Las ventas leidas antes de guardar equipo y etiquetas solo pueden moverse por excepcion de cliente."""
    resolver = await resolutor_canal(db)
    combos = (await db.execute(select(Venta.equipo, Venta.etiquetas, Venta.cliente, Venta.vendedor, Venta.canal, func.count(), func.sum(Venta.monto))
                                .where(Venta.erp_origen == "ODOO").group_by(Venta.equipo, Venta.etiquetas, Venta.cliente, Venta.vendedor, Venta.canal))).all()
    movidas, monto_mov, sin_datos = 0, 0.0, 0
    hacia = defaultdict(int)
    cambios = []
    for eq, et, cli, ven, canal, n, m in combos:
        if eq is None and et is None and ven is None:
            sin_datos += n
            nuevo = resolver(None, [], cli)
            if nuevo == SIN_CANAL:      # sin datos de origen no se puede decidir: se deja como esta
                continue
        else:
            nuevo = resolver(eq, separar_etiquetas(et), cli, ven)
        if nuevo == canal:
            continue
        cambios.append({"eq": eq or "", "et": et or "", "cli": cli or "", "ven": ven or "", "viejo": canal, "nuevo": nuevo})
        movidas += n
        monto_mov += float(m or 0)
        hacia[nuevo] += n
    if cambios:
        # una sola pasada sobre ventas: tabla temporal con los cambios y UPDATE ... FROM (con igualdad simple
        # para que la base use hash join; un UPDATE por combinacion recorria la tabla cientos de veces)
        await db.execute(text("CREATE TEMP TABLE IF NOT EXISTS _reasig (eq VARCHAR(150), et VARCHAR(500), cli VARCHAR(200), ven VARCHAR(150), viejo VARCHAR(80), nuevo VARCHAR(80))"))
        await db.execute(text("DELETE FROM _reasig"))
        for i in range(0, len(cambios), 1000):
            await db.execute(text("INSERT INTO _reasig (eq, et, cli, ven, viejo, nuevo) VALUES (:eq, :et, :cli, :ven, :viejo, :nuevo)"), cambios[i:i + 1000])
        await db.execute(text("""UPDATE fc_ventas SET canal = r.nuevo FROM _reasig r
            WHERE fc_ventas.erp_origen = 'ODOO' AND fc_ventas.canal = r.viejo
              AND COALESCE(fc_ventas.equipo, '') = r.eq AND COALESCE(fc_ventas.etiquetas, '') = r.et
              AND COALESCE(fc_ventas.cliente, '') = r.cli AND COALESCE(fc_ventas.vendedor, '') = r.ven"""))
        await db.execute(text("DELETE FROM _reasig"))
    await db.commit()
    return {"lineas_movidas": movidas, "monto_movido": round(monto_mov, 2), "hacia": dict(hacia), "lineas_sin_origen": sin_datos}


async def guardar_regla(db, tipo: str, valor: str, canal: str | None, prioridad: int = 0) -> None:
    """canal vacio = quitar la regla."""
    valor = str(valor or "").strip()
    if tipo not in TIPOS or not valor:
        raise ValueError("Tipo (cliente, vendedor, equipo o etiqueta) y valor son obligatorios.")
    r = (await db.execute(select(MapeoCanal).where(and_(MapeoCanal.tipo == tipo, MapeoCanal.valor == valor)))).scalar_one_or_none()
    if not canal:
        if r:
            await db.delete(r)
        await db.commit()
        return
    if not (await db.execute(select(Canal.id).where(Canal.nombre == canal))).scalar():
        raise ValueError(f"El canal '{canal}' no existe.")
    if r:
        r.canal, r.prioridad = canal, prioridad
    else:
        db.add(MapeoCanal(tipo=tipo, valor=valor, canal=canal, prioridad=prioridad))
    await db.commit()


async def fijar_orden(db, vendedor_manda: bool) -> None:
    from forecast.models import Parametro
    r = (await db.execute(select(Parametro).where(Parametro.clave == "canal_vendedor_primero"))).scalar_one_or_none()
    if r:
        r.valor = 1.0 if vendedor_manda else 0.0
    else:
        db.add(Parametro(clave="canal_vendedor_primero", valor=1.0 if vendedor_manda else 0.0))
    await db.commit()


async def mapa(db, meses: int = 24) -> dict:
    """Todo lo que hace falta para asignar canales en una sola vista: equipos y etiquetas vistos en las ventas,
    con su volumen y su regla; clientes sin canal; clientes con etiquetas en conflicto; cobertura."""
    desde = sumar_meses(ultimo_mes_cerrado(), -(meses - 1))
    reglas = list((await db.execute(select(MapeoCanal))).scalars())
    regla = {(r.tipo, norm(r.valor)): r for r in reglas}
    rows = (await db.execute(select(Venta.equipo, Venta.etiquetas, Venta.cliente, Venta.vendedor, Venta.canal, func.count(), func.sum(Venta.monto))
                             .where(and_(Venta.erp_origen == "ODOO", Venta.periodo >= desde))
                             .group_by(Venta.equipo, Venta.etiquetas, Venta.cliente, Venta.vendedor, Venta.canal))).all()
    nuevo_d = lambda: {"lineas": 0, "monto": 0.0, "clientes": set(), "rel": defaultdict(float), "canales": defaultdict(float)}
    equipos, etiquetas, vendedores = defaultdict(nuevo_d), defaultdict(nuevo_d), defaultdict(nuevo_d)
    sin = defaultdict(lambda: {"lineas": 0, "monto": 0.0, "equipos": set(), "etiquetas": set(), "vendedores": set()})
    cliente_ven = defaultdict(set)
    cliente_tags = defaultdict(set)
    cliente_monto = defaultdict(float)
    cliente_eq = defaultdict(set)
    total = con = 0.0
    sin_origen = 0
    def sumar(d, n, m, cli, canal, rel):
        d["lineas"] += n; d["monto"] += m; d["clientes"].add(cli); d["canales"][canal] += m
        if rel:
            d["rel"][rel] += m

    for eq, et, cli, ven, canal, n, m in rows:
        m = float(m or 0)
        cli = (cli or "").strip() or "Sin cliente"
        total += m
        if canal != SIN_CANAL:
            con += m
        if eq is None and et is None and ven is None:
            sin_origen += n
        if eq:
            sumar(equipos[eq], n, m, cli, canal, ven)
            cliente_eq[cli].add(eq)
        if ven:
            sumar(vendedores[ven], n, m, cli, canal, eq)
            cliente_ven[cli].add(ven)
        for t in separar_etiquetas(et):
            sumar(etiquetas[t], n, m, cli, canal, ven)
            cliente_tags[cli].add(t)
        cliente_monto[cli] += m
        if canal == SIN_CANAL:
            x = sin[cli]
            x["lineas"] += n; x["monto"] += m
            if eq:
                x["equipos"].add(eq)
            if ven:
                x["vendedores"].add(ven)
            x["etiquetas"].update(separar_etiquetas(et))

    def filas(dic, tipo):
        out = []
        for v, d in dic.items():
            r = regla.get((tipo, norm(v)))
            tot = d["monto"] or 1.0
            out.append({"valor": v, "lineas": d["lineas"], "monto": round(d["monto"], 2), "clientes": len(d["clientes"]),
                        "canal": r.canal if r else None, "prioridad": r.prioridad if r else 0,
                        # con quien se cruza: vendedores del equipo / equipos del vendedor (los 3 de mas venta)
                        "relacionados": [k for k, _ in sorted(d["rel"].items(), key=lambda x: -x[1])[:3]], "relacionados_total": len(d["rel"]),
                        # en que canales quedan hoy sus ventas (participacion)
                        "hoy": [{"canal": k, "part": round(val / tot, 3)} for k, val in sorted(d["canales"].items(), key=lambda x: -x[1])[:3]]})
        # reglas que existen pero ya no aparecen en las ventas del periodo
        vistos = {norm(x["valor"]) for x in out}
        for r in reglas:
            if r.tipo == tipo and norm(r.valor) not in vistos:
                out.append({"valor": r.valor, "lineas": 0, "monto": 0.0, "clientes": 0, "canal": r.canal, "prioridad": r.prioridad,
                            "relacionados": [], "relacionados_total": 0, "hoy": []})
        return sorted(out, key=lambda x: -x["monto"])

    # conflictos: cliente sin excepcion ni equipo con regla, cuyas etiquetas apuntan a canales distintos
    conflictos = []
    for cli, tags in cliente_tags.items():
        if (("cliente", norm(cli)) in regla) or any(("equipo", norm(e)) in regla for e in cliente_eq.get(cli, ())) \
                or any(("vendedor", norm(v)) in regla for v in cliente_ven.get(cli, ())):
            continue
        destinos = sorted({regla[("etiqueta", norm(t))].canal for t in tags if ("etiqueta", norm(t)) in regla})
        if len(destinos) > 1:
            # mismo orden que el resolutor: mayor prioridad y, si empatan, la primera en orden alfabetico
            ganadora = sorted((regla[("etiqueta", norm(t))] for t in tags if ("etiqueta", norm(t)) in regla), key=lambda r: (-(r.prioridad or 0), r.valor))[0]
            conflictos.append({"cliente": cli, "monto": round(cliente_monto[cli], 2), "etiquetas": sorted(tags), "canales": destinos,
                               "queda_en": ganadora.canal})
    excepciones = [{"cliente": r.valor, "canal": r.canal, "monto": round(cliente_monto.get(r.valor, 0.0), 2)} for r in reglas if r.tipo == "cliente"]
    lect = []
    cob = con / total if total else None
    if cob is not None:
        lect.append(f"{cob * 100:.1f} % de la venta de Odoo de los últimos {meses} meses tiene canal." +
                    (" Lo que queda sin canal no entra al forecast de ningún canal." if cob < 0.999 else ""))
    if sin:
        top = max(sin.items(), key=lambda x: x[1]["monto"])
        lect.append(f"El cliente sin canal con más venta es {top[0]} (${top[1]['monto']:,.0f}). Si comparte equipo o etiqueta con otros, conviene asignar ese equipo o etiqueta en vez de una excepción.")
    if conflictos:
        lect.append(f"{len(conflictos)} cliente{'s' if len(conflictos) != 1 else ''} trae{'n' if len(conflictos) != 1 else ''} etiquetas que apuntan a canales distintos; revísalos en Conflictos.")
    mixtos = [v for v, d in vendedores.items() if len(d["rel"]) > 1 and max(d["rel"].values()) / (d["monto"] or 1) < 0.9]
    if mixtos:
        lect.append(f"{len(mixtos)} vendedor{'es' if len(mixtos) != 1 else ''} vende{'n' if len(mixtos) != 1 else ''} en más de un equipo de ventas: si sus pedidos deben ir al canal del equipo, cambia el orden a \"manda el equipo\".")
    if sin_origen:
        lect.append(f"{sin_origen:,} líneas se leyeron antes de guardar vendedor, equipo y etiquetas: las reglas nuevas no las mueven hasta leer el historial completo una vez (Cargas).")
    return {"meses": meses, "cobertura": round(cob, 4) if cob is not None else None, "monto_total": round(total, 2), "monto_sin_canal": round(total - con, 2),
            "vendedor_primero": await vendedor_primero(db),
            "vendedores": filas(vendedores, "vendedor"), "equipos": filas(equipos, "equipo"), "etiquetas": filas(etiquetas, "etiqueta"),
            "sin_canal": sorted([{"cliente": c, "lineas": d["lineas"], "monto": round(d["monto"], 2), "equipos": sorted(d["equipos"]),
                                  "vendedores": sorted(d["vendedores"]), "etiquetas": sorted(d["etiquetas"])}
                                 for c, d in sin.items()], key=lambda x: -x["monto"])[:300],
            "conflictos": sorted(conflictos, key=lambda x: -x["monto"])[:300], "excepciones": sorted(excepciones, key=lambda x: -x["monto"]),
            "lineas_sin_origen": sin_origen, "lecturas": lect}
