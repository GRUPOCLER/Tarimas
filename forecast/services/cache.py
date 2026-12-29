"""Cache en memoria para calculos pesados (plan completo, requerimiento, reportes).
Se vacia completo despues de cualquier escritura exitosa (POST, PATCH, PUT, DELETE): sincronizar, cargar archivo,
calcular forecast, aprobar un ajuste, etc. Asi nunca se sirve un dato viejo. Pensado para un solo proceso (un worker).
CACHE_SEGUNDOS limita ademas la vida de cada entrada (por si los datos cambian por otra via)."""
import asyncio, os, time

TTL = float(os.getenv("CACHE_SEGUNDOS", "900"))
_datos: dict = {}
_candados: dict = {}
_gen = {"n": 0}   # cambia en cada limpieza; un calculo que empezo antes no se guarda


def limpiar():
    _gen["n"] += 1
    _datos.clear()


async def memo(clave, fn):
    ahora = time.monotonic()
    v = _datos.get(clave)
    if v and ahora - v[0] < TTL:
        return v[1]
    candado = _candados.setdefault(clave, asyncio.Lock())
    async with candado:          # si dos pantallas piden lo mismo a la vez, se calcula una sola vez
        v = _datos.get(clave)
        if v and time.monotonic() - v[0] < TTL:
            return v[1]
        gen = _gen["n"]
        r = await fn()
        if gen == _gen["n"]:
            _datos[clave] = (time.monotonic(), r)
        return r


_calentando = {"tarea": None}


def precalentar(fn):
    """Recalcula en segundo plano lo mas consultado despues de vaciar la cache (sin bloquear la respuesta)."""
    t = _calentando["tarea"]
    if t and not t.done():
        t.cancel()

    async def correr():
        await asyncio.sleep(1.5)       # espera a que terminen escrituras seguidas (p. ej. varias aprobaciones)
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # el precalentado nunca debe tumbar nada
            print(f"[cache] precalentado fallo: {type(e).__name__}: {e}", flush=True)
    _calentando["tarea"] = asyncio.create_task(correr())
