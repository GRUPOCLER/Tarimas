"""Administracion: canales, mapeo de canal (equipo/etiqueta de Odoo), equivalencias de SKU, productos, Odoo y bitacora."""
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from fastapi.responses import Response
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import Canal, Equivalencia, Producto, Bitacora, Usuario, Parametro
from forecast.auth import solo_admin, planeacion, lectura, bitacora, puede_costo
from forecast.conectores.base import ERPS, SIN_CANAL
from forecast.services import odoo
from forecast.services.util import norm, leer_hojas, excel

router = APIRouter()


@router.get("/canales")
async def canales(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    return [{"id": c.id, "nombre": c.nombre, "orden": c.orden, "activo": c.activo}
            for c in (await db.execute(select(Canal).order_by(Canal.orden, Canal.nombre))).scalars()]


@router.post("/canales")
async def guardar_canal(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    nombre = " ".join(str(body.get("nombre", "")).split())
    if not nombre or nombre.upper() == SIN_CANAL:
        raise HTTPException(400, "Escribe un nombre de canal válido.")
    c = (await db.execute(select(Canal).where(Canal.id == body.get("id")))).scalar_one_or_none() if body.get("id") else None
    if not c:
        if (await db.execute(select(Canal).where(func.upper(Canal.nombre) == nombre.upper()))).scalar_one_or_none():
            raise HTTPException(400, "Ese canal ya existe.")
        c = Canal(nombre=nombre)
        db.add(c)
    c.orden, c.activo = int(body.get("orden") or 0), bool(body.get("activo", True))
    await db.commit()
    await bitacora(db, u.usuario, "canal", nombre)
    return {"id": c.id, "nombre": c.nombre}


@router.get("/canales/mapa")
async def mapa_canales(meses: int = 24, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    """Vista unica para asignar canales: equipos, etiquetas, clientes sin canal, conflictos, excepciones y cobertura."""
    from forecast.services import canales
    return await canales.mapa(db, max(3, min(60, meses)))


@router.put("/canales/orden")
async def orden_canales(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    """{manda: 'vendedor' | 'equipo'}: que regla gana cuando el vendedor y el equipo del pedido apuntan a canales distintos."""
    from forecast.services import canales
    manda = body.get("manda")
    if manda not in ("vendedor", "equipo"):
        raise HTTPException(400, "Indica si manda el vendedor o el equipo.")
    await canales.fijar_orden(db, manda == "vendedor")
    r = await canales.reaplicar(db)
    await bitacora(db, u.usuario, "mapeo_orden", f"manda {manda}; {r['lineas_movidas']} líneas reasignadas")
    return {"ok": True, **r}


@router.put("/canales/regla")
async def guardar_regla(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    """{tipo: cliente|vendedor|equipo|etiqueta, valor, canal (vacio = quitar), prioridad}. Se aplica de inmediato a las ventas
    de Odoo ya cargadas (no hace falta volver a sincronizar)."""
    from forecast.services import canales
    tipo, valor, canal = body.get("tipo"), str(body.get("valor", "")).strip(), str(body.get("canal") or "").strip() or None
    try:
        await canales.guardar_regla(db, tipo, valor, canal, int(body.get("prioridad") or 0))
    except ValueError as e:
        raise HTTPException(400, str(e))
    r = await canales.reaplicar(db)
    await bitacora(db, u.usuario, "mapeo", f"{tipo} '{valor}' -> {canal or 'sin regla'}; {r['lineas_movidas']} líneas reasignadas")
    return {"ok": True, **r}


@router.get("/odoo/estado")
async def estado_odoo(u: Usuario = Depends(planeacion)):
    return await odoo.estado()


@router.get("/odoo/diagnostico")
async def diagnostico_odoo(u: Usuario = Depends(planeacion)):
    from forecast.conectores import odoo_conector
    return await odoo_conector.diagnostico()


@router.get("/equivalencias")
async def equivalencias(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    return [{"id": e.id, "erp_origen": e.erp_origen, "sku_origen": e.sku_origen, "sku": e.sku}
            for e in (await db.execute(select(Equivalencia).order_by(Equivalencia.erp_origen, Equivalencia.sku_origen))).scalars()]


@router.get("/equivalencias/plantilla")
async def plantilla_equivalencias(u: Usuario = Depends(lectura)):
    datos = excel({"EQUIVALENCIAS": (["ERP_ORIGEN", "SKU_ORIGEN", "SKU"], [["SAP", "A-123", "ABC-123"], ["R1", "7501234", "ABC-123"]])})
    return Response(datos, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="plantilla_equivalencias.xlsx"'})


@router.post("/equivalencias/cargar")
async def cargar_equivalencias(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    hojas = leer_hojas(archivo.filename or "", await archivo.read())
    filas = next(iter(hojas.values()), [])
    if not filas or not all(c in filas[0] for c in ("ERP_ORIGEN", "SKU_ORIGEN", "SKU")):
        raise HTTPException(400, "El archivo debe traer las columnas ERP_ORIGEN, SKU_ORIGEN y SKU.")
    errores, nuevas = [], {}
    for i, f in enumerate(filas, start=2):
        erp, so, s = norm(f.get("ERP_ORIGEN")), norm(f.get("SKU_ORIGEN")), norm(f.get("SKU"))
        if erp not in ERPS or erp == "ODOO" or not so or not s:
            errores.append(f"Fila {i}: ERP_ORIGEN debe ser SAP o R1 y los SKU no pueden ir vacíos.")
            continue
        nuevas[(erp, so)] = s
    if errores:
        raise HTTPException(400, {"mensaje": "No se guardó nada.", "errores": errores[:50]})
    for (erp, so), s in nuevas.items():
        e = (await db.execute(select(Equivalencia).where(Equivalencia.erp_origen == erp, Equivalencia.sku_origen == so))).scalar_one_or_none()
        if e:
            e.sku = s
        else:
            db.add(Equivalencia(erp_origen=erp, sku_origen=so, sku=s))
    await db.commit()
    await bitacora(db, u.usuario, "equivalencias", f"{len(nuevas)} filas")
    return {"guardadas": len(nuevas), "aviso": "Las ventas ya cargadas conservan el SKU con el que entraron; vuelve a subir el archivo de la semana para aplicar la equivalencia."}


@router.get("/productos")
async def productos(q: str = "", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    qq = select(Producto)
    if q.strip():
        t = f"%{q.strip()}%"
        qq = qq.where(Producto.sku.ilike(t) | Producto.descripcion.ilike(t))
    return [{"sku": p.sku, "descripcion": p.descripcion, "categoria": p.categoria, "costo": p.costo if puede_costo(u) else None, "lead_time_meses": p.lead_time_meses,
             "lead_time_odoo": p.lead_time_odoo, "moq": p.moq, "moq_odoo": p.moq_odoo, "multiplo": p.multiplo, "criticidad": p.criticidad}
            for p in (await db.execute(qq.order_by(Producto.sku).limit(50))).scalars()]


@router.patch("/productos/{sku}")
async def editar_producto(sku: str, body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    p = (await db.execute(select(Producto).where(Producto.sku == sku))).scalar_one_or_none()
    if not p:
        raise HTTPException(404, "Producto no encontrado.")
    cambios = []
    for campo, minimo, maximo in (("lead_time_meses", 0, 36), ("moq", 0, 1e7), ("multiplo", 0, 1e6), ("criticidad", 0.5, 2)):
        if campo not in body:
            continue
        v = body.get(campo)
        if v in (None, ""):
            setattr(p, campo, None)
        else:
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"Valor inválido para {campo}.")
            if not minimo <= v <= maximo:
                raise HTTPException(400, f"{campo} debe estar entre {minimo} y {maximo:g}.")
            setattr(p, campo, v)
        cambios.append(f"{campo}={getattr(p, campo)}")
    await db.commit()
    await bitacora(db, u.usuario, "producto", f"{sku}: {', '.join(cambios)}")
    return {"ok": True}


@router.get("/parametros")
async def ver_parametros(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    from forecast.services import politica
    return await politica.listar(db)


@router.put("/parametros")
async def guardar_parametros(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    """body: {clave: valor}. Los porcentajes llegan como fraccion (0.238 = 23.8 %)."""
    from forecast.services import politica
    cambios = []
    for k, v in body.items():
        if k not in politica.PARAMETROS:
            raise HTTPException(400, f"Parámetro desconocido: {k}")
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"Valor inválido para {k}.")
        if v < 0 or (k in politica.PORCENTAJES and v > 1):
            raise HTTPException(400, f"Valor fuera de rango para {k}.")
        if k == "periodo_revision" and not 0.25 <= v <= 6:
            raise HTTPException(400, "El periodo de revisión debe estar entre 0.25 y 6 meses.")
        r = (await db.execute(select(Parametro).where(Parametro.clave == k))).scalar_one_or_none()
        if r:
            r.valor, r.actualizado_por = v, u.usuario
        else:
            db.add(Parametro(clave=k, valor=v, actualizado_por=u.usuario))
        cambios.append(f"{k}={v:g}")
    val = await politica.leer(db)
    for k, v in body.items():
        val[k] = float(v)
    if val["ns_piso"] > val["ns_techo"]:
        raise HTTPException(400, "El nivel de servicio mínimo no puede ser mayor que el máximo.")
    if val["rentabilidad_minima"] > val["rentabilidad_clara"]:
        raise HTTPException(400, "La rentabilidad mínima no puede ser mayor que la rentabilidad clara.")
    await db.commit()
    await bitacora(db, u.usuario, "parametros", ", ".join(cambios))
    return await politica.listar(db)


@router.get("/productos/plantilla")
async def plantilla_productos(u: Usuario = Depends(lectura)):
    return Response(excel({"PRODUCTOS": (["SKU", "LEAD_TIME_MESES", "MOQ", "MULTIPLO", "CRITICIDAD"], [["ABC-123", 3.5, 50, 10, 1.1]])}),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="plantilla_parametros_producto.xlsx"'})


@router.post("/productos/cargar")
async def cargar_productos(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: Usuario = Depends(planeacion)):
    """Carga masiva de lead time, MOQ, multiplo y criticidad por SKU. Celda vacia = no cambia."""
    hojas = leer_hojas(archivo.filename or "", await archivo.read())
    filas = hojas.get("PRODUCTOS") or next(iter(hojas.values()), [])
    campos = {"LEAD_TIME_MESES": ("lead_time_meses", 0, 36), "MOQ": ("moq", 0, 1e7), "MULTIPLO": ("multiplo", 0, 1e6), "CRITICIDAD": ("criticidad", 0.5, 2)}
    errores, cambios = [], []
    existentes = {p.sku: p for p in (await db.execute(select(Producto).where(Producto.sku.in_([norm(f.get("SKU")) for f in filas])))).scalars()}
    for i, f in enumerate(filas, start=2):
        sku = norm(f.get("SKU"))
        if not sku:
            continue
        p = existentes.get(sku)
        if not p:
            errores.append(f"Fila {i}: el SKU {sku} no existe. Sincroniza Odoo o carga el archivo semanal primero.")
            continue
        nuevo = {}
        for col, (campo, mn, mx) in campos.items():
            v = f.get(col)
            if v in (None, ""):
                continue
            try:
                v = float(v)
            except (TypeError, ValueError):
                errores.append(f"Fila {i}: {col} no es número.")
                continue
            if not mn <= v <= mx:
                errores.append(f"Fila {i}: {col} fuera de rango ({mn} a {mx:g}).")
                continue
            nuevo[campo] = v
        cambios.append((p, nuevo))
        if len(errores) >= 50:
            break
    if errores:
        raise HTTPException(400, {"mensaje": "El archivo tiene errores. No se guardó nada.", "errores": errores[:50]})
    for p, nuevo in cambios:
        for k, v in nuevo.items():
            setattr(p, k, v)
    await db.commit()
    await bitacora(db, u.usuario, "productos", f"{len(cambios)} SKU actualizados por archivo")
    return {"actualizados": len(cambios)}


@router.get("/bitacora")
async def ver_bitacora(db: AsyncSession = Depends(get_db), u: Usuario = Depends(solo_admin)):
    return [{"usuario": b.usuario, "accion": b.accion, "detalle": b.detalle, "fecha": b.fecha.isoformat() if b.fecha else None}
            for b in (await db.execute(select(Bitacora).order_by(Bitacora.id.desc()).limit(300))).scalars()]
