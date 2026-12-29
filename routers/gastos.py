"""Plataforma de gastos (/api/gastos): consulta de la contabilidad analitica de Odoo. Odoo es solo lectura; aqui no se captura ni se reclasifica."""
import json
from collections import defaultdict
from datetime import date, datetime
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
import models.gastos as G
from services.permisos import acceso_modulo
from services import gastos_core as C
from services import inv_odoo

router = APIRouter()
acceso = acceso_modulo("gastos")


def rol_de(u: dict) -> str:
    return "lector" if "gastos" in (u.get("solo_lectura") or []) else u["rol"]     # admin | editor | lector


async def _admin(u: dict = Depends(acceso)):
    if rol_de(u) != "admin":
        raise HTTPException(403, "Solo el administrador puede hacer esto.")
    return u


async def _editor(u: dict = Depends(acceso)):
    if rol_de(u) not in ("admin", "editor"):
        raise HTTPException(403, "Tu rol es de consulta: no puede sincronizar.")
    return u


async def config(db: AsyncSession) -> dict:
    cfg = dict(C.CONFIG_BASE)
    for f in (await db.execute(select(G.GxConfig))).scalars():
        try:
            cfg[f.clave] = json.loads(f.valor)
        except Exception:
            pass
    return cfg


async def alcance_de(db: AsyncSession, u: dict) -> dict:
    if rol_de(u) == "admin":
        return {"lugares": [], "departamentos": []}
    a = await db.get(G.GxAlcance, u.get("sub"))
    return {"lugares": json.loads(a.lugares or "[]") if a else [], "departamentos": json.loads(a.departamentos or "[]") if a else []}


def filtros(q, alc, desde=None, hasta=None, sociedad="", lugar="", depto="", proveedor="", bloque="", cuenta="", enfoque="flujo"):
    if desde:
        q = q.where(G.GxMov.fecha >= desde)
    if hasta:
        q = q.where(G.GxMov.fecha <= hasta)
    if sociedad:
        q = q.where(G.GxMov.sociedad == sociedad)
    if lugar:
        q = q.where(G.GxMov.lugar == lugar)
    if depto:
        q = q.where(G.GxMov.departamento == depto)
    if proveedor:
        q = q.where(G.GxMov.proveedor == proveedor)
    if cuenta:
        q = q.where(G.GxMov.cuenta_codigo == cuenta)
    bl = C.ENFOQUES.get(enfoque, C.ENFOQUES["flujo"])
    q = q.where(G.GxMov.bloque.in_([bloque] if bloque and bloque in bl else bl))
    if alc["lugares"]:
        q = q.where(G.GxMov.lugar.in_(alc["lugares"]))
    if alc["departamentos"]:
        q = q.where(G.GxMov.departamento.in_(alc["departamentos"]))
    return q


def _f(s):
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        raise HTTPException(400, "Fecha inválida (usa AAAA-MM-DD).")


@router.get("/yo")
async def yo(u: dict = Depends(acceso), db: AsyncSession = Depends(get_db)):
    return {"usuario": u.get("sub"), "rol": rol_de(u), "alcance": await alcance_de(db, u), "restringido": any((await alcance_de(db, u)).values())}


@router.get("/filtros")
async def valores_filtro(u: dict = Depends(acceso), db: AsyncSession = Depends(get_db)):
    alc = await alcance_de(db, u)
    base = filtros(select(G.GxMov), alc, enfoque="todo").subquery()
    async def distintos(col):
        return sorted(x for x in (await db.execute(select(col).where(col.is_not(None), col != "").distinct())).scalars())
    q = lambda c: select(c).select_from(base).where(c.is_not(None), c != "").distinct()
    sociedades = sorted((await db.execute(q(base.c.sociedad))).scalars())
    lugares = sorted((await db.execute(q(base.c.lugar))).scalars())
    deptos = sorted((await db.execute(q(base.c.departamento))).scalars())
    rango = (await db.execute(select(func.min(base.c.fecha), func.max(base.c.fecha)))).one()
    ult = (await db.execute(select(G.GxSync).order_by(G.GxSync.id.desc()).limit(1))).scalar_one_or_none()
    return {"sociedades": sociedades, "lugares": lugares, "departamentos": deptos,
            "desde": rango[0].isoformat() if rango[0] else None, "hasta": rango[1].isoformat() if rango[1] else None,
            "bloques": [{"id": b, "nombre": C.NOMBRE_BLOQUE[b]} for b in C.BLOQUES],
            "ultima_sincronizacion": {"fecha": ult.inicio.isoformat(), "estado": ult.estado, "lineas": ult.lineas} if ult else None}


