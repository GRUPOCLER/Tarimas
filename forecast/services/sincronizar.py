"""Guarda en el modelo comun lo que entregan los conectores. Misma funcion para Odoo y para archivos SAP/R1."""
import json
from datetime import date, timedelta
from sqlalchemy import select, delete, insert, and_
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.models import Venta, StockFoto, OcAbierta, StockSeguridad, Producto, Equivalencia, MapeoCanal, Canal, Carga
from forecast.conectores.base import SIN_CANAL
from forecast.services.util import periodo, hoy, norm


class ErrorCarga(Exception):
    def __init__(self, mensaje, errores=None):
        super().__init__(mensaje)
        self.errores = errores or []


async def _equivalencias(db, erp) -> dict:
    return {r.sku_origen: r.sku for r in (await db.execute(select(Equivalencia).where(Equivalencia.erp_origen == erp))).scalars()}


async def _canales(db) -> dict:
    return {norm(c.nombre): c.nombre for c in (await db.execute(select(Canal))).scalars()}


SEP_ETIQUETAS = " | "


def unir_etiquetas(etiquetas) -> str | None:
    t = [str(x).strip() for x in (etiquetas or []) if str(x).strip()]
    return SEP_ETIQUETAS.join(sorted(set(t)))[:500] or None


def separar_etiquetas(texto) -> list:
    return [x for x in (texto or "").split(SEP_ETIQUETAS) if x]


async def vendedor_primero(db) -> bool:
    """Que manda despues de la excepcion por cliente: el vendedor (por omision) o el equipo de ventas del pedido."""
    from forecast.models import Parametro
    v = (await db.execute(select(Parametro.valor).where(Parametro.clave == "canal_vendedor_primero"))).scalar()
    return True if v is None else bool(v)


async def resolutor_canal(db):
    """Funcion (equipo, etiquetas, cliente, vendedor) -> canal. Orden: excepcion por cliente > vendedor > equipo de
    ventas (o equipo > vendedor, segun la configuracion) > etiqueta (mayor prioridad; si empatan, orden alfabetico) > SIN CANAL."""
    reglas = list((await db.execute(select(MapeoCanal).order_by(MapeoCanal.prioridad.desc(), MapeoCanal.valor))).scalars())
    por_cliente = {norm(r.valor): r.canal for r in reglas if r.tipo == "cliente"}
    por_vendedor = {norm(r.valor): r.canal for r in reglas if r.tipo == "vendedor"}
    por_equipo = {norm(r.valor): r.canal for r in reglas if r.tipo == "equipo"}
    por_etiqueta = [(norm(r.valor), r.canal) for r in reglas if r.tipo == "etiqueta"]
    orden = [(por_vendedor, "v"), (por_equipo, "e")] if await vendedor_primero(db) else [(por_equipo, "e"), (por_vendedor, "v")]

    def resolver(equipo, etiquetas, cliente=None, vendedor=None):
        if cliente and norm(cliente) in por_cliente:
            return por_cliente[norm(cliente)]
        for tabla, k in orden:
            x = vendedor if k == "v" else equipo
            if x and norm(x) in tabla:
                return tabla[norm(x)]
        tn = {norm(t) for t in etiquetas or []}
        for valor, canal in por_etiqueta:
            if valor in tn:
                return canal
        return SIN_CANAL
    return resolver


async def _productos(db, prods: list):
    if not prods:
        return
    existentes = {p.sku: p for p in (await db.execute(select(Producto).where(Producto.sku.in_([p["sku"] for p in prods])))).scalars()}
    unidos = {}
    for x in prods:                      # el mismo SKU llega de ventas, stock, OC y reglas: se juntan sus datos
        u = unidos.setdefault(x["sku"], {})
        u.update({k: v for k, v in x.items() if v is not None or k not in u})
    for p in unidos.values():
        p = {**p, "sku": str(p["sku"])[:80], "descripcion": str(p.get("descripcion") or "")[:300], "categoria": str(p.get("categoria") or "")[:150]}
        if p["sku"] in existentes:
            e = existentes[p["sku"]]
            e.descripcion, e.categoria, e.costo, e.precio = p["descripcion"], p["categoria"], p["costo"], p["precio"]
            if "lead_time_odoo" in p:
                e.lead_time_odoo = p["lead_time_odoo"]
            if "moq_odoo" in p:
                e.moq_odoo = p["moq_odoo"]
            if p.get("ultima_compra"):
                e.ultima_compra, e.ultima_compra_cant, e.ultima_compra_proveedor = p["ultima_compra"], p.get("ultima_compra_cant"), p.get("ultima_compra_proveedor")
        else:
            db.add(Producto(**p))


