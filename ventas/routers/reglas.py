from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from ventas.db import get_db
from ventas.models import ReglaExclusion, Usuario
from ventas.auth import jefe_o_admin, usuario_actual, bitacora
from ventas.services.contexto import invalidar

router = APIRouter()
TIPOS = ("cliente", "codigo", "marca", "division", "grupo", "etiqueta")
EFECTOS = ("todo", "piezas")


def _ser(r):
    return {"id": r.id, "vendedor": r.vendedor, "tipo": r.tipo, "valor": r.valor, "efecto": r.efecto, "nota": r.nota or "",
            "activa": bool(r.activa), "creado_por": r.creado_por}


@router.get("")
async def listar(db: AsyncSession = Depends(get_db), u: Usuario = Depends(usuario_actual)):
    q = select(ReglaExclusion).order_by(ReglaExclusion.vendedor, ReglaExclusion.tipo, ReglaExclusion.valor)
    if u.rol == "vendedor":
        q = q.where(ReglaExclusion.vendedor.in_(["*", u.vendedor_odoo or "\0"]))
    return [_ser(r) for r in (await db.execute(q)).scalars()]


@router.post("")
async def crear(body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    tipo, efecto = body.get("tipo"), body.get("efecto", "todo")
    valor = str(body.get("valor", "")).strip()
    if tipo not in TIPOS or efecto not in EFECTOS or not valor:
        raise HTTPException(400, f"Tipo ({', '.join(TIPOS)}), valor y efecto ({', '.join(EFECTOS)}) son obligatorios.")
    r = ReglaExclusion(vendedor=(body.get("vendedor") or "*").strip(), tipo=tipo, valor=valor, efecto=efecto,
                       nota=(body.get("nota") or "")[:300], creado_por=u.usuario)
    db.add(r); await db.commit(); invalidar()
    await bitacora(db, u.usuario, "REGLA_NUEVA", f"{r.vendedor}: {tipo}={valor} ({efecto})")
    return _ser(r)


@router.patch("/{rid}")
async def cambiar(rid: int, body: dict, db: AsyncSession = Depends(get_db), u: Usuario = Depends(jefe_o_admin)):
    r = await db.get(ReglaExclusion, rid)
    if not r:
        raise HTTPException(404, "No existe la regla.")
    r.activa = bool(body.get("activa", r.activa))
    await db.commit(); invalidar()
    await bitacora(db, u.usuario, "REGLA_ACTIVA" if r.activa else "REGLA_INACTIVA", f"#{rid} {r.vendedor}: {r.tipo}={r.valor}")
    return _ser(r)