async def _filas(db, u, p):
    alc = await alcance_de(db, u)
    q = filtros(select(G.GxMov), alc, _f(p.get("desde")), _f(p.get("hasta")), p.get("sociedad", ""), p.get("lugar", ""), p.get("departamento", ""),
                p.get("proveedor", ""), p.get("bloque", ""), p.get("cuenta", ""), p.get("enfoque", "flujo"))
    return (await db.execute(q)).scalars().all()


def _parametros(desde="", hasta="", sociedad="", lugar="", departamento="", proveedor="", bloque="", cuenta="", enfoque="flujo", montos="sin_iva"):
    if enfoque not in C.ENFOQUES or montos not in C.MONTOS:
        raise HTTPException(400, "Enfoque o tipo de monto inválido.")
    return dict(desde=desde, hasta=hasta, sociedad=sociedad, lugar=lugar, departamento=departamento, proveedor=proveedor,
                bloque=bloque, cuenta=cuenta, enfoque=enfoque, montos=montos)


@router.get("/resumen")
async def resumen(p: dict = Depends(_parametros), u: dict = Depends(acceso), db: AsyncSession = Depends(get_db)):
    filas = await _filas(db, u, p)
    mo = p["montos"]
    por_bloque, mensual, prov = defaultdict(float), defaultdict(lambda: defaultdict(float)), defaultdict(float)
    imp = defaultdict(float)
    for m in filas:
        v = C.valor(m, mo)
        por_bloque[m.bloque] += v
        mensual[m.fecha.strftime("%Y-%m")][m.bloque] += v
        if m.proveedor:
            prov[m.proveedor] += v
        for k in ("iva", "iva_retenido", "isr_retenido", "ieps", "otros_imp", "iva_no_acreditable"):
            imp[k] += getattr(m, k) or 0
    total = sum(por_bloque.values())
    meses = sorted(mensual)
    acum, run = [], 0.0
    for mes in meses:
        run += sum(mensual[mes].values())
        acum.append(round(run, 2))
    top = sorted(prov.items(), key=lambda x: -x[1])[:10]
    cum = 0.0
    topv = []
    for n, v in top:
        cum += v
        topv.append({"proveedor": n, "monto": round(v, 2), "pct": round(v / total * 100, 1) if total else 0, "acumulado": round(cum / total * 100, 1) if total else 0})
    return {"total": round(total, 2), "movimientos": len(filas),
            "por_bloque": [{"id": b, "nombre": C.NOMBRE_BLOQUE[b], "monto": round(por_bloque.get(b, 0), 2)} for b in C.ENFOQUES[p["enfoque"]]],
            "mensual": [{"mes": m, **{b: round(mensual[m].get(b, 0), 2) for b in C.BLOQUES}} for m in meses], "acumulado": acum,
            "proveedores": topv, "impuestos": {k: round(v, 2) for k, v in imp.items()} if mo == "desglosar" or mo == "fiscal" else None,
            "montos": mo, "enfoque": p["enfoque"]}


DIMS = {"lugar": "lugar", "departamento": "departamento", "sociedad": "sociedad", "cuenta": "cuenta_nombre", "grupo": "grupo_cuenta",
        "proveedor": "proveedor", "bloque": "bloque"}


