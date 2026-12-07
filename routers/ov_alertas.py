"""Alertas de Refacciones: se calculan al momento a partir del estado de las OV (nada que guardar ni que se quede viejo).
Cada quien recibe lo que le toca: operadores, lo de su cuadrilla y sus asignaciones; jefes, lo de sus cuadrillas (o todo si no tienen);
administradores, todo."""
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import OrdenVenta, OVCuadrilla, OVCuadrillaMiembro, OVCorreccion, OVAdjunto, OVConfig, OVIncidencia
from services.permisos import acceso_modulo
from services import cuadrillas as cq

get_current_user = acceso_modulo("refacciones")
router = APIRouter()

FINALES = ("entregada_sap", "facturada", "cancelada")
UMBRAL_H = {"recibida": 8, "en_surtido": 4, "surtida": 8, "en_preparacion": 4, "preparada": 8, "entregada_sap": 8}
TXT = {"recibida": "recibida", "en_surtido": "en surtido", "surtida": "surtida", "en_preparacion": "en preparación", "preparada": "preparada", "entregada_sap": "con entrega en SAP"}
NIVEL_ORD = {"urgente": 0, "atencion": 1, "aviso": 2}


def _a(tipo, nivel, ov, titulo, detalle, desde=None):
    return {"id": f"{tipo}:{ov}:{titulo[:40]}", "tipo": tipo, "nivel": nivel, "ov": ov, "titulo": titulo, "detalle": detalle,
            "ruta": f"/ov/{ov}", "desde": desde.isoformat() if desde else None}


