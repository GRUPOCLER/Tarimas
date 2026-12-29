"""App minima solo con CLER Forecast montado (rutas /api/fc), para probarlo aislado del resto de Tarimas."""
import os
from contextlib import asynccontextmanager
os.environ["FORECAST_ACTIVO"] = "1"
from fastapi import FastAPI
from forecast import app as fc


@asynccontextmanager
async def _lifespan(a):
    await fc.iniciar()
    yield
    await fc.detener()

app = FastAPI(lifespan=_lifespan)
app.include_router(fc.router)
app.middleware("http")(fc.vaciar_cache)
