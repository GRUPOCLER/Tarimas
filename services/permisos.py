"""
Modulos del sistema y acceso por usuario.
Cada usuario tiene, por modulo, un rol propio. 'admin' (rol global) entra a todo.
Las rutas de cada modulo usan acceso_modulo("<modulo>"): devuelve el usuario con
user["rol"] = rol que tiene EN ESE MODULO (o "admin"), asi los checks existentes
(user["rol"] in (...)) siguen funcionando sin cambios.
"""
from fastapi import Depends, Header, HTTPException
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import Usuario, UsuarioModulo
from services.auth import verificar_token, sesion_vigente

ROLES_INFO = {
    "operador":    "Opera el modulo; sin reimpresion, reapertura ni cancelacion",
    "auditor":     "Inventario: cuenta las ubicaciones que se le asignan y reporta incidencias",
    "auditor_lider": "Inventario: cuenta como auditor y ademas crea conteos ciclicos (aleatorios o de una ubicacion)",
    "gerente":     "Jefatura del modulo: autoriza, reabre, reimprime y registra operadores",
    "sap":         "Encargado SAP: carga OV y registra la entrega en SAP",
    "facturacion": "Facturacion: registra la factura",
    "vendedor":    "Ventas: consulta el avance de una OV por su numero",
    "sy":          "Servicio y Garantia: carga la relacion de equipos rehabilitados con su unidad de negocio y registra las ventas",
    "almacen":     "Jefe de almacen: valida lo que llega, toma evidencia, asigna ubicacion y da las salidas con factura",
    "gerente_comercial": "Gerente comercial: igual que Comercial y autoriza la cancelacion de ventas de rehabilitados",
    "comercial":   "Comercial: captura precios, aparta y vende rehabilitados",
    "garantias":   "Servicio y Garantia (ventas): ve las ofertas y registra ventas de rehabilitados, sin ver la lista de precios",
    "visualizador": "Solo lectura: ve toda la informacion del modulo y no puede crear, editar, cargar, aprobar, imprimir ni cancelar nada",
    "seguimiento": "Seguimiento: consulta cualquier OV y ve el listado completo de guias de paqueteria",
    "sucursal":    "Sucursal Raiker: confirma lo recibido de sus OV y reporta diferencias con evidencia",
    "coord_plataforma": "Mesa E-commerce: valida pedidos y arma tandas de sus plataformas; reporta partidas no enviadas",
    "coord_operativa": "Mesa E-commerce: libera tandas, registra la OV, envia el paquete y confirma recoleccion",
    "facturista":  "Mesa E-commerce: prepara y aprueba la facturacion de la tanda, concilia ingresos y emite las notas de credito",
    "dev_adm":     "Mesa E-commerce (devoluciones, administrativo): decide reutilizar o devolver una partida no enviada y solicita la nota de credito",
    "dev_op":      "Mesa E-commerce (devoluciones, operativo): recibe y resguarda fisicamente la partida no enviada",
    "demanda_inv": "Mesa E-commerce: mantiene la prioridad de almacenes y consulta existencias y quiebres",
    "coord_comercial": "Mesa E-commerce: consulta facturacion y conciliacion; recibe discrepancias",
    "embarques_ecom": "Embarques (Mesa E-commerce): reporta partidas no enviadas y confirma recoleccion",
    "jefe_ventas": "Reporte de ventas: ve todo el reporte por vendedor, carga metas, reglas, catalogo y ventas de otro ERP",
    "vendedor_ventas": "Reporte de ventas: ve solo su propio reporte (cumplimiento, clientes)",
    "lector":      "Plataforma de gastos: consulta el tablero y los movimientos dentro de su alcance",
    "editor":      "Plataforma de gastos: consulta y sincroniza desde Odoo (solo lectura en Odoo)",
    "planeacion":  "Forecast: dueno del proceso de planeacion; calcula, aprueba el plan y administra catalogos y cargas",
    "director":    "Forecast: aprueba ajustes al plan y ve los reportes de Direccion",
    "captura":     "Forecast: carga archivos de ventas, stock y OC, y captura ventas perdidas",
    "consulta":    "Forecast: solo lectura",
    "compras":     "Compras: consulta el reporte de Servicio y Garantia (incidencias y refacciones); no carga la base",
}

