"""Actualizacion de datos: una sola rutina para la corrida automatica diaria, el boton "Solicitar actualizacion"
y el cron externo (si se sigue usando). Pasos:
  1. Sincronizar Odoo (ultimos 3 meses de ventas + stock + OC + stock de seguridad + productos).
  2. Detectar ventas atipicas.
  3. Forecast: los dias 1 a 3 del mes, si aun no hay corrida con el mes recien cerrado (queda oficial);
     o si quien la solicita lo pide expresamente.
  4. Vaciar la cache y precalcular tablero y reportes.
Solo corre una a la vez. El programador interno la lanza cada dia a ACTUALIZACION_HORA (hora de CDMX) y, si el
servidor estuvo apagado a esa hora, la corre al arrancar (una vez por dia)."""
import asyncio
import json
import os
import traceback
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, update, and_
from forecast.db import AsyncSessionLocal
from forecast.models import Tarea, ForecastCorrida
from forecast.services.util import TZ, hoy, ultimo_mes_cerrado

HORA = os.getenv("ACTUALIZACION_HORA", "02:00")
AUTOMATICA = os.getenv("ACTUALIZACION_AUTOMATICA", "1") != "0"
MESES = int(os.getenv("ACTUALIZACION_MESES", "3"))
PASOS = ["Sincronizando Odoo", "Detectando ventas atípicas", "Calculando forecast", "Actualizando tablero y reportes"]

_candado = asyncio.Lock()
_tarea_actual = {"t": None}
_calentar = {"fn": None}


def _utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(d):
    return d.isoformat() + "Z" if d else None


def a_dict(t: Tarea) -> dict:
    return {"id": t.id, "origen": t.origen, "usuario": t.usuario, "estado": t.estado, "paso": t.paso,
            "inicio": iso(t.inicio), "fin": iso(t.fin), "resumen": json.loads(t.resumen or "{}"), "error": t.error,
            "duracion_seg": round((t.fin - t.inicio).total_seconds()) if t.fin and t.inicio else None}


def configurar(calentar):
    _calentar["fn"] = calentar


async def _paso(tid, i, extra=None):
    async with AsyncSessionLocal() as db:
        await db.execute(update(Tarea).where(Tarea.id == tid).values(paso=f"{PASOS[i]} ({i + 1} de {len(PASOS)})"))
        await db.commit()


async def ejecutar(origen: str, usuario: str | None, con_forecast: bool = False, tid: int | None = None) -> dict:
    """Corre la actualizacion completa. Si ya hay una en curso, espera a que termine (no corre dos a la vez)."""
    from forecast.services import sincronizar, forecast, cache
    async with _candado:
        if tid is None:
            async with AsyncSessionLocal() as db:
                t = Tarea(origen=origen, usuario=usuario, estado="en_curso", inicio=_utc(), paso=PASOS[0])
                db.add(t)
                await db.commit()
                tid = t.id
        resumen, estado, error = {}, "ok", None
        try:
            await _paso(tid, 0)
            async with AsyncSessionLocal() as db:
                r = await sincronizar.sincronizar_odoo(db, usuario or origen, meses=MESES)
            resumen["odoo"] = {k: v for k, v in r.items() if not isinstance(v, (list, dict))}
            await _paso(tid, 1)
            async with AsyncSessionLocal() as db:
                resumen["atipicas"] = await forecast.detectar_atipicas(db)
            await _paso(tid, 2)
            async with AsyncSessionLocal() as db:
                falta_oficial = hoy().day <= 3 and not (await db.execute(select(ForecastCorrida.id).where(
                    ForecastCorrida.ultimo_mes_cerrado == ultimo_mes_cerrado()).limit(1))).scalar()
                if con_forecast or falta_oficial:
                    f = await forecast.correr(db, usuario or origen)
                    resumen["forecast"] = {"corrida": f["corrida"], "oficial": f["oficial"], "series": f["series"]}
                else:
                    resumen["forecast"] = "sin cambios (el forecast se calcula al cerrar el mes o cuando se pide)"
            await _paso(tid, 3)
        except Exception as e:
            estado = "error"
            error = str(e)[:1000] or e.__class__.__name__
            traceback.print_exc()
        finally:
            cache.limpiar()
            if _calentar["fn"]:
                cache.precalentar(_calentar["fn"])
            async with AsyncSessionLocal() as db:
                await db.execute(update(Tarea).where(Tarea.id == tid).values(
                    estado=estado, fin=_utc(), error=error, paso=None if estado == "ok" else "Se detuvo con error",
                    resumen=json.dumps(resumen, ensure_ascii=False, default=str)))
                await db.commit()
        return {"id": tid, "estado": estado, "error": error, "resumen": resumen}