async def guardar(db: AsyncSession, erp: str, datos: dict, corte: date, usuario: str, archivo: str = "", desde: date = None) -> dict:
    """datos: {'ventas', 'stock', 'oc', 'seguridad', 'productos', 'hojas'(opcional)}. Reemplaza lo del mismo origen."""
    equiv = await _equivalencias(db, erp)
    canales = await _canales(db)
    resolver = await resolutor_canal(db) if erp == "ODOO" else None
    sin_homologar = set()

    def sku_de(s):
        s = norm(s)[:80]
        if s in equiv:
            return equiv[s]
        if erp != "ODOO":
            sin_homologar.add(s)
        return s

    resumen = {"erp": erp, "corte": corte.isoformat()}
    ventas = datos.get("ventas")
    if ventas is not None:
        filas, errores = [], []
        for v in ventas:
            if erp == "ODOO":
                canal = resolver(v.get("equipo"), v.get("etiquetas"), v.get("cliente"), v.get("vendedor"))
            else:
                canal = canales.get(norm(v["canal"]))
                if not canal:
                    if len(errores) < 50:
                        errores.append(f"Canal no registrado: '{v['canal']}' (SKU {v['sku_origen']}, {v['fecha']}). Regístralo en Administración o corrige el archivo.")
                    continue
            filas.append({"erp_origen": erp, "ref_origen": v["ref"][:80], "fecha": v["fecha"], "periodo": periodo(v["fecha"]),
                          "sku": sku_de(v["sku_origen"]), "canal": canal, "almacen": (v.get("almacen") or "")[:80],
                          "cliente": (v.get("cliente") or "")[:200], "documento": (v.get("documento") or "")[:80],
                          "cantidad": v["cantidad"], "monto": v["monto"], "vendedor": (v.get("vendedor") or "")[:150] or None,
                          "equipo": (v.get("equipo") or "")[:150] or None, "etiquetas": unir_etiquetas(v.get("etiquetas"))})
        if errores:
            raise ErrorCarga("Hay canales que no existen en el catálogo. No se guardó nada.", errores)
        if erp == "ODOO":
            await db.execute(delete(Venta).where(and_(Venta.erp_origen == erp, Venta.fecha >= desde)))
        elif filas:
            await db.execute(delete(Venta).where(and_(Venta.erp_origen == erp, Venta.fecha >= min(f["fecha"] for f in filas),
                                                      Venta.fecha <= max(f["fecha"] for f in filas))))
        # referencias repetidas dentro del mismo lote: se suman
        unicas = {}
        for f in filas:
            if f["ref_origen"] in unicas:
                unicas[f["ref_origen"]]["cantidad"] += f["cantidad"]
                unicas[f["ref_origen"]]["monto"] += f["monto"]
            else:
                unicas[f["ref_origen"]] = f
        lista = list(unicas.values())
        refs = list(unicas)
        for i in range(0, len(refs), 900):   # una linea pudo entrar antes con otra fecha (pedido re-fechado)
            await db.execute(delete(Venta).where(and_(Venta.erp_origen == erp, Venta.ref_origen.in_(refs[i:i + 900]))))
        for i in range(0, len(lista), 5000):
            await db.execute(insert(Venta), lista[i:i + 5000])
        resumen["ventas"] = len(unicas)
        resumen["sin_canal"] = sum(1 for f in unicas.values() if f["canal"] == SIN_CANAL)

    stock = datos.get("stock")
    if stock is not None:
        await db.execute(delete(StockFoto).where(and_(StockFoto.erp_origen == erp, StockFoto.fecha == corte)))
        agg = {}
        for s in stock:
            k = (sku_de(s["sku_origen"]), (s.get("almacen") or "")[:80])
            a = agg.setdefault(k, {"fecha": corte, "erp_origen": erp, "sku": k[0], "almacen": k[1], "cantidad": 0.0, "reservado": 0.0})
            a["cantidad"] += s["cantidad"]
            a["reservado"] += s.get("reservado") or 0
        if agg:
            await db.execute(insert(StockFoto), list(agg.values()))
        resumen["stock"] = len(agg)

    oc = datos.get("oc")
    if oc is not None:
        await db.execute(delete(OcAbierta).where(OcAbierta.erp_origen == erp))
        if oc:
            await db.execute(insert(OcAbierta), [{"erp_origen": erp, "referencia": (o.get("referencia") or "")[:80], "sku": sku_de(o["sku_origen"]),
                                                  "almacen": (o.get("almacen") or "")[:80], "cantidad_pendiente": o["cantidad_pendiente"],
                                                  "fecha_esperada": o.get("fecha_esperada"), "proveedor": (o.get("proveedor") or "")[:200], "corte": corte,
                                                  "tipo": o.get("tipo") or "firme", "fecha_orden": o.get("fecha_orden")} for o in oc])
        resumen["oc"] = len(oc)

    ss = datos.get("seguridad")
    if ss is not None:
        await db.execute(delete(StockSeguridad).where(StockSeguridad.erp_origen == erp))
        if ss:
            await db.execute(insert(StockSeguridad), [{"erp_origen": erp, "sku": sku_de(s["sku_origen"]), "almacen": (s.get("almacen") or "")[:80],
                                                       "minimo": s["minimo"], "maximo": s.get("maximo") or 0, "disparador": s.get("disparador") or "",
                                                       "corte": corte} for s in ss])
        resumen["seguridad"] = len(ss)
        resumen["reglas_automaticas"] = sum(1 for s in ss if s.get("disparador") == "auto")

    await _productos(db, datos.get("productos") or [])
    if sin_homologar:
        conocidos = {p for p in (await db.execute(select(Producto.sku).where(Producto.sku.in_(list(sin_homologar))))).scalars()}
        nuevos = sin_homologar - conocidos
        for s in nuevos:
            db.add(Producto(sku=s, descripcion=f"(sin homologar, viene de {erp})"))
        resumen["sin_homologar"] = sorted(nuevos)[:200]
        resumen["sin_homologar_total"] = len(nuevos)
    db.add(Carga(erp_origen=erp, tipo="sincronizacion" if erp == "ODOO" else "archivo", archivo=archivo[:200], corte=corte,
                 resumen=json.dumps(resumen, ensure_ascii=False), usuario=usuario))
    await db.commit()
    return resumen


async def sincronizar_odoo(db: AsyncSession, usuario: str, meses: int = 48, partes=("ventas", "stock", "oc", "seguridad")) -> dict:
    from forecast.conectores import odoo_conector as oc
    desde = hoy().replace(day=1) - timedelta(days=31 * meses)
    desde = desde.replace(day=1)
    datos, prods = {}, []
    if "ventas" in partes:
        datos["ventas"], p = await oc.ventas(desde)
        prods += p
    if "stock" in partes:
        datos["stock"], p = await oc.stock()
        prods += p
    if "oc" in partes:
        datos["oc"], p = await oc.oc_abiertas()
        prods += p
    if "seguridad" in partes:
        datos["seguridad"], p = await oc.seguridad()
        prods += p
    datos["productos"] = prods
    r = await guardar(db, "ODOO", datos, hoy(), usuario, desde=desde)
    if "ventas" in partes:
        r["ventas_excluidas"] = oc.ULTIMA_EXCLUSION   # que se dejo fuera y por que (servicios, no inventariables, categorias...)
    return r