MODULOS = {
    "embarques": {
        "nombre": "Embarques", "ruta": "/embarques", "disponible": True,
        "desc": "Entregas, tarimas, cargas sueltas, listas de empaque y analisis",
        "roles": ["operador", "gerente"],
    },
    "inventario": {
        "nombre": "Inventario y Operaciones", "ruta": "/inventario", "disponible": True,
        "desc": "Mapa del almacen, existencias de Odoo y conteos de inventario",
        "roles": ["operador", "auditor", "auditor_lider", "gerente"],
    },
    "refacciones": {
        "nombre": "Refacciones", "ruta": "/ov", "disponible": True,
        "desc": "Control de OV: surtido, preparacion, entrega SAP, factura y etiquetas",
        "roles": ["operador", "gerente", "sap", "facturacion"],
    },
    "rehab": {
        "nombre": "Rehabilitados", "ruta": "/rehabilitados", "disponible": True,
        "desc": "Ingreso de equipos rehabilitados: carga por Servicio, validacion, recepcion y ubicacion en almacen, inventario y salida fisica de lo vendido",
        "roles": ["sy", "almacen", "auditor"],
    },
    "comercial": {
        "nombre": "Ventas de rehabilitados", "ruta": "/comercial", "disponible": True,
        "desc": "Precios, ofertas y venta de equipos rehabilitados",
        "roles": ["vendedor", "comercial", "gerente_comercial", "garantias"],
    },
    "calculadora": {
        "nombre": "Cálculo de unidad", "ruta": "/calculadora", "disponible": True,
        "desc": "Peso, volumen, unidad recomendada y Excel para Carta Porte 3.1, con el Catalogo de Pesos y Medidas",
        "roles": ["operador", "gerente"],
    },
    "catalogo": {
        "nombre": "Catálogo de Pesos y Medidas", "ruta": "/catalogo", "disponible": True,
        "desc": "Pesos, medidas y caja master de cada SKU, completados con Odoo; avisa de los productos nuevos por registrar",
        "roles": ["operador", "gerente"],
    },
    "compras_syg": {
        "nombre": "Servicio y Garantía para Compras", "ruta": "/compras-syg", "disponible": True,
        "desc": "Incidencias por producto, refacciones utilizadas, 80/20 y revisión de errores de captura contra los catálogos",
        "roles": ["compras", "gerente"],
    },
    "mesa_ecom": {
        "nombre": "Mesa de Control E-commerce", "ruta": "/mesa-ecommerce", "disponible": True,
        "desc": "Venta e-commerce de Raiker por tandas: partidas no enviadas, seguimiento a recoleccion, lectura de Odoo, facturacion y conciliacion (solo lectura en Odoo)",
        "roles": ["coord_plataforma", "coord_operativa", "facturista", "dev_adm", "dev_op", "demanda_inv", "coord_comercial", "embarques_ecom", "gerente"],
    },
    "portal_ov": {
        "nombre": "Seguimiento de OV y guías", "ruta": "/portal", "disponible": True,
        "desc": "Avance de una OV y guías de paquetería. Sucursal Raiker: confirma lo recibido y reporta diferencias",
        "roles": ["vendedor", "seguimiento", "sucursal"],
    },
    "forecast": {
        "nombre": "Forecast", "ruta": "/forecast", "disponible": True,
        "desc": "Planeacion de la demanda: forecast, plan, compras sugeridas, stock proyectado y reportes",
        "roles": ["planeacion", "director", "gerente", "compras", "captura", "consulta"],
    },
    "ventas": {
        "nombre": "Reporte de ventas", "ruta": "/ventas", "disponible": True,
        "desc": "Ventas por vendedor desde Odoo: cumplimiento de meta, clientes por zona, categorias, monitoreo y acumulado del anio (solo lectura en Odoo)",
        "roles": ["jefe_ventas", "vendedor_ventas"],
    },
    "gastos": {
        "nombre": "Plataforma de gastos", "ruta": "/gastos", "disponible": True,
        "desc": "Gasto de todos los almacenes y sociedades desde la contabilidad analitica de Odoo (solo lectura)",
        "roles": ["lector", "editor"],
    },
}

for _m in MODULOS.values():          # cualquier modulo puede darse en solo lectura
    _m["roles"].append("visualizador")


def catalogo():
    return [{"id": k, **v} for k, v in MODULOS.items()]