async def en_curso():
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(Tarea).where(Tarea.estado == "en_curso").order_by(Tarea.id.desc()).limit(1))).scalar_one_or_none()


async def solicitar(usuario: str, con_forecast: bool = False) -> dict:
    """Boton 'Solicitar actualizacion': arranca en segundo plano y responde de inmediato."""
    t = await en_curso()
    if t or _candado.locked():
        return {"ya_en_curso": True, "tarea": a_dict(t) if t else None}
    async with AsyncSessionLocal() as db:
        t = Tarea(origen="manual", usuario=usuario, estado="en_curso", inicio=_utc(), paso="En cola")
        db.add(t)
        await db.commit()
        tid = t.id
    _tarea_actual["t"] = asyncio.create_task(ejecutar("manual", usuario, con_forecast, tid))
    async with AsyncSessionLocal() as db:
        return {"ya_en_curso": False, "tarea": a_dict(await db.get(Tarea, tid))}


def proxima(ahora: datetime | None = None) -> datetime:
    """Proxima corrida automatica en hora de CDMX."""
    ahora = ahora or datetime.now(TZ)
    h, m = (int(x) for x in HORA.split(":"))
    p = ahora.replace(hour=h, minute=m, second=0, microsecond=0)
    return p if p > ahora else p + timedelta(days=1)


async def estado() -> dict:
    async with AsyncSessionLocal() as db:
        ult = [a_dict(t) for t in (await db.execute(select(Tarea).order_by(Tarea.id.desc()).limit(10))).scalars()]
    ok = next((t for t in ult if t["estado"] == "ok"), None)
    return {"en_curso": next((t for t in ult if t["estado"] == "en_curso"), None), "ultima": ult[0] if ult else None, "ultima_ok": ok,
            "historial": ult, "automatica": AUTOMATICA, "hora": HORA,
            "proxima": proxima().isoformat() if AUTOMATICA else None, "pasos": PASOS}


async def _hecha_hoy() -> bool:
    """Ya corrio una actualizacion (automatica o manual) con exito despues de la hora programada de hoy."""
    ahora = datetime.now(TZ)
    h, m = (int(x) for x in HORA.split(":"))
    marca = ahora.replace(hour=h, minute=m, second=0, microsecond=0)
    if marca > ahora:
        marca -= timedelta(days=1)
    desde = marca.astimezone(timezone.utc).replace(tzinfo=None)
    async with AsyncSessionLocal() as db:
        return bool((await db.execute(select(Tarea.id).where(and_(Tarea.estado == "ok", Tarea.inicio >= desde)).limit(1))).scalar())


async def programador():
    """Bucle de la corrida diaria. Al arrancar marca como interrumpidas las que quedaron a medias."""
    async with AsyncSessionLocal() as db:
        await db.execute(update(Tarea).where(Tarea.estado == "en_curso").values(
            estado="error", fin=_utc(), paso="Se detuvo con error", error="Interrumpida: el servidor se reinició."))
        await db.commit()
    if not AUTOMATICA:
        return
    await asyncio.sleep(30)            # deja arrancar el servidor y precalentar
    while True:
        try:
            if not await _hecha_hoy() and os.getenv("ODOO_URL"):
                await ejecutar("automatica", None)
        except asyncio.CancelledError:
            raise
        except Exception:
            traceback.print_exc()
        espera = (proxima() - datetime.now(TZ)).total_seconds()
        await asyncio.sleep(max(60.0, espera + 5))
