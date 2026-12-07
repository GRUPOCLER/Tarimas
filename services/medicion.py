"""Medidor de rendimiento (solo lectura de datos; no cambia el comportamiento de la API).

Por peticion registra: tiempo total, tiempo en BD, numero de consultas y tamano de la respuesta.
Guarda las ultimas N muestras por ruta en memoria (se reinicia con cada despliegue) y escribe en el log
las peticiones lentas. Resumen para administradores: GET /api/admin/medicion
Variables: MEDIR=0 lo apaga; MEDIR_LENTA_MS (default 500); MEDIR_MUESTRAS (default 400).
"""
import os, time, contextvars
from collections import defaultdict, deque
from sqlalchemy import event

ACTIVO = os.getenv("MEDIR", "1") != "0"
LENTA_MS = float(os.getenv("MEDIR_LENTA_MS", "500"))
MUESTRAS = int(os.getenv("MEDIR_MUESTRAS", "400"))

_ctx = contextvars.ContextVar("medicion", default=None)
_rutas = defaultdict(lambda: deque(maxlen=MUESTRAS))     # "GET /api/x/{id}" -> (ms, db_ms, consultas, bytes, status)
_tareas = defaultdict(lambda: deque(maxlen=100))         # "sync_odoo" -> (ms, filas)
_inicio = time.time()


def instalar(engine):
    """Cuenta consultas y tiempo en BD de la peticion en curso."""
    if not ACTIVO:
        return

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _antes(conn, cursor, statement, parameters, context, executemany):
        conn.info.setdefault("_t", []).append(time.perf_counter())

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def _despues(conn, cursor, statement, parameters, context, executemany):
        m = _ctx.get()
        pila = conn.info.get("_t")
        if m is not None and pila:
            m["db"] += time.perf_counter() - pila.pop()
            m["q"] += 1
        elif pila:
            pila.pop()


class Medidor:
    """Middleware ASGI puro (no usa BaseHTTPMiddleware para conservar el contexto de la peticion)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if not ACTIVO or scope["type"] != "http" or scope["path"].startswith("/api/admin/medicion"):
            return await self.app(scope, receive, send)
        m = {"db": 0.0, "q": 0, "bytes": 0, "status": 0}
        tok = _ctx.set(m)
        t0 = time.perf_counter()

        async def _send(msg):
            if msg["type"] == "http.response.start":
                m["status"] = msg["status"]
            elif msg["type"] == "http.response.body":
                m["bytes"] += len(msg.get("body") or b"")
            await send(msg)
        try:
            await self.app(scope, receive, _send)
        finally:
            ms = (time.perf_counter() - t0) * 1000
            ruta = scope.get("route")
            clave = f"{scope['method']} {getattr(ruta, 'path', None) or scope['path']}"
            _rutas[clave].append((ms, m["db"] * 1000, m["q"], m["bytes"], m["status"]))
            if ms >= LENTA_MS:
                print(f"[lenta] {clave} {ms:.0f} ms (bd {m['db'] * 1000:.0f} ms, {m['q']} consultas, {m['bytes'] / 1024:.0f} KB, {m['status']})")
            _ctx.reset(tok)


def tarea(nombre, ms, filas=0):
    """Registra una tarea de fondo (p. ej. la sync con Odoo)."""
    if ACTIVO:
        _tareas[nombre].append((ms, filas))
        if ms >= 5000:
            print(f"[lenta] tarea {nombre} {ms / 1000:.1f} s ({filas} filas)")


def _pct(v, p):
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * p))] if v else 0


def resumen(minimo=1):
    filas = []
    for k, d in _rutas.items():
        if len(d) < minimo:
            continue
        ms = [x[0] for x in d]
        filas.append({"ruta": k, "n": len(d), "p50_ms": round(_pct(ms, .5)), "p95_ms": round(_pct(ms, .95)), "max_ms": round(max(ms)),
                      "bd_ms_prom": round(sum(x[1] for x in d) / len(d)), "consultas_prom": round(sum(x[2] for x in d) / len(d), 1),
                      "kb_prom": round(sum(x[3] for x in d) / len(d) / 1024, 1), "errores": sum(1 for x in d if x[4] >= 500)})
    filas.sort(key=lambda r: r["p95_ms"] * r["n"], reverse=True)
    tareas = {k: {"n": len(d), "p50_s": round(_pct([x[0] for x in d], .5) / 1000, 1), "max_s": round(max(x[0] for x in d) / 1000, 1),
                  "filas_ult": d[-1][1]} for k, d in _tareas.items()}
    return {"desde_horas": round((time.time() - _inicio) / 3600, 1), "lenta_ms": LENTA_MS, "rutas": filas, "tareas": tareas}


def reiniciar():
    global _inicio
    _rutas.clear(); _tareas.clear(); _inicio = time.time()
