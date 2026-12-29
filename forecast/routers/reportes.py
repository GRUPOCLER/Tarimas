from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from forecast.db import get_db
from forecast.models import Usuario
from forecast.auth import lectura, canales_de, puede_canal, datos_empresa
from forecast.services import reportes, margen, forecast, cache, clientes
from forecast.services import cumplimiento as cumplimiento_svc

router = APIRouter()


@router.get("/resumen")
async def resumen(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    c = canales_de(u)
    return await cache.memo(("resumen", tuple(sorted(c)) if c else None), lambda: reportes.resumen(db, c))


@router.get("/precision")
async def precision(db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    c = canales_de(u)
    return await cache.memo(("precision", tuple(sorted(c)) if c else None), lambda: reportes.precision(db, c))


@router.get("/ajustes-motivos")
async def ajustes_motivos(meses: int = 6, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    c = canales_de(u)
    return await cache.memo(("ajustes-motivos", meses, tuple(sorted(c)) if c else None), lambda: reportes.ajustes_motivos(db, max(1, min(meses, 24)), c))


@router.get("/cumplimiento")
async def cumplimiento(fin: str = "", meses: int = 1, corte: str = "inicio", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Plan (forecast oficial + ajustes aprobados) contra lo facturado, por canal: piezas, pesos y mezcla de productos."""
    if corte not in ("inicio", "final"):
        raise HTTPException(422, "corte debe ser inicio o final")
    c = canales_de(u)
    return await cache.memo(("cumplimiento", fin, meses, corte, tuple(sorted(c)) if c else None), lambda: cumplimiento_svc.resumen(db, fin or None, meses, corte, c))


@router.get("/cumplimiento/por")
async def cumplimiento_por(dim: str = "categoria", fin: str = "", meses: int = 1, corte: str = "inicio", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    if dim not in ("categoria", "vendedor"):
        raise HTTPException(400, "dim debe ser categoria o vendedor.")
    c = canales_de(u)
    return await cache.memo(("cumplimiento-por", dim, fin, meses, corte, tuple(sorted(c)) if c else None), lambda: cumplimiento_svc.por_dimension(db, dim, fin or None, meses, corte, c))


@router.get("/cumplimiento/detalle")
async def cumplimiento_detalle(canal: str, fin: str = "", meses: int = 1, corte: str = "inicio", db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    if not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")
    return await cumplimiento_svc.detalle(db, canal, fin or None, meses, corte)


@router.get("/inventario")
async def inventario(db: AsyncSession = Depends(get_db), u: Usuario = Depends(datos_empresa)):
    return await cache.memo("inventario", lambda: reportes.inventario(db))


@router.get("/perdidas")
async def perdidas(meses: int = 6, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    return await reportes.perdidas(db, max(1, min(24, meses)), canales_de(u))


@router.get("/abc-xyz/productos")
async def abc_xyz_productos(celda: str, db: AsyncSession = Depends(get_db), u: Usuario = Depends(datos_empresa)):
    """Los productos de una celda de la matriz ABC-XYZ (ej. AX), con ultima venta, demanda, forecast, stock y ultima compra."""
    try:
        return await cache.memo(("abc_productos", celda.upper()), lambda: reportes.abc_xyz_productos(db, celda))
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/abc-xyz")
async def abc_xyz(db: AsyncSession = Depends(get_db), u: Usuario = Depends(datos_empresa)):
    return await cache.memo("abc", lambda: reportes.abc_xyz(db))


@router.get("/margen")
async def margen_rotacion(canal: str = "", db: AsyncSession = Depends(get_db), u: Usuario = Depends(datos_empresa)):
    from fastapi import HTTPException
    from forecast.auth import puede_canal
    if canal and not puede_canal(u, canal):
        raise HTTPException(403, "No tienes acceso a ese canal.")

    async def calc():
        req = await forecast.requerimiento(db)
        return await margen.reporte(db, {f["sku"]: f["semaforo"] for f in req["filas"]}, canal or None)
    return await cache.memo(("reporte_margen", canal), calc)


@router.get("/clientes-atipicos")
async def clientes_atipicos(meses: int = 3, db: AsyncSession = Depends(get_db), u: Usuario = Depends(lectura)):
    """Pedidos fuera de lo normal, agrupados por cliente y por vendedor."""
    meses = max(1, min(12, meses))
    c = canales_de(u)
    return await cache.memo(("clientes_atipicos", meses, tuple(sorted(c)) if c else None), lambda: clientes.analizar(db, meses, c))