async def cargar_usuario(db: AsyncSession, usuario: str):
    r = await db.execute(select(Usuario).where(Usuario.usuario == usuario))
    return r.scalar_one_or_none()

async def modulos_de(db: AsyncSession, u: Usuario) -> dict:
    """{modulo: rol}. Admin: todos con 'admin'."""
    if u.rol == "admin":
        return {k: "admin" for k in MODULOS}
    r = await db.execute(select(UsuarioModulo).where(UsuarioModulo.usuario == u.usuario))
    mods = {m.modulo: m.rol for m in r.scalars() if m.modulo in MODULOS}
    if mods.get("inventario") in ("auditor", "auditor_lider") and "rehab" not in mods:
        mods["rehab"] = "auditor"      # los auditores de Inventario tambien son testigos de la recepcion de rehabilitados
    if mods.get("rehab") in ("comercial", "gerente_comercial"):
        mods.setdefault("comercial", mods.pop("rehab"))   # lo comercial de Rehabilitados vive ahora en Ventas y Seguimiento
    if mods.get("rehab") == "sy":
        mods.setdefault("comercial", "garantias")         # Servicio y Garantia a veces registra ventas: ve Ofertas y Venta
    return mods

async def usuario_actual(authorization: str = Header(None), db: AsyncSession = Depends(get_db)):
    """Usuario autenticado, leido de la BD en cada llamada: si se desactiva
    o se le quita un modulo, el cambio aplica de inmediato (sin esperar al token)."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Sin autorizacion")
    payload = verificar_token(authorization.split(" ")[1])
    if not payload:
        raise HTTPException(status_code=401, detail="Token invalido")
    u = await cargar_usuario(db, payload.get("sub"))
    if not u or not u.activo:
        raise HTTPException(status_code=401, detail="Usuario inactivo")
    if not sesion_vigente(payload, u):
        raise HTTPException(status_code=401, detail="Sesion cerrada: vuelve a iniciar sesion")
    mods = await modulos_de(db, u)
    # El visualizador lee con el rol 'admin' del modulo; lo de escribir lo bloquea services/solo_lectura.py
    solo = sorted(m for m, r in mods.items() if r == "visualizador")
    mods = {m: ("admin" if r == "visualizador" else r) for m, r in mods.items()}
    return {**payload, "rol": "admin" if u.rol == "admin" else "usuario", "modulos": mods, "solo_lectura": solo}

def acceso_modulo(modulo: str):
    async def dep(user: dict = Depends(usuario_actual)):
        rol = user["modulos"].get(modulo)
        if not rol:
            raise HTTPException(status_code=403, detail="No tienes acceso a este modulo")
        return {**user, "rol": rol, "modulo": modulo}
    return dep

def acceso_seguimiento():
    """OV y guias: entra quien tiene Seguimiento de OV y guias (vendedor o seguimiento) o, como antes, Ventas (comercial).
    El rol que ven las rutas es el de Comercial: 'comercial' = listado completo; 'vendedor' = solo lo suyo."""
    async def dep(user: dict = Depends(usuario_actual)):
        m = user["modulos"]
        rp = m.get("portal_ov")
        if rp in ("vendedor", "seguimiento", "admin"):
            return {**user, "rol": {"seguimiento": "comercial"}.get(rp, rp), "modulo": "portal_ov"}
        if m.get("comercial"):
            return {**user, "rol": m["comercial"], "modulo": "comercial"}
        raise HTTPException(status_code=403, detail="No tienes acceso a este modulo")
    return dep

async def guardar_modulos(db: AsyncSession, usuario: str, modulos: dict):
    """Reemplaza los accesos del usuario. Valida modulo y rol."""
    limpio = {}
    for m, rol in (modulos or {}).items():
        if m not in MODULOS:
            raise HTTPException(status_code=400, detail=f"Modulo invalido: {m}")
        if not rol:
            continue
        if rol not in MODULOS[m]["roles"]:
            raise HTTPException(status_code=400, detail=f"Rol '{rol}' no existe en {MODULOS[m]['nombre']}")
        limpio[m] = rol
    await db.execute(delete(UsuarioModulo).where(UsuarioModulo.usuario == usuario))
    for m, rol in limpio.items():
        db.add(UsuarioModulo(usuario=usuario, modulo=m, rol=rol))
    return limpio
