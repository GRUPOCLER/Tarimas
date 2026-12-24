"""Mesa de Control E-commerce: reglas de negocio puras (sin base de datos ni Odoo), para probarlas aparte."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo


def ahora_mx() -> datetime:
    """Hora de Mexico (sin zona), para fechas y dias naturales del modulo."""
    return datetime.now(ZoneInfo("America/Mexico_City")).replace(tzinfo=None, microsecond=0)

PLATAFORMAS_DEF = "Mercado Libre,Full Meli,Amazon,Walmart,Coppel,Liverpool,Elektra,Sears,Pagina Oficial"   # las de la hoja FACTURAS 2026
CAUSAS = {"cliente_cancelo": "El cliente cancelo", "paqueteria_no_recolecto": "La paqueteria no recolecto", "guia_sin_escaneo": "Guia sin escaneo",
          "producto_equivocado": "Producto equivocado", "equipo_dos_partes": "Equipo en dos partes", "otra": "Otra"}
ESTADOS_EXC = ["REPORTADA", "RESGUARDADA", "REUTILIZADA", "DEVOLUCION", "CERRADA"]

# parametro -> (valor por defecto, descripcion). Todo se edita desde la herramienta.
PARAMETROS = {
    "plataformas": (PLATAFORMAS_DEF, "Plataformas de venta (separadas por coma)"),
    "cortes": ("09:00,11:00,13:00,15:00", "Cortes fijos de liberacion de tandas (RN-03)"),
    "max_tandas_abiertas": ("6", "Maximo de tandas abiertas entre OV generada y timbrada (RN-04)"),
    "tolerancia_importe": ("1.00", "Tolerancia de importes OV vs ventas vs factura IC, en pesos (RN-09)"),
    "min_validada": ("30", "Tiempo objetivo en VALIDADA (min)"), "min_ov_generada": ("240", "Tiempo objetivo en OV_GENERADA (min)"),
    "min_surtida": ("30", "Tiempo objetivo en SURTIDA (min)"), "min_factura_ic": ("30", "Tiempo objetivo en FACTURA_IC (min)"),
    "min_lista_facturar": ("60", "Tiempo objetivo en LISTA_FACTURAR (min)"), "min_checklist_ok": ("30", "Tiempo objetivo en CHECKLIST_OK (min)"),
    "min_timbrada": ("60", "Tiempo objetivo en TIMBRADA (min)"),
    "dias_aviso_exc": ("4", "Dia natural en espera en que se avisa de una partida resguardada (RN-12)"),
    "dias_vencida_exc": ("5", "Dia natural en que debe solicitarse la devolucion (RN-12)"),
    "prioridad_almacenes": ("PT,Merida,Puebla,Monterrey,Elite GDL,Oaxaca", "Orden de prioridad de almacenes (CU-05). Elite GDL y Oaxaca salen en la hoja actual: confirmar su lugar"),
    "almacen_virtual": ('{"Mercado Libre":"MELI","Full Meli":"FULL","Amazon":"AMAZON","Walmart":"AMAZON","Coppel":"AMAZON","Liverpool":"CLES","Elektra":"CLES","Sears":"CLES","Pagina Oficial":"ECOMMERC"}', "Almacen virtual de Raiker por plataforma (JSON), tal como se usa hoy en la hoja. Sirve para leer la entrada de Odoo"),
    "mapa_almacenes": ("{}", "Mapa nombre -> id de almacen en Odoo, en JSON. Ej. {\"PT\": 1}"),
    "company_ecor_id": ("", "ID de la compania ECOR en Odoo"), "company_raiker_id": ("", "ID de la compania Raiker en Odoo"),
    "campo_uuid": ("l10n_mx_edi_cfdi_uuid", "Campo del UUID en account.move (confirmar con Sistemas)"),
    "correo_embarques": ("", "Correo de Embarques para el paquete de liberacion"),
    "correos_resumen": ("", "Correos del resumen diario (Coordinadora Operativa y Gerente)"),
}

# accion -> roles del modulo que pueden hacerla ('admin' siempre puede)
ACCIONES = {
    "reportar_exc": ["coord_plataforma", "coord_operativa", "dev_adm", "dev_op", "embarques_ecom"],
    "resguardar_exc": ["dev_op"],
    "decidir_exc": ["dev_adm"],                      # reutilizar y solicitar devolucion (CU-16, 17)
    "sincronizar": ["dev_adm", "facturista"],
    "prioridad_almacenes": ["demanda_inv"],
    "ver_bitacora": ["gerente"],
    "ver_tablero": ["gerente", "coord_operativa", "facturista", "demanda_inv", "coord_comercial", "coord_plataforma", "dev_adm", "dev_op"],
}


def puede(rol: str, accion: str) -> bool:
    return rol == "admin" or rol in ACCIONES.get(accion, [])


def permisos_de(rol: str) -> dict:
    return {a: puede(rol, a) for a in ACCIONES}


def norm_sku(s) -> str:
    return "".join(ch for ch in str(s or "").upper() if ch.isalnum())


def dias_espera(desde, hoy=None) -> int:
    """Dias naturales desde que se resguardo (dia del resguardo = 0)."""
    if not desde: return 0
    hoy = hoy or ahora_mx()
    return max(0, (hoy.date() - desde.date()).days)


def alerta_exc(estado, dias, aviso=4, vencida=5) -> str:
    """'' | 'aviso' (dia 4) | 'vencida' (dia 5 o mas). Solo aplica a lo que esta resguardado y no se ha decidido."""
    if estado != "RESGUARDADA": return ""
    if dias >= vencida: return "vencida"
    if dias >= aviso: return "aviso"
    return ""


def notas_requeridas(tiene_factura_raiker: bool) -> list:
    """RN-14: con factura Raiker, nota de credito Raiker y ECOR; sin ella, solo ECOR."""
    return ["RAIKER", "ECOR"] if tiene_factura_raiker else ["ECOR"]


def fifo(candidatas: list) -> list:
    """RN-11: se reutiliza primero la que mas tiempo lleva en espera (fecha_resguardo mas antigua)."""
    return sorted(candidatas, key=lambda x: (x["fecha_resguardo"] or datetime.max, x["id"]))


def folio_exc(hoy: datetime, existentes: list) -> str:
    pref = "EXC-" + hoy.strftime("%Y%m%d") + "-"
    n = max([int(x[len(pref):]) for x in existentes if x.startswith(pref) and x[len(pref):].isdigit()] + [0]) + 1
    return f"{pref}{n:02d}"


def nc_cubren(notas: list, tiene_factura_raiker: bool, id_ecor=None, id_raiker=None) -> bool:
    """Las notas de credito leidas de Odoo (cada una con 'company_id') cubren lo requerido (RN-14).
    Si no se configuraron los IDs de compania, basta con tener tantas notas como se requieren."""
    req = notas_requeridas(tiene_factura_raiker)
    if id_ecor and id_raiker:
        cs = {int(n.get("company_id") or 0) for n in notas}
        necesarias = {"ECOR": int(id_ecor), "RAIKER": int(id_raiker)}
        return all(necesarias[c] in cs for c in req)
    return len(notas) >= len(req)


def parse_json(t, defecto=None):
    try: return json.loads(t) if t else defecto
    except Exception: return defecto