@router.get("/distribucion")
async def distribucion(dim: str = "lugar", p: dict = Depends(_parametros), u: dict = Depends(acceso), db: AsyncSession = Depends(get_db)):
    if dim not in DIMS:
        raise HTTPException(400, "Dimensión inválida.")
    filas = await _filas(db, u, p)
    tot, bl, cal = defaultdict(float), defaultdict(lambda: defaultdict(float)), defaultdict(lambda: defaultdict(float))
    for m in filas:
        k = getattr(m, DIMS[dim]) or "(sin dato)"
        if dim == "bloque":
            k = C.NOMBRE_BLOQUE.get(k, k)
        v = C.valor(m, p["montos"])
        tot[k] += v
        bl[k][m.bloque] += v
        cal[k][m.fecha.strftime("%Y-%m")] += v
    total = sum(tot.values())
    orden = sorted(tot, key=lambda k: -tot[k])
    meses = sorted({mm for k in cal for mm in cal[k]})
    return {"dimension": dim, "total": round(total, 2), "meses": meses,
            "filas": [{"valor": k, "monto": round(tot[k], 2), "pct": round(tot[k] / total * 100, 1) if total else 0,
                       "bloques": {b: round(bl[k].get(b, 0), 2) for b in C.BLOQUES}} for k in orden],
            "calor": [{"valor": k, "meses": [round(cal[k].get(mm, 0), 2) for mm in meses]} for k in orden[:15]]}