@router.get("")
async def alertas(db: AsyncSession = Depends(get_db), user: dict = Depends(get_current_user)):
    rol, yo = user.get("rol"), (user.get("sub") or "").lower()
    jefe = rol in ("admin", "gerente")
    if rol not in ("admin", "gerente", "operador"):
        return {"alertas": [], "resumen": {"urgente": 0, "atencion": 0, "aviso": 0}}
    ahora = datetime.utcnow()
    cn = {c.id: c.nombre for c in (await db.execute(select(OVCuadrilla))).scalars()}
    mias = {cid for (cid,) in (await db.execute(select(OVCuadrillaMiembro.cuadrilla_id).where(OVCuadrillaMiembro.usuario == yo))).all() if cid in cn}
    restr = await cq.restriccion(db, user)
    exigir = bool((c := await db.get(OVConfig, "exigir_asignacion")) and c.valor == "1")
    ovs = list((await db.execute(select(OrdenVenta).where(OrdenVenta.estatus.notin_(FINALES)))).scalars())

    def en_alcance(o):
        if rol == "operador":
            return cq.visible(o, restr)
        if rol == "admin" or not mias:
            return True
        return (o.cuadrilla_id is None and o.prep_cuadrilla_id is None) or o.cuadrilla_id in mias or o.prep_cuadrilla_id in mias

    def toca_prep(o):      # la preparacion es de mi equipo (o soy jefe sin equipo / admin)
        return (rol == "admin" or not mias and jefe) or cq.prep_de(o) in mias or cq.prep_de(o) is None

    def toca_surtido(o):
        return (rol == "admin" or not mias and jefe) or o.cuadrilla_id in mias or o.cuadrilla_id is None

    out = []
    grupos = {}
    for o in ovs:
        grupos.setdefault(o.complemento_de or o.id, []).append(o)
    for o in ovs:
        if not en_alcance(o):
            continue
        n = o.num_ov
        seg = (ahora - o.estatus_desde).total_seconds() if o.estatus_desde else 0
        um = UMBRAL_H.get(o.estatus)
        resp = (o.asig_surtido if o.estatus in ("recibida", "en_surtido") else o.asig_prep if o.estatus in ("surtida", "en_preparacion") else "") or ""
        # 1. atrasada: la ve el responsable, y los jefes
        if um and seg > um * 3600 and (jefe or resp.lower() == yo):
            h = int(seg // 3600)
            out.append(_a("atrasada", "urgente", n, f"OV {n} atrasada", f"Lleva {h} h {TXT[o.estatus]} (límite {um} h)." + (f" Responsable: {resp}." if resp else " Sin responsable."), o.estatus_desde))
        # 2. sin responsable de surtido (solo jefes)
        if jefe and o.estatus in ("recibida", "en_surtido") and not o.asig_surtido and toca_surtido(o):
            out.append(_a("sin_surtidor", "atencion" if exigir else "aviso", n, f"OV {n} sin responsable de surtido",
                          f"Surte {cn.get(o.cuadrilla_id, 'sin cuadrilla')}. " + ("Nadie puede surtirla hasta que se asigne." if exigir else "Cualquiera del equipo puede tomarla."), o.estatus_desde))
        # 3. lista para preparar y sin responsable
        if o.estatus == "surtida" and not o.asig_prep and toca_prep(o):
            donde = cn.get(cq.prep_de(o), "sin cuadrilla")
            viene = f" Viene surtida de {cn.get(o.cuadrilla_id, '')}." if o.prep_cuadrilla_id and o.prep_cuadrilla_id != o.cuadrilla_id else ""
            out.append(_a("lista_preparar", "atencion", n, f"OV {n} lista para preparar", f"Se prepara en {donde}.{viene} Falta asignar quién la embala.", o.estatus_desde))
        # 4. nueva asignacion para mi
        for et, campo, quien_est in (("surtido", "asig_surtido", ("recibida", "en_surtido")), ("preparación", "asig_prep", ("surtida", "en_preparacion"))):
            a = (getattr(o, campo) or "").lower()
            en = getattr(o, campo + "_en")
            if a == yo and o.estatus in quien_est and en and ahora - en < timedelta(hours=12):
                out.append(_a("asignada", "aviso", n, f"Te asignaron la OV {n}", f"Te toca el {et}.", en))
    # 5. OV ligadas: una lista y la otra rezagada; o ambas listas pero se preparan en equipos distintos
    for raiz, g in grupos.items():
        if len(g) < 2 or not any(en_alcance(o) for o in g):
            continue
        listas = [o for o in g if o.estatus in ("surtida", "en_preparacion", "preparada")]
        faltan = [o for o in g if o.estatus in ("recibida", "en_surtido")]
        if jefe and listas and faltan:
            for o in faltan:
                lst = ", ".join(f"{x.num_ov} ({cn.get(x.cuadrilla_id, 'sin cuadrilla')})" for x in listas)
                out.append(_a("complemento_espera", "atencion", o.num_ov, f"OV {o.num_ov} retrasa a su OV ligada",
                              f"Ya está surtida: {lst}. Falta surtir {o.num_ov} ({cn.get(o.cuadrilla_id, 'sin cuadrilla')}); su estatus es «{TXT[o.estatus]}».", o.estatus_desde))
        elif jefe and not faltan and len({cq.prep_de(o) for o in g if o.estatus == "surtida"}) > 1:
            lug = ", ".join(f"{o.num_ov}: {cn.get(cq.prep_de(o), 'sin cuadrilla')}" for o in g if o.estatus == "surtida")
            out.append(_a("complemento_prep", "aviso", raiz, f"OV ligadas listas, se preparan en equipos distintos", f"{lug}. Define si se preparan juntas en un solo lugar.", None))
    # 6. cosas que solo resuelve un jefe
    if jefe:
        vis = {o.id: o for o in ovs if en_alcance(o)}
        for cr in (await db.execute(select(OVCorreccion).where(OVCorreccion.estatus == "pendiente"))).scalars():
            if cr.ov_id in vis:
                out.append(_a("correccion", "atencion", vis[cr.ov_id].num_ov, f"Corrección pendiente en OV {vis[cr.ov_id].num_ov}", f"Solicitó {cr.solicitado_por}: {(cr.motivo or '')[:80]}", cr.solicitado_en))
        for ov_id in (await db.execute(select(OVAdjunto.ov_id).where(OVAdjunto.tipo == "entrega_revision"))).scalars():
            if ov_id in vis:
                out.append(_a("entrega_revision", "atencion", vis[ov_id].num_ov, f"Entrega en revisión: OV {vis[ov_id].num_ov}", "Un gerente debe revisar la entrega solicitada.", None))
        # incidencias de recepcion (la sucursal reporto diferencias) que nadie ha cerrado
        for i in (await db.execute(select(OVIncidencia).where(OVIncidencia.estado != "resuelta"))).scalars():
            a = _a("incidencia", "urgente" if i.estado == "abierta" else "atencion", i.ov_id, f"Incidencia {i.folio}: OV {i.ov_id}",
                   f"Sucursal reporta {i.faltan_piezas or 0} pza faltante(s) y {i.sobran_piezas or 0} sobrante(s). Estado: {i.estado.replace('_', ' ')}.", i.creada_en)
            a["ruta"] = f"/ov/incidencias/{i.id}"
            out.append(a)
    out.sort(key=lambda a: (NIVEL_ORD[a["nivel"]], a["desde"] or "9"))
    return {"alertas": out, "resumen": {k: sum(1 for a in out if a["nivel"] == k) for k in NIVEL_ORD}}
