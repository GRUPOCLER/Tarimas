"""Mesa de Control E-commerce (modulo de pruebas). Fase 1: acceso por puesto, parametros, bitacora, diagnostico de Odoo y partidas no enviadas (CU-14 a CU-17).
Odoo es solo lectura: la herramienta nunca crea ni modifica registros alla."""
import json
import datetime as dt
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Response
from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
import models.models as M
from services.permisos import acceso_modulo
from services import mesa_core as C

router = APIRouter()
get_user = acceso_modulo("mesa_ecom")


def t(v): return "" if v is None else str(v).strip()
def iso(d): return d.isoformat() if d else None


def exige(u, accion):
    if not C.puede(u["rol"], accion):
        raise HTTPException(403, "Tu puesto no puede hacer esta accion.")


async def bit(db, u, entidad, folio, accion, detalle=""):
    db.add(M.MesaBitacora(fecha=C.ahora_mx(), usuario=u if isinstance(u, str) else u["sub"], entidad=entidad, folio=folio, accion=accion, detalle=t(detalle)[:2000]))


async def params(db) -> dict:
    p = {k: v[0] for k, v in C.PARAMETROS.items()}
    for r in (await db.execute(select(M.MesaParametro))).scalars().all():
        if r.clave in p: p[r.clave] = r.valor if r.valor is not None else p[r.clave]
    return p


async def plataformas_de(db, u):
    """None = todas; lista = solo esas (Coordinador de Plataforma)."""
    if u["rol"] != "coord_plataforma": return None
    return [r.plataforma for r in (await db.execute(select(M.MesaUsuarioPlat).where(M.MesaUsuarioPlat.usuario == u["sub"]))).scalars().all()]


def ser(x, p, hoy=None):
    dias = C.dias_espera(x.fecha_resguardo, hoy) if x.estado == "RESGUARDADA" else 0
    return {"id": x.id, "estado": x.estado, "fecha_no_envio": iso(x.fecha_no_envio), "fecha_reporte": iso(x.fecha_reporte), "reportada_por": x.reportada_por, "plataforma": x.plataforma,
            "tanda_folio": x.tanda_folio, "venta_folio": x.venta_folio, "sku": x.sku, "descripcion": x.descripcion, "piezas": x.piezas, "causa": x.causa, "causa_txt": C.CAUSAS.get(x.causa, x.causa),
            "causa_detalle": x.causa_detalle, "tiene_factura_raiker": bool(x.tiene_factura_raiker), "ubicacion_resguardo": x.ubicacion_resguardo, "evidencia": x.evidencia,
            "fecha_resguardo": iso(x.fecha_resguardo), "resguardada_por": x.resguardada_por, "venta_nueva": x.venta_nueva, "fecha_reutiliza": iso(x.fecha_reutiliza),
            "fecha_devolucion": iso(x.fecha_devolucion), "solicitada_por": x.solicitada_por, "motivo_devolucion": x.motivo_devolucion, "fecha_cierre": iso(x.fecha_cierre),
            "nc_encontradas": C.parse_json(x.nc_encontradas, []), "dias_espera": dias,
            "alerta": C.alerta_exc(x.estado, dias, int(p["dias_aviso_exc"] or 4), int(p["dias_vencida_exc"] or 5)),
            "extemporanea": bool(x.fecha_no_envio and x.fecha_reporte and x.fecha_no_envio.date() < x.fecha_reporte.date())}


async def _exc(db, id_, u=None) -> M.MesaExcepcion:
    x = await db.get(M.MesaExcepcion, t(id_))
    if not x: raise HTTPException(404, "No encontre esa excepcion.")
    if u is not None:
        pl = await plataformas_de(db, u)
        if pl is not None and x.plataforma not in pl: raise HTTPException(403, "Esa excepcion es de una plataforma que no tienes asignada.")
    return x


