"""Inventario: agregar al conteo productos que no se contaron al inicio, como incidencia (ubicacion + lista de productos).
Lo puede hacer cualquier auditor del conteo. Cada producto queda como incidencia y como renglon del conteo, con huella en el historial."""
import uuid
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import InvConteoLinea, InvIncidencia
from routers.inventario import inv_user, exige, conteo_o_404, ubic_conteo, lineas_de, claves_conocidas, valida_captura_previa, log
from services.inv_core import ahora, norm_clave, num, txt

router = APIRouter()
MAX_ITEMS = 60


@router.post("/conteos/{id_}/incidencias/agregar-productos")
async def api_agregar_productos(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(inv_user)):
    """body: {codigo, productos: [{producto, cantidad, descripcion?}], detalle?, confirmar?}"""
    exige(u, 2)
    c = await conteo_o_404(db, id_)
    if c.estatus == "cerrado": raise HTTPException(409, "El conteo esta cerrado")
    if c.estatus == "pausado": raise HTTPException(409, "El conteo esta en PAUSA. Un gestor debe reanudarlo para agregar productos.")
    cod = txt(body.get("codigo")).upper()
    if not cod: raise HTTPException(422, "Indica la ubicacion")
    ub = await ubic_conteo(db, id_, cod)
    if ub.estado == "pendiente":
        raise HTTPException(409, f"La ubicacion {cod} aun no se cuenta: incluye esos productos en su captura normal.")
    if ub.estado == "reconteo":
        raise HTTPException(409, f"La ubicacion {cod} esta en reconteo: incluye esos productos al capturar el reconteo.")
    crudo = body.get("productos") or []
    if not isinstance(crudo, list) or not crudo: raise HTTPException(422, "Agrega al menos un producto")
    if len(crudo) > MAX_ITEMS: raise HTTPException(422, f"Maximo {MAX_ITEMS} productos por vez")
    items = {}   # clave en mayusculas -> {producto, cantidad, descripcion}
    for x in crudo:
        prod = txt(x.get("producto") if isinstance(x, dict) else "")[:60]
        try: cant = float(x.get("cantidad"))
        except (TypeError, ValueError, AttributeError): cant = 0
        if not prod: raise HTTPException(422, "Falta la clave o numero de parte de un producto")
        if not cant > 0: raise HTTPException(422, f"La cantidad de «{prod}» debe ser un numero mayor a 0")
        k = prod.upper()
        if k in items: items[k]["cantidad"] += cant
        else: items[k] = {"producto": prod, "cantidad": cant, "descripcion": txt(x.get("descripcion"))[:250]}
    cache = await claves_conocidas(db)
    items = {txt(cache.get(norm_clave(it["producto"]), it["producto"])).upper(): {**it, "producto": txt(cache.get(norm_clave(it["producto"]), it["producto"]))} for it in items.values()}
    lineas = {txt(l.producto).upper(): l for l in await lineas_de(db, id_) if l.codigo == ub.codigo}
    if not body.get("confirmar"):
        ya = [f"«{it['producto']}» ya tiene {num(lineas[k].contado):g} contadas en {cod}; se sumarian {it['cantidad']:g} mas" for k, it in items.items() if k in lineas and lineas[k].contado is not None]
        if ya: raise HTTPException(409, "CONFIRMAR:" + "\n".join(ya) + "\n\n¿Guardar tal cual?")
        nuevos = {it["producto"]: {"contado": it["cantidad"]} for k, it in items.items() if k not in lineas}
        if nuevos:
            valida_captura_previa(body, nuevos, {}, lambda: cache)
    t = ahora(); inc_ids, resumen = [], []
    nota = txt(body.get("detalle"))[:600]
    for k, it in items.items():
        l = lineas.get(k)
        if l is not None:
            antes = num(l.contado)
            l.contado = (l.contado or 0) + it["cantidad"]; l.veces = (l.veces or 0) + 1; l.contado_por = u["email"]; l.fecha_conteo = t
            texto = f"Se sumaron {it['cantidad']:g} a lo ya contado ({antes:g}); ahora {l.contado:g}"
        else:
            db.add(InvConteoLinea(id_conteo=id_, codigo=ub.codigo, producto=it["producto"], producto_desc=it["descripcion"], esperado=0, contado=it["cantidad"], inesperado=True,
                                  veces=1, contado_por=u["email"], fecha_conteo=t, origen="agregado"))
            texto = f"Producto agregado al conteo: {it['cantidad']:g} pzs"
        iid = "INC-" + uuid.uuid4().hex[:8].upper(); inc_ids.append(iid)
        db.add(InvIncidencia(id=iid, id_conteo=id_, fecha=t, reportado_por=u["email"], auditor=u["email"], codigo=ub.codigo, producto=it["producto"], producto_desc=it["descripcion"],
                             tipo="productos_agregados", cantidad=it["cantidad"], impacto="No aplica", accion="Se dejó en sitio", detalle=(texto + ("" if not nota else ". " + nota))[:1000], estado="abierta"))
        resumen.append(f"{it['producto']}={it['cantidad']:g}")
    await log(db, u["email"], "AGREGA_PRODUCTOS", f"{id_} {ub.codigo}: " + ", ".join(resumen) + f" ({', '.join(inc_ids)})")
    await db.commit()
    return {"ok": True, "agregados": len(items), "incidencias": inc_ids}
