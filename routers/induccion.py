"""Visita guiada (/api/induccion): que ya vio cada persona y evidencia para el SGC. No da ni quita permisos."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from services.permisos import usuario_actual
from models.induccion import InduccionReg
from models.models import Usuario

router = APIRouter()
TIPOS = ("general", "novedades", "modulo")


class Marca(BaseModel):
    tipo: str
    version: int
    modulo: str | None = None
    resultado: str = "completada"


@router.get("/mia")
async def mia(u: dict = Depends(usuario_actual), db: AsyncSession = Depends(get_db)):
    filas = (await db.execute(select(InduccionReg).where(InduccionReg.usuario == u["sub"], InduccionReg.anulado.isnot(True)))).scalars().all()
    general = max([f.version for f in filas if f.tipo in ("general", "novedades")] or [0])
    modulos: dict[str, int] = {}
    for f in filas:
        if f.tipo == "modulo" and f.modulo:
            modulos[f.modulo] = max(modulos.get(f.modulo, 0), f.version)
    return {"version_general": general, "modulos": modulos}


@router.post("/marcar")
async def marcar(b: Marca, u: dict = Depends(usuario_actual), db: AsyncSession = Depends(get_db)):
    if b.tipo not in TIPOS or b.resultado not in ("completada", "omitida") or b.version < 1:
        raise HTTPException(400, "Datos de induccion no validos")
    if b.tipo == "modulo" and not b.modulo:
        raise HTTPException(400, "Falta el modulo")
    db.add(InduccionReg(usuario=u["sub"], tipo=b.tipo, version=b.version, modulo=(b.modulo or None) if b.tipo == "modulo" else None, resultado=b.resultado))
    await db.commit()
    return {"ok": True}


async def _admin(u: dict = Depends(usuario_actual)):
    if u.get("rol") != "admin":
        raise HTTPException(403, "Solo el administrador puede ver el registro de induccion")
    return u


@router.get("/registro")
async def registro(vigente: int = 1, _: dict = Depends(_admin), db: AsyncSession = Depends(get_db)):
    """Una fila por persona activa: ultima version vista, cuando, y si quedo pendiente de la version vigente."""
    usuarios = (await db.execute(select(Usuario).where(Usuario.activo == True).order_by(Usuario.usuario))).scalars().all()  # noqa: E712
    filas = (await db.execute(select(InduccionReg).where(InduccionReg.anulado.isnot(True)).order_by(InduccionReg.fecha))).scalars().all()
    por: dict[str, list] = {}
    for f in filas:
        por.setdefault(f.usuario, []).append(f)
    out = []
    for us in usuarios:
        rs = por.get(us.usuario, [])
        gen = [f for f in rs if f.tipo in ("general", "novedades")]
        ult = gen[-1] if gen else None
        vista = max([f.version for f in gen] or [0])
        out.append({"usuario": us.usuario, "nombre": us.nombre_display or us.usuario, "version_vista": vista,
                    "fecha": ult.fecha.isoformat() if ult and ult.fecha else None, "resultado": ult.resultado if ult else None,
                    "modulos_vistos": len({f.modulo for f in rs if f.tipo == "modulo"}), "pendiente": vista < vigente})
    return {"vigente": vigente, "personas": out, "pendientes": sum(1 for x in out if x["pendiente"])}


@router.delete("/{usuario}")
async def reiniciar(usuario: str, _: dict = Depends(_admin), db: AsyncSession = Depends(get_db)):
    """Para que la persona vuelva a ver la visita guiada (p. ej. cambio de puesto). Anula los registros, no los borra."""
    r = await db.execute(update(InduccionReg).where(InduccionReg.usuario == usuario, InduccionReg.anulado.isnot(True)).values(anulado=True))
    await db.commit()
    return {"ok": True, "anulados": r.rowcount}