@router.get("/movimientos")
async def movimientos(p: dict = Depends(_parametros), pagina: int = 1, texto: str = "", u: dict = Depends(acceso), db: AsyncSession = Depends(get_db)):
    filas = await _filas(db, u, p)
    t = texto.strip().lower()
    if t:
        filas = [m for m in filas if t in " ".join(str(x or "") for x in (m.proveedor, m.cuenta_nombre, m.cuenta_codigo, m.descripcion, m.ref, m.poliza)).lower()]
    filas.sort(key=lambda m: (m.fecha, m.id), reverse=True)
    n, tam = len(filas), 100
    return {"total": n, "pagina": pagina, "paginas": max(1, -(-n // tam)),
            "filas": [{"id": m.id, "fecha": m.fecha.isoformat(), "sociedad": m.sociedad, "cuenta": f"{m.cuenta_codigo} {m.cuenta_nombre}".strip(),
                       "grupo": m.grupo_cuenta, "proveedor": m.proveedor, "descripcion": m.descripcion, "poliza": m.poliza, "lugar": m.lugar,
                       "departamento": m.departamento, "monto": round(m.monto or 0, 2), "iva": round(m.iva or 0, 2),
                       "valor": round(C.valor(m, p["montos"]), 2), "bloque": m.bloque, "motivo": m.motivo, "deducible": bool(m.deducible)}
                      for m in filas[(pagina - 1) * tam: pagina * tam]]}


# ---------------- sincronizacion (solo lectura en Odoo) ----------------
async def recalcular_bloques(db: AsyncSession):
    cfg = await config(db)
    todos = (await db.execute(select(G.GxMov))).scalars().all()
    res = C.clasificar([{"id": m.id, "fecha": m.fecha, "tipo_cuenta": m.tipo_cuenta, "cuenta_codigo": m.cuenta_codigo, "proveedor": m.proveedor} for m in todos], cfg)
    for m in todos:
        m.bloque, m.motivo = res[m.id]
    await db.commit()


async def sincronizar_rango(db: AsyncSession, usuario: str, desde: date, hasta: date, rpc=None) -> dict:
    rpc = rpc or inv_odoo.rpc
    cfg = await config(db)
    log = G.GxSync(usuario=usuario, desde=desde, hasta=hasta, estado="error")
    db.add(log)
    await db.commit()
    try:
        movs = await C.leer_odoo(rpc, desde, hasta, cfg)
        await db.execute(delete(G.GxMov).where(G.GxMov.fecha >= desde, G.GxMov.fecha <= hasta))
        for m in movs:
            db.add(G.GxMov(**m))
        await db.commit()
        await recalcular_bloques(db)
        log.estado, log.lineas = "ok", len(movs)
    except Exception as e:
        await db.rollback()
        log = await db.get(G.GxSync, log.id)
        log.detalle = f"{type(e).__name__}: {e}"[:1500]
        await db.commit()
        raise HTTPException(502, f"No se pudo leer Odoo: {e}")
    await db.commit()
    return {"lineas": len(movs), "desde": desde.isoformat(), "hasta": hasta.isoformat()}


@router.post("/sincronizar")
async def sincronizar(body: dict, u: dict = Depends(_editor), db: AsyncSession = Depends(get_db)):
    """body: {anio} o {anio, mes}. Solo lee de Odoo; reemplaza lo guardado en ese periodo."""
    try:
        anio = int(body.get("anio") or date.today().year)
        mes = int(body["mes"]) if body.get("mes") else None
    except (TypeError, ValueError):
        raise HTTPException(400, "Año o mes inválido.")
    if not 2015 <= anio <= 2100 or (mes and not 1 <= mes <= 12):
        raise HTTPException(400, "Año o mes fuera de rango.")
    if mes:
        d1 = date(anio, mes, 1)
        d2 = date(anio + (mes == 12), (mes % 12) + 1, 1)
        d2 = date.fromordinal(d2.toordinal() - 1)
    else:
        d1, d2 = date(anio, 1, 1), date(anio, 12, 31)
    return await sincronizar_rango(db, u.get("sub"), d1, d2)


@router.get("/sincronizaciones")
async def sincronizaciones(u: dict = Depends(acceso), db: AsyncSession = Depends(get_db)):
    r = (await db.execute(select(G.GxSync).order_by(G.GxSync.id.desc()).limit(30))).scalars().all()
    return [{"id": s.id, "inicio": s.inicio.isoformat() if s.inicio else None, "usuario": s.usuario, "desde": s.desde.isoformat() if s.desde else None,
             "hasta": s.hasta.isoformat() if s.hasta else None, "lineas": s.lineas, "estado": s.estado, "detalle": s.detalle} for s in r]


@router.get("/config")
async def ver_config(u: dict = Depends(_admin), db: AsyncSession = Depends(get_db)):
    return await config(db)


@router.put("/config")
async def guardar_config(body: dict, u: dict = Depends(_admin), db: AsyncSession = Depends(get_db)):
    for k, v in body.items():
        if k not in C.CONFIG_BASE:
            raise HTTPException(400, f"Parámetro desconocido: {k}")
        if isinstance(C.CONFIG_BASE[k], list) and not isinstance(v, list):
            raise HTTPException(400, f"{k} debe ser una lista.")
        if isinstance(C.CONFIG_BASE[k], int) and (not isinstance(v, int) or v < 1):
            raise HTTPException(400, f"{k} debe ser un entero mayor a cero.")
        f = await db.get(G.GxConfig, k)
        if f:
            f.valor = json.dumps(v, ensure_ascii=False)
        else:
            db.add(G.GxConfig(clave=k, valor=json.dumps(v, ensure_ascii=False)))
    await db.commit()
    await recalcular_bloques(db)
    return await config(db)


@router.get("/alcance")
async def ver_alcance(u: dict = Depends(_admin), db: AsyncSession = Depends(get_db)):
    from models.models import Usuario, UsuarioModulo
    filas = (await db.execute(select(Usuario, UsuarioModulo.rol).join(UsuarioModulo, (UsuarioModulo.usuario == Usuario.usuario) & (UsuarioModulo.modulo == "gastos"))
                              .order_by(Usuario.usuario))).all()
    al = {a.usuario: a for a in (await db.execute(select(G.GxAlcance))).scalars()}
    return [{"usuario": t.usuario, "nombre": t.nombre_display or t.usuario, "rol": rol, "activo": bool(t.activo),
             "lugares": json.loads(al[t.usuario].lugares) if t.usuario in al else [],
             "departamentos": json.loads(al[t.usuario].departamentos) if t.usuario in al else []} for t, rol in filas]


@router.put("/alcance/{usuario}")
async def guardar_alcance(usuario: str, body: dict, u: dict = Depends(_admin), db: AsyncSession = Depends(get_db)):
    lug, dep = body.get("lugares") or [], body.get("departamentos") or []
    if not all(isinstance(x, str) for x in lug + dep):
        raise HTTPException(400, "Listas de nombres inválidas.")
    a = await db.get(G.GxAlcance, usuario)
    if not a:
        a = G.GxAlcance(usuario=usuario)
        db.add(a)
    a.lugares, a.departamentos = json.dumps(lug, ensure_ascii=False), json.dumps(dep, ensure_ascii=False)
    await db.commit()
    return {"usuario": usuario, "lugares": lug, "departamentos": dep}