# ───────────────────────── sesion y bandeja ─────────────────────────
@router.get("/yo")
async def api_yo(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    p = await params(db)
    return {"usuario": u["sub"], "rol": u["rol"], "permisos": C.permisos_de(u["rol"]), "plataformas": await plataformas_de(db, u), "plataformas_todas": [x.strip() for x in p["plataformas"].split(",") if x.strip()],
            "causas": C.CAUSAS}


async def _lista(db, u, estado="", q="", plataforma=""):
    g = select(M.MesaExcepcion)
    if estado: g = g.where(M.MesaExcepcion.estado == estado)
    if plataforma: g = g.where(M.MesaExcepcion.plataforma == plataforma)
    pl = await plataformas_de(db, u)
    if pl is not None: g = g.where(M.MesaExcepcion.plataforma.in_(pl or ["__ninguna__"]))
    if q:
        like = f"%{q}%"
        g = g.where(M.MesaExcepcion.id.ilike(like) | M.MesaExcepcion.sku.ilike(like) | M.MesaExcepcion.venta_folio.ilike(like) | M.MesaExcepcion.tanda_folio.ilike(like))
    return (await db.execute(g.order_by(M.MesaExcepcion.fecha_reporte.desc()))).scalars().all()


@router.get("/bandeja")
async def api_bandeja(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Lo que le toca hacer a cada puesto, primero lo vencido."""
    p = await params(db); r = u["rol"]; pend = []
    est = {"dev_op": ["REPORTADA"], "dev_adm": ["RESGUARDADA"], "facturista": ["DEVOLUCION"], "admin": ["REPORTADA", "RESGUARDADA", "DEVOLUCION"],
           "coord_operativa": ["REPORTADA"], "coord_plataforma": ["REPORTADA"]}.get(r, [])
    for x in await _lista(db, u):
        if x.estado in est: pend.append(ser(x, p))
    orden = {"vencida": 0, "aviso": 1, "": 2}
    pend.sort(key=lambda s: (orden[s["alerta"]], -s["dias_espera"], s["fecha_reporte"] or ""))
    txt_est = {"REPORTADA": "Recibir y resguardar la partida", "RESGUARDADA": "Decidir: reutilizar o solicitar devolucion", "DEVOLUCION": "Emitir la nota de credito en Odoo con la referencia"}
    return {"pendientes": [{**s, "accion": txt_est[s["estado"]]} for s in pend], "vencidas": sum(1 for s in pend if s["alerta"] == "vencida"), "avisos": sum(1 for s in pend if s["alerta"] == "aviso")}


# ───────────────────────── partidas no enviadas ─────────────────────────
@router.get("/excepciones")
async def api_lista(estado: str = "", q: str = "", plataforma: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    p = await params(db)
    return [ser(x, p) for x in await _lista(db, u, estado, q, plataforma)]


@router.get("/excepciones/resumen")
async def api_resumen(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    exige(u, "ver_tablero"); p = await params(db)
    xs = [ser(x, p) for x in await _lista(db, u)]
    por = {e: sum(1 for x in xs if x["estado"] == e) for e in C.ESTADOS_EXC}
    esp = [x["dias_espera"] for x in xs if x["estado"] == "RESGUARDADA"]
    return {"por_estado": por, "en_espera": len(esp), "dias_promedio_espera": round(sum(esp) / len(esp), 1) if esp else 0, "avisos": sum(1 for x in xs if x["alerta"] == "aviso"),
            "vencidas": sum(1 for x in xs if x["alerta"] == "vencida"), "piezas_en_espera": sum(x["piezas"] or 0 for x in xs if x["estado"] == "RESGUARDADA")}


@router.get("/excepciones/reutilizables")
async def api_reutilizables(sku: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Partidas resguardadas del mismo SKU, la que mas tiempo lleva en espera primero (RN-11)."""
    p = await params(db); k = C.norm_sku(sku)
    cand = [ser(x, p) for x in (await _lista(db, u, "RESGUARDADA")) if C.norm_sku(x.sku) == k]
    for c in cand: c["fecha_resguardo"] = c["fecha_resguardo"] or ""
    return sorted(cand, key=lambda c: (c["fecha_resguardo"], c["id"]))


@router.get("/excepciones/{id_}")
async def api_detalle(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    x = await _exc(db, id_, u); p = await params(db)
    bs = (await db.execute(select(M.MesaBitacora).where(M.MesaBitacora.folio == x.id).order_by(M.MesaBitacora.fecha, M.MesaBitacora.id))).scalars().all()
    return {**ser(x, p), "historial": [{"fecha": iso(b.fecha), "usuario": b.usuario, "accion": b.accion, "detalle": b.detalle} for b in bs]}


@router.post("/excepciones")
async def api_reportar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """CU-14. Se registra el mismo dia (RN-11); si se reporta tarde, queda marcada como extemporanea."""
    exige(u, "reportar_exc")
    plat, sku, causa = t(body.get("plataforma")), t(body.get("sku")), t(body.get("causa"))
    if not plat: raise HTTPException(422, "Falta la plataforma.")
    if not sku: raise HTTPException(422, "Falta el SKU de la partida.")
    if causa not in C.CAUSAS: raise HTTPException(422, "Elige la causa de la lista.")
    if causa == "otra" and not t(body.get("causa_detalle")): raise HTTPException(422, "Si la causa es 'Otra', explica que paso.")
    try: piezas = float(body.get("piezas") or 1)
    except Exception: raise HTTPException(422, "Las piezas deben ser un numero.")
    if piezas <= 0: raise HTTPException(422, "Las piezas deben ser mayores a cero.")
    pl = await plataformas_de(db, u)
    if pl is not None and plat not in pl: raise HTTPException(403, "No tienes asignada esa plataforma.")
    hoy = C.ahora_mx()
    try: fne = dt.datetime.fromisoformat(t(body.get("fecha_no_envio"))) if t(body.get("fecha_no_envio")) else hoy
    except Exception: raise HTTPException(422, "La fecha de no envio no es valida.")
    if fne.date() > hoy.date(): raise HTTPException(422, "La fecha de no envio no puede ser futura.")
    ids = [i for (i,) in (await db.execute(select(M.MesaExcepcion.id).where(M.MesaExcepcion.id.like("EXC-" + hoy.strftime("%Y%m%d") + "-%")))).all()]
    x = M.MesaExcepcion(id=C.folio_exc(hoy, ids), estado="REPORTADA", fecha_no_envio=fne, fecha_reporte=hoy, reportada_por=u["sub"], plataforma=plat, tanda_folio=t(body.get("tanda_folio")),
                        venta_folio=t(body.get("venta_folio")), sku=sku, descripcion=t(body.get("descripcion"))[:250], piezas=piezas, causa=causa, causa_detalle=t(body.get("causa_detalle")),
                        tiene_factura_raiker=bool(body.get("tiene_factura_raiker")))
    db.add(x)
    await bit(db, u, "EXCEPCION", x.id, "REPORTADA", f"{sku} x{piezas:g} · {plat} · {C.CAUSAS[causa]}" + (" · extemporanea" if fne.date() < hoy.date() else ""))
    await db.commit()
    return ser(x, await params(db))


@router.post("/excepciones/{id_}/resguardar")
async def api_resguardar(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """CU-15: el Encargado Operativo confirma que recibio la pieza; desde aqui corren los dias de espera."""
    exige(u, "resguardar_exc"); x = await _exc(db, id_)
    if x.estado != "REPORTADA": raise HTTPException(409, f"Esta excepcion ya esta en {x.estado}.")
    ub = t(body.get("ubicacion"))
    if not ub: raise HTTPException(422, "Indica la ubicacion donde queda resguardada.")
    conocida = (await db.get(M.InvUbicacion, ub)) is not None
    x.estado = "RESGUARDADA"; x.ubicacion_resguardo = ub[:80]; x.evidencia = t(body.get("evidencia")); x.fecha_resguardo = C.ahora_mx(); x.resguardada_por = u["sub"]
    await bit(db, u, "EXCEPCION", x.id, "RESGUARDADA", f"Ubicacion {ub}" + ("" if conocida else " (no esta en el plano de Inventario)") + (f" · {t(body.get('evidencia'))[:200]}" if t(body.get("evidencia")) else ""))
    await db.commit()
    return {**ser(x, await params(db)), "ubicacion_conocida": conocida}


@router.post("/excepciones/{id_}/reutilizar")
async def api_reutilizar(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """CU-16: se liga a una venta nueva del mismo codigo. FIFO (RN-11): si hay otra del mismo SKU mas antigua, hay que decir por que no se usa esa."""
    exige(u, "decidir_exc"); x = await _exc(db, id_)
    if x.estado != "RESGUARDADA": raise HTTPException(409, "Solo se puede reutilizar una partida resguardada.")
    vn = t(body.get("venta_nueva"))
    if not vn: raise HTTPException(422, "Indica el folio de la venta nueva.")
    k = C.norm_sku(x.sku)
    mas_antiguas = [o for o in (await db.execute(select(M.MesaExcepcion).where(M.MesaExcepcion.estado == "RESGUARDADA", M.MesaExcepcion.id != x.id))).scalars().all()
                    if C.norm_sku(o.sku) == k and o.fecha_resguardo and x.fecha_resguardo and o.fecha_resguardo < x.fecha_resguardo]
    if mas_antiguas and not t(body.get("motivo_fifo")):
        o = sorted(mas_antiguas, key=lambda z: z.fecha_resguardo)[0]
        raise HTTPException(409, f"FIFO: la partida {o.id} del mismo SKU lleva mas tiempo en espera. Usala primero o escribe el motivo para usar esta.")
    x.estado = "REUTILIZADA"; x.venta_nueva = vn; x.fecha_reutiliza = C.ahora_mx()
    await bit(db, u, "EXCEPCION", x.id, "REUTILIZADA", f"Venta nueva {vn}" + (f" · motivo FIFO: {t(body.get('motivo_fifo'))}" if mas_antiguas else "") +
              (" · ya tenia factura Raiker: solo se reenvia" if x.tiene_factura_raiker else ""))
    await db.commit()
    return ser(x, await params(db))


@router.post("/excepciones/{id_}/devolucion")
async def api_devolucion(id_: str, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """CU-17: solicita la devolucion y la nota de credito. Al dia 5 es obligatorio; antes, si se decide."""
    exige(u, "decidir_exc"); x = await _exc(db, id_)
    if x.estado != "RESGUARDADA": raise HTTPException(409, "Solo se puede devolver una partida resguardada.")
    if "tiene_factura_raiker" in body: x.tiene_factura_raiker = bool(body.get("tiene_factura_raiker"))
    x.estado = "DEVOLUCION"; x.fecha_devolucion = C.ahora_mx(); x.solicitada_por = u["sub"]; x.motivo_devolucion = t(body.get("motivo"))
    req = C.notas_requeridas(bool(x.tiene_factura_raiker))
    await bit(db, u, "EXCEPCION", x.id, "DEVOLUCION", f"Nota(s) de credito: {' y '.join(req)} · referencia {x.id}" + (f" · {t(body.get('motivo'))[:200]}" if t(body.get("motivo")) else ""))
    await db.commit()
    return ser(x, await params(db))


@router.get("/excepciones/{id_}/referencia-nc")
async def api_referencia(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    x = await _exc(db, id_, u)
    req = C.notas_requeridas(bool(x.tiene_factura_raiker))
    return {"referencia": x.id, "notas": len(req), "companias": req,
            "texto": f"Pega «{x.id}» en la referencia de {'las dos notas de credito (' + ' y '.join(req) + ')' if len(req) > 1 else 'la nota de credito ECOR'}. La herramienta la detecta sola en Odoo y cierra la excepcion."}


# ───────────────────────── sincronizacion con Odoo (cierre por nota de credito) ─────────────────────────
async def sincronizar_excepciones(db, usuario="sistema", leer=None) -> dict:
    """Busca en Odoo las notas de credito publicadas con el folio de cada excepcion en DEVOLUCION y cierra las que ya estan completas (RN-14).
    leer: funcion que devuelve {folio: [notas]} (para pruebas); por defecto lee de Odoo."""
    p = await params(db)
    abiertas = (await db.execute(select(M.MesaExcepcion).where(M.MesaExcepcion.estado == "DEVOLUCION"))).scalars().all()
    if not abiertas: return {"revisadas": 0, "cerradas": []}
    if leer is None:
        from services import mesa_odoo
        leer = lambda fol: mesa_odoo.notas_credito(fol, p["campo_uuid"])
    notas = await leer([x.id for x in abiertas]); cerradas = []
    for x in abiertas:
        n = notas.get(x.id) or []
        if json.dumps(n, default=str) != (x.nc_encontradas or "[]"):
            x.nc_encontradas = json.dumps(n, default=str)
        if n and C.nc_cubren(n, bool(x.tiene_factura_raiker), p["company_ecor_id"], p["company_raiker_id"]):
            x.estado = "CERRADA"; x.fecha_cierre = C.ahora_mx(); cerradas.append(x.id)
            await bit(db, usuario, "EXCEPCION", x.id, "CERRADA", "Notas de credito en Odoo: " + ", ".join(f"{a['name']} ({a.get('compania') or a.get('company_id')})" for a in n))
    await db.commit()
    return {"revisadas": len(abiertas), "cerradas": cerradas}


@router.post("/sincronizar")
async def api_sincronizar(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    exige(u, "sincronizar")
    try: return await sincronizar_excepciones(db, u["sub"])
    except HTTPException: raise
    except Exception as e: raise HTTPException(502, "No se pudo conectar con Odoo. Intenta de nuevo. (" + str(e)[:120] + ")")


# ───────────────────────── parametros, plataformas por usuario, bitacora, diagnostico ─────────────────────────
@router.get("/parametros")
async def api_parametros(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    exige(u, "ver_bitacora")
    p = await params(db)
    return [{"clave": k, "valor": p[k], "descripcion": C.PARAMETROS[k][1], "defecto": C.PARAMETROS[k][0]} for k in C.PARAMETROS]


@router.put("/parametros")
async def api_guardar_parametros(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Solo el Administrador. Cada cambio queda en la bitacora; las credenciales de Odoo y BASE no se guardan aqui (variables de Railway)."""
    if u["rol"] != "admin": raise HTTPException(403, "Solo el Administrador cambia los parametros.")
    p = await params(db); n = 0
    for k, v in (body or {}).items():
        if k not in C.PARAMETROS: raise HTTPException(422, f"Parametro desconocido: {k}")
        v = t(v)
        if k in ("mapa_almacenes", "almacen_virtual") and C.parse_json(v, None) is None: raise HTTPException(422, "El mapa debe ser un JSON valido.")
        if k in ("max_tandas_abiertas", "dias_aviso_exc", "dias_vencida_exc") or k.startswith("min_"):
            if not v.isdigit(): raise HTTPException(422, f"«{k}» debe ser un numero entero.")
        if k == "tolerancia_importe":
            try: float(v)
            except Exception: raise HTTPException(422, "La tolerancia debe ser un numero.")
        if v == p[k]: continue
        fila = await db.get(M.MesaParametro, k)
        if not fila: fila = M.MesaParametro(clave=k); db.add(fila)
        fila.valor = v; fila.actualizado_por = u["sub"]; fila.actualizado_en = C.ahora_mx()
        await bit(db, u, "PARAMETRO", k, "CAMBIO", f"{p[k]!r} -> {v!r}"); n += 1
    nuevo = await params(db) if n == 0 else {**p, **{k: t(v) for k, v in body.items()}}
    if int(nuevo["dias_aviso_exc"] or 0) > int(nuevo["dias_vencida_exc"] or 0): raise HTTPException(422, "El dia de aviso no puede ser mayor al dia en que vence.")
    await db.commit()
    return {"cambiados": n}


@router.get("/usuarios-plataformas")
async def api_usuarios_plat(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    if u["rol"] != "admin": raise HTTPException(403, "Solo el Administrador.")
    us = (await db.execute(select(M.UsuarioModulo).where(M.UsuarioModulo.modulo == "mesa_ecom", M.UsuarioModulo.rol == "coord_plataforma"))).scalars().all()
    pl = (await db.execute(select(M.MesaUsuarioPlat))).scalars().all()
    return [{"usuario": x.usuario, "plataformas": sorted(q.plataforma for q in pl if q.usuario == x.usuario)} for x in us]


@router.put("/usuarios-plataformas")
async def api_set_usuario_plat(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    if u["rol"] != "admin": raise HTTPException(403, "Solo el Administrador.")
    us = t(body.get("usuario")); nuevas = sorted({t(x) for x in (body.get("plataformas") or []) if t(x)})
    if not us: raise HTTPException(422, "Falta el usuario.")
    await db.execute(delete(M.MesaUsuarioPlat).where(M.MesaUsuarioPlat.usuario == us))
    for x in nuevas: db.add(M.MesaUsuarioPlat(usuario=us, plataforma=x))
    await bit(db, u, "USUARIO", us, "PLATAFORMAS", ", ".join(nuevas) or "ninguna")
    await db.commit()
    return {"usuario": us, "plataformas": nuevas}


@router.get("/bitacora")
async def api_bitacora(folio: str = "", usuario: str = "", entidad: str = "", desde: str = "", hasta: str = "", q: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    exige(u, "ver_bitacora")
    g = select(M.MesaBitacora)
    if folio: g = g.where(M.MesaBitacora.folio.ilike(f"%{folio}%"))
    if usuario: g = g.where(M.MesaBitacora.usuario.ilike(f"%{usuario}%"))
    if entidad: g = g.where(M.MesaBitacora.entidad == entidad)
    if q: g = g.where(M.MesaBitacora.detalle.ilike(f"%{q}%"))
    try:
        if desde: g = g.where(M.MesaBitacora.fecha >= dt.datetime.fromisoformat(desde))
        if hasta: g = g.where(M.MesaBitacora.fecha < dt.datetime.fromisoformat(hasta) + dt.timedelta(days=1))
    except Exception: raise HTTPException(422, "Las fechas no son validas (aaaa-mm-dd).")
    rs = (await db.execute(g.order_by(M.MesaBitacora.fecha.desc(), M.MesaBitacora.id.desc()).limit(1000))).scalars().all()
    return [{"fecha": iso(b.fecha), "usuario": b.usuario, "entidad": b.entidad, "folio": b.folio, "accion": b.accion, "detalle": b.detalle} for b in rs]


@router.get("/odoo/diagnostico")
async def api_diag(db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    if u["rol"] != "admin": raise HTTPException(403, "Solo el Administrador.")
    from services import mesa_odoo
    p = await params(db)
    try: r = await mesa_odoo.diagnostico(p["campo_uuid"])
    except Exception as e: raise HTTPException(502, "No se pudo conectar con Odoo. Intenta de nuevo. (" + str(e)[:120] + ")")
    await bit(db, u, "SISTEMA", "ODOO", "DIAGNOSTICO", "ok" if r.get("ok") else "con observaciones"); await db.commit()
    return r


# ───────────────────────── lo que se reutiliza de otros modulos ─────────────────────────
# Catalogo de Pesos y Medidas: SKU y descripcion al reportar. Plano de Inventario: ubicacion de resguardo. Fotos: mismo proceso que Rehabilitados y OV.
# Guias de paqueteria: las que ya manda la hoja de Embarques. Existencias: las que Inventario sincroniza de Odoo.
@router.get("/catalogo")
async def api_catalogo(q: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    q = t(q)
    if len(q) < 2: return []
    like = f"%{q}%"
    rs = (await db.execute(select(M.CatalogoItem.sku, M.CatalogoItem.descripcion).where(M.CatalogoItem.sku.ilike(like) | M.CatalogoItem.descripcion.ilike(like)).order_by(M.CatalogoItem.sku).limit(15))).all()
    return [{"sku": a, "descripcion": b or ""} for a, b in rs]


@router.get("/ubicaciones")
async def api_ubicaciones(q: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    g = select(M.InvUbicacion.codigo, M.InvUbicacion.bodega, M.InvUbicacion.zona)
    if t(q): g = g.where(M.InvUbicacion.codigo.ilike(f"%{t(q)}%"))
    return [{"codigo": a, "bodega": b or "", "zona": c or ""} for a, b, c in (await db.execute(g.order_by(M.InvUbicacion.codigo).limit(15))).all()]


@router.post("/excepciones/{id_}/fotos")
async def api_foto_subir(id_: str, archivo: UploadFile = File(...), nota: str = Form(""), db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    if not (C.puede(u["rol"], "resguardar_exc") or C.puede(u["rol"], "reportar_exc")): raise HTTPException(403, "Tu puesto no puede subir evidencia.")
    x = await _exc(db, id_, u)
    n = (await db.execute(select(func.count()).select_from(M.MesaFoto).where(M.MesaFoto.excepcion == x.id))).scalar() or 0
    if n >= 12: raise HTTPException(400, "Maximo 12 fotos por excepcion.")
    datos = await archivo.read()
    if len(datos) > 15 * 1024 * 1024: raise HTTPException(400, "La foto pesa demasiado (maximo 15 MB).")
    from routers.ov import _procesar_foto
    grande, mini = _procesar_foto(datos)
    f = M.MesaFoto(excepcion=x.id, nota=t(nota)[:120], nombre=t(archivo.filename or "foto.jpg")[:150], tam=len(grande), subido_por=u["sub"], contenido=grande, miniatura=mini)
    db.add(f); await bit(db, u, "EXCEPCION", x.id, "FOTO", t(nota)[:120] or f.nombre); await db.commit()
    return {"ok": True, "id": f.id}


@router.get("/excepciones/{id_}/fotos")
async def api_fotos(id_: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    x = await _exc(db, id_, u)
    rs = (await db.execute(select(M.MesaFoto.id, M.MesaFoto.nota, M.MesaFoto.subido_por, M.MesaFoto.subido_en).where(M.MesaFoto.excepcion == x.id).order_by(M.MesaFoto.subido_en))).all()
    return [{"id": i, "nota": n or "", "por": p or "", "en": iso(e)} for i, n, p, e in rs]


@router.get("/fotos/{fid}")
async def api_foto_ver(fid: str, mini: bool = False, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    f = await db.get(M.MesaFoto, fid)
    if not f: raise HTTPException(404, "Foto no encontrada.")
    await _exc(db, f.excepcion, u)
    return Response(content=(f.miniatura if mini and f.miniatura else f.contenido), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@router.delete("/fotos/{fid}")
async def api_foto_borrar(fid: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    exige(u, "resguardar_exc")
    f = await db.get(M.MesaFoto, fid)
    if not f: raise HTTPException(404, "Foto no encontrada.")
    await bit(db, u, "EXCEPCION", f.excepcion, "FOTO_BORRADA", f.nota or f.nombre); await db.delete(f); await db.commit()
    return {"ok": True}


@router.get("/guias")
async def api_guias(venta: str, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """Guias de paqueteria que Embarques ya captura (hoja de Google), buscadas por el folio de la venta como orden, factura o entrega."""
    from routers.guias import norm
    k = norm(venta)
    if not k: return []
    G = M.GuiaEnvio
    rs = (await db.execute(select(G).where((G.orden_n == k) | (G.factura_n == k) | (G.entrega_n == k)).order_by(G.id).limit(20))).scalars().all()
    return [{"guia": g.guia, "paqueteria": g.paqueteria, "bultos": g.bultos, "estado": g.estado, "fecha_envio": g.fecha_envio, "cliente": g.cliente} for g in rs]


@router.post("/almacenes/sugerir")
async def api_sugerir_almacen(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(get_user)):
    """CU-05: primer almacen de la lista de prioridad que cubre toda la tanda, con las existencias que Inventario ya sincroniza de Odoo
    (disponible = cantidad - reservado). Si ninguno cubre, lista los SKU que faltan en cada uno."""
    p = await params(db)
    items = {}
    for i in body.get("items") or []:
        k = C.norm_sku(i.get("sku"))
        try: n = float(i.get("piezas") or 0)
        except Exception: raise HTTPException(422, "Las piezas deben ser numeros.")
        if k and n > 0: items[k] = items.get(k, 0) + n
    if not items: raise HTTPException(422, "Indica al menos un SKU con piezas.")
    prio = [x.strip() for x in p["prioridad_almacenes"].split(",") if x.strip()]
    mapa = C.parse_json(p["mapa_almacenes"], {}) or {}
    alm = {c: (i, n or "") for c, i, n in (await db.execute(select(M.InvUbicacion.codigo, M.InvUbicacion.almacen_id, M.InvUbicacion.almacen))).all()}
    disp = {}      # (almacen, sku) -> disponible
    for cod, prod, cant, res in (await db.execute(select(M.InvExistencia.codigo, M.InvExistencia.producto, M.InvExistencia.cantidad, M.InvExistencia.reservado))).all():
        k = C.norm_sku(prod)
        if k in items and cod in alm:
            disp[(alm[cod], k)] = disp.get((alm[cod], k), 0) + (cant or 0) - (res or 0)
    def coincide(nombre, a):
        v = mapa.get(nombre)
        if isinstance(v, int) or (isinstance(v, str) and v.isdigit()): return a[0] == int(v)
        return nombre.lower() in (a[1] or "").lower()
    out, sugerido = [], None
    for nombre in prio:
        claves = {a for a in set(alm.values()) if coincide(nombre, a)}
        faltan = []
        for k, n in items.items():
            tiene = sum(v for (a, kk), v in disp.items() if kk == k and a in claves)
            if tiene < n: faltan.append({"sku": k, "piden": n, "disponible": max(0, tiene)})
        reg = {"almacen": nombre, "encontrado": bool(claves), "cubre": bool(claves) and not faltan, "faltan": faltan}
        out.append(reg)
        if reg["cubre"] and sugerido is None: sugerido = nombre
    sync = (await db.execute(select(M.InvSync).order_by(M.InvSync.id.desc()).limit(1))).scalar_one_or_none()
    return {"sugerido": sugerido, "almacenes": out, "existencias_al": iso(getattr(sync, "fecha", None)) if sync else None,
            "nota": "Las existencias son las de la ultima sincronizacion de Inventario con Odoo. Solo cuentan las ubicaciones del plano de Inventario con su almacen asignado." +
                    ("" if sugerido else " Ningun almacen cubre toda la tanda.")}


async def bucle_sync():
    """Sincroniza con Odoo las excepciones en DEVOLUCION cada MESA_SYNC_MIN minutos (lo arranca main.lifespan). Mismo patron que el corte de Inventario."""
    import asyncio, os
    from database import AsyncSessionLocal
    await asyncio.sleep(40)
    while True:
        try:
            async with AsyncSessionLocal() as db: await sincronizar_excepciones(db, "sistema")
        except Exception as e:
            print(f"[mesa] sincronizacion omitida: {type(e).__name__}: {str(e)[:120]}")
        await asyncio.sleep(max(1, int(os.getenv("MESA_SYNC_MIN", "5"))) * 60)
