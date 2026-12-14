"""Equipos rehabilitados: Servicio y Garantia los pasa al almacen y aun no estan en Odoo.
Flujo: relacion en Excel (precarga) -> envio "por recibir" -> el almacen confirma, califica (AA a D) y ubica con escaneo -> inventario propio.
Registro propio de la plataforma: Odoo NUNCA se modifica. La ocupacion de ubicaciones suma estos equipos (ver services.rehab_core)."""
import io, os, re, unicodedata, csv
from collections import defaultdict
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Response
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.models import RehabEnvio, RehabEquipo, RehabHistorial, RehabFoto, RehabPrecio, RehabDocumento, RehabConfig
from routers.inventario import log, archivo_csv
from services.permisos import usuario_actual
from routers.acomodo import cargar_cfg, resolver_nivel, ubs_visibles, capacidad, ocupadas_por_ubicacion, _rack_num
from services.inv_core import txt, ahora, iso
from services.rehab_core import ACEPTA_EXCESO, GRADOS, GRADO_TXT, ZONAS_GRADO, AREA_D, ORIGENES, UNIDADES, norm_origen, norm_unidad, norm_grado, peor_grado, espacios, ocupacion_rehab

router = APIRouter()

EVIDENCIA_OBLIGATORIA = os.getenv("REHAB_EVIDENCIA_OBLIGATORIA", "0") == "1"   # la foto al recibir es opcional; con REHAB_EVIDENCIA_OBLIGATORIA=1 se exige antes de aceptar


# ───────────────────────── accesos: modulo propio, 3 roles ─────────────────────────
async def reh_user(user: dict = Depends(usuario_actual)):
    com = user["modulos"].get("comercial")
    rol = user["modulos"].get("rehab") or (com if com in ("comercial", "gerente_comercial") else None)   # Ventas y Seguimiento usa estas mismas reglas
    if not rol:
        raise HTTPException(403, "No tienes acceso al modulo Rehabilitados")
    return {**user, "rol": rol, "email": txt(user["sub"]).lower(), "modulo": "rehab"}


def _exige(u, rol, quien):
    if u["rol"] not in ("admin", rol):
        raise HTTPException(403, f"Esta accion es de {quien}")


def exige_sy(u): _exige(u, "sy", "Servicio y Garantia")
def exige_almacen(u): _exige(u, "almacen", "el jefe de almacen")
def exige_comercial(u):
    if u["rol"] not in ("admin", "comercial", "gerente_comercial"):
        raise HTTPException(403, "Esta accion es de Comercial")
def exige_auditor(u): _exige(u, "auditor", "auditoria")


def no_sy(u):
    if u["rol"] == "sy":
        raise HTTPException(403, "Servicio y Garantia registra ventas pero no ve ni asigna la lista de precios")


def exige_venta(u):
    if u["rol"] not in ("admin", "comercial", "gerente_comercial", "almacen", "sy"):
        raise HTTPException(403, "Las ventas las registran Servicio y Garantia, Comercial o el jefe de almacen")


def _libre(e):
    """Un equipo se puede vender/dar salida/poner en lista de precios si ya lo valido un auditor (o es anterior al control)."""
    return txt(e.validacion) in ("", "validado")
MAX_FILAS = 3000
CFG_DEFECTO = {"desc_max": float(os.getenv("DESC_MAX_COMERCIAL", "10")), "apartado_dias": 5.0}   # el gerente comercial los cambia en Ventas y Seguimiento


async def cfg_valor(db, clave):
    r = await db.get(RehabConfig, clave)
    return r.valor if r and r.valor is not None else CFG_DEFECTO[clave]

# columnas de la plantilla y sus nombres alternos (el Excel de Servicio puede venir con otros encabezados)
COLUMNAS = [        # lo que lleva la plantilla; Servicio solo llena esto
    ("tarima", "Tarima", ("tarima", "pallet", "tarima no", "no tarima", "folio tarima", "numero de tarima", "bulto")),
    ("modelo", "Modelo", ("modelo", "sku", "codigo", "clave", "articulo", "producto", "item")),
    ("descripcion", "Descripcion", ("descripcion", "nombre", "equipo", "detalle")),
    ("cantidad", "Cantidad", ("cantidad", "cant", "piezas", "pzas", "qty")),
    ("grado", "Grado propuesto", ("grado propuesto", "grado", "clasificacion", "clase")),
    ("unidad", "Unidad de negocio", ("unidad de negocio", "unidad", "empresa", "duenio", "dueno", "propietario", "razon social")),
]
# se aceptan si el archivo los trae, pero no van en la plantilla: el ID lo genera la plataforma, el almacen asigna la ubicacion y captura observaciones
EXTRAS = [
    ("origen_tipo", "Tipo de movimiento", ("tipo de movimiento", "tipo movimiento", "movimiento", "tipo de origen", "origen", "motivo de ingreso")),
    ("origen_folio", "Folio de referencia", ("folio de referencia", "folio referencia", "referencia", "folio del movimiento", "folio movimiento", "folio de origen", "folio origen", "documento de origen", "referencia de servicio", "orden de servicio", "folio de servicio", "folio servicio", "folio justificante", "folio soporte", "folio", "orden", "os")),
    ("id", "ID", ("id", "id equipo", "id unico", "id de carga", "id carga", "clave unica", "id relacion")),
    ("serie", "Serie", ("serie", "no serie", "no de serie", "n de serie", "num de serie", "numero de serie", "numero serie", "n s", "ns", "num serie", "serial", "serie equipo")),
]


def _h(v):
    s = unicodedata.normalize("NFD", txt(v).lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


_ALIAS = {_h(a): k for k, _, al in COLUMNAS + EXTRAS for a in al}


def _filas_archivo(nombre, crudo):
    """Lee Excel (.xlsx) o CSV y devuelve (filas[dict por columna], avisos). Busca la fila de encabezados en las primeras 15."""
    matriz = []
    if txt(nombre).lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        try:
            wb = load_workbook(io.BytesIO(crudo), data_only=True, read_only=True)
        except Exception:
            raise HTTPException(422, "No pude abrir el Excel. Guardalo como .xlsx")
        ws = next((w for w in wb.worksheets if w.sheet_state == "visible" and not _h(w.title).startswith("instrucciones")), None)
        if not ws:
            raise HTTPException(422, "El Excel no tiene hojas con datos")
        for r in ws.iter_rows(values_only=True):
            matriz.append(["" if v is None else (str(int(v)) if isinstance(v, float) and v == int(v) else str(v)) for v in r])
    else:
        t = crudo.decode("utf-8-sig", errors="replace")
        pri = t.split("\n", 1)[0]
        sep = ";" if pri.count(";") > pri.count(",") else ","
        matriz = [list(r) for r in csv.reader(io.StringIO(t), delimiter=sep)]
    pos = None
    for i, r in enumerate(matriz[:15]):
        hits = {_ALIAS[_h(c)] for c in r if _h(c) in _ALIAS}
        if len(hits) >= 2 and ("modelo" in hits or "descripcion" in hits or "serie" in hits):
            pos = i; break
    if pos is None:
        raise HTTPException(422, "No encontre los encabezados. Usa la plantilla: " + ", ".join(c[1] for c in COLUMNAS))
    cols = {}
    for j, c in enumerate(matriz[pos]):
        k = _ALIAS.get(_h(c))
        if k and k not in cols:
            cols[k] = j
    filas = []
    for i, r in enumerate(matriz[pos + 1:], start=pos + 2):
        d = {k: txt(r[j]) if j < len(r) else "" for k, j in cols.items()}
        if any(d.values()):
            d["_fila"] = i
            filas.append(d)
    return filas, [nombre for k, nombre, _ in COLUMNAS if k in ("unidad",) and k not in cols]


# ───────────────────────── plantilla ─────────────────────────
@router.get("/plantilla")
async def plantilla(u: dict = Depends(reh_user)):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.worksheet.datavalidation import DataValidation
    wb = Workbook()
    ws = wb.active
    ws.title = "Relacion"
    ws.append([c[1] for c in COLUMNAS])
    oblig = {"modelo", "unidad"}
    for c, (k, _, _) in zip(ws[1], COLUMNAS):
        c.font = Font(bold=True, color="FFFFFF"); c.alignment = Alignment(horizontal="center", wrap_text=True)
        c.fill = PatternFill("solid", fgColor="9C2B2B" if k in oblig else "1F4E79")      # rojo = obligatoria
    for col, w in zip("ABCDEF", (12, 20, 42, 10, 16, 26)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    pos = {k: chr(65 + i) for i, (k, _, _) in enumerate(COLUMNAS)}
    for k, lista in (("unidad", list(UNIDADES)), ("grado", list(GRADOS))):
        dv = DataValidation(type="list", formula1='"' + ",".join(lista) + '"', allow_blank=True, showErrorMessage=True, errorTitle="Valor no valido", error="Elige una opcion de la lista")
        ws.add_data_validation(dv); dv.add(f"{pos[k]}2:{pos[k]}{MAX_FILAS + 1}")
    ins = wb.create_sheet("Instrucciones")
    for fila in [
        ["Relacion de equipos rehabilitados - como llenarla"], [""],
        ["Una fila por modelo. Si hay varias piezas iguales, pon la cantidad (vacia = 1). Los equipos de una misma tarima llevan el mismo valor en Tarima (T1, T2...); si vienen sueltos, deja Tarima vacia."],
        ["Columnas en ROJO = obligatorias: Modelo y Unidad de negocio (la sociedad dueña; sin ella no se puede vender). Descripcion y Grado propuesto son opcionales (el almacen confirma el grado al recibir)."],
        ["Una tarima NO puede mezclar sociedades: todas las filas de una misma tarima llevan la misma Unidad de negocio; si no, el archivo no se carga."],
        ["Unidad de negocio: duena del producto. Elige de la lista: " + ", ".join(UNIDADES) + "."],
        ["NO se captura: serie, ID, ubicacion ni observaciones. La plataforma genera el ID de cada equipo al cargar; el almacen asigna la ubicacion y anota observaciones al recibir."],
        ["Si vuelves a cargar el mismo archivo, los equipos que aun no se reciben se ACTUALIZAN en lugar de duplicarse; los ya recibidos no se tocan."],
        [""], ["Ejemplo: Tarima T1 | MOD-123 | Aspersora 20L | 4 | A | ECOR"],
        [""], ["Grados"],
    ] + [[g, GRADO_TXT[g]] for g in GRADOS]:
        ins.append(fila)
    ins["A1"].font = Font(bold=True, size=13)
    for c in ins["A"]:
        if c.value == "Grados":
            c.font = Font(bold=True)
    ins.column_dimensions["A"].width = 110
    for r in ins.iter_rows():
        r[0].alignment = Alignment(wrap_text=True, vertical="top")
    buf = io.BytesIO(); wb.save(buf)
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="plantilla_equipos_rehabilitados.xlsx"'})


# ───────────────────────── importar relacion ─────────────────────────
def _clave_serie(serie):
    return "S:" + serie


async def _existentes(db):
    """Equipos vigentes (no salidos) por clave de carga y las series ocupadas: ({clave: equipo}, {serie: clave})."""
    por_clave, series = {}, {}
    for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.estado != "salido"))).scalars():
        serie = txt(e.serie).upper()
        clave = txt(e.id_carga) or (_clave_serie(serie) if serie else "")
        if clave:
            por_clave[clave] = e
        if serie:
            series[serie] = clave
    return por_clave, series


def _clave_auto(f, n):
    import hashlib
    base = "|".join(_h(f.get(k)) for k in ("tarima", "modelo", "descripcion", "origen_folio")) + f"|{n}"
    return "A:" + hashlib.sha1(base.encode()).hexdigest()[:12]


def _validar(filas, ya):
    """ya = {serie: clave del equipo que la tiene}. Cada fila se expande en unidades con su clave de carga:
    ID explicito > serie > automatica (tarima+modelo+descripcion+folio+n). Misma clave que un equipo existente = actualizar."""
    ok, errores, vistas, claves, ocurr = [], [], set(), set(), {}
    for f in filas:
        n = f["_fila"]
        cant = 1
        if txt(f.get("cantidad")):
            try:
                cant = int(float(txt(f["cantidad"]).replace(",", ".")))
            except ValueError:
                errores.append({"fila": n, "motivo": f"Cantidad no valida: {f['cantidad']}"}); continue
            if cant < 1 or cant > 500:
                errores.append({"fila": n, "motivo": "Cantidad fuera de rango (1 a 500)"}); continue
        if not txt(f.get("modelo")):
            errores.append({"fila": n, "motivo": "Falta el modelo (codigo del producto)"}); continue
        g = txt(f.get("grado"))
        if g and not norm_grado(g):
            errores.append({"fila": n, "motivo": f"Grado no valido: {g} (usa AA, A, B, C o D)"}); continue
        og, un = norm_origen(f.get("origen_tipo")) or "", norm_unidad(f.get("unidad"))
        if not un:
            errores.append({"fila": n, "motivo": "Unidad de negocio no valida: " + (txt(f.get("unidad")) or "vacia") + " (usa " + ", ".join(UNIDADES) + ")"}); continue
        serie = txt(f.get("serie")).upper()
        idc = re.sub(r"\s+", "", txt(f.get("id")).upper())[:80]
        if serie and cant > 1:
            errores.append({"fila": n, "motivo": "Un equipo con serie no puede llevar cantidad mayor a 1"}); continue
        if serie:
            if serie in vistas:
                errores.append({"fila": n, "motivo": f"Serie repetida en el archivo: {serie}"}); continue
            vistas.add(serie)
        unidades = []
        for i in range(cant):
            if idc:
                k = idc if cant == 1 else f"{idc}-{i + 1}"
            elif serie:
                k = _clave_serie(serie)
            else:
                base = (_h(f.get("tarima")), _h(f.get("modelo")), _h(f.get("descripcion")), _h(f.get("origen_folio")))
                ocurr[base] = ocurr.get(base, 0) + 1
                k = _clave_auto(f, ocurr[base])
            if k in claves:
                errores.append({"fila": n, "motivo": f"El ID {k} esta repetido en el archivo"}); unidades = None; break
            unidades.append(k)
        if unidades is None:
            continue
        if serie and ya.get(serie):
            if idc and ya[serie] != unidades[0]:
                errores.append({"fila": n, "motivo": f"La serie {serie} ya esta registrada con otro ID ({ya[serie]})"}); continue
            if not idc:
                unidades = [ya[serie]]           # misma serie, sin ID: es el mismo equipo
        claves.update(unidades)
        ok.append({**f, "serie": serie, "grado": norm_grado(g), "cantidad": cant, "claves": unidades, "id": idc, "origen_tipo": og, "unidad": un, "origen_folio": txt(f.get("origen_folio"))[:80]})
    # una tarima no mezcla sociedades: todas sus filas llevan la misma unidad de negocio
    por_tarima = {}
    for f in ok:
        if txt(f.get("tarima")) and f["unidad"]:
            por_tarima.setdefault(txt(f["tarima"]).upper(), {}).setdefault(f["unidad"], []).append(f)
    for tar, unidades_t in por_tarima.items():
        if len(unidades_t) > 1:
            for filas_u in unidades_t.values():
                for f in filas_u:
                    errores.append({"fila": f["_fila"], "motivo": f"La tarima {txt(f['tarima'])} mezcla sociedades ({', '.join(sorted(unidades_t))}); una tarima solo puede llevar productos de una sociedad"})
    if errores:
        ok = [f for f in ok if not any(e["fila"] == f["_fila"] for e in errores)]
        errores.sort(key=lambda e: e["fila"])
    return ok, errores


async def _validar_ubicaciones(db, u, ok, errores):
    """La ubicacion es opcional. Si viene: debe existir en el plano del usuario y ser la misma para toda la tarima.
    Se guarda el codigo oficial (no como lo escribieron)."""
    if not any(txt(f.get("ubicacion")) for f in ok):
        return ok, errores
    norm = lambda s: re.sub(r"[^A-Z0-9]", "", txt(s).upper())
    mapa = {norm(x.codigo): txt(x.codigo) for x in await ubs_visibles(db, u)}
    por_tarima, buenas = {}, []
    for f in ok:
        c = txt(f.get("ubicacion"))
        if not c:
            buenas.append(f); continue
        oficial = mapa.get(norm(c))
        if not oficial:
            errores.append({"fila": f["_fila"], "motivo": f"La ubicacion {c} no existe en tus almacenes (revisa el codigo del rack)"}); continue
        tar = txt(f.get("tarima"))
        if tar:
            previa = por_tarima.setdefault(tar, oficial)
            if previa != oficial:
                errores.append({"fila": f["_fila"], "motivo": f"La tarima {tar} trae dos ubicaciones ({previa} y {oficial}): una tarima va en una sola ubicacion"}); continue
        buenas.append({**f, "ubicacion": oficial})
    errores.sort(key=lambda e: e["fila"])
    return buenas, errores


@router.post("/envios/importar")
async def importar(archivo: UploadFile = File(...), confirmar: bool = False, entrega: str = "", nota: str = "",
                   db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Sin confirmar: solo valida y muestra la vista previa. Con confirmar=true crea el envio y sus equipos 'por recibir'. Lo hace Servicio y Garantia."""
    exige_sy(u)
    crudo = await archivo.read()
    if len(crudo) > 8 * 1024 * 1024:
        raise HTTPException(413, "El archivo pesa mas de 8 MB")
    filas, faltan = _filas_archivo(archivo.filename, crudo)
    if faltan:
        raise HTTPException(422, "Al archivo le faltan columnas obligatorias: " + ", ".join(faltan) + ". Descarga la plantilla actualizada.")
    if not filas:
        raise HTTPException(422, "El archivo no trae equipos")
    if len(filas) > MAX_FILAS:
        raise HTTPException(422, f"El archivo trae {len(filas)} filas; el maximo por envio es {MAX_FILAS}")
    existentes, series = await _existentes(db)
    ok, errores = _validar(filas, series)
    ok, errores = await _validar_ubicaciones(db, u, ok, errores)
    total = sum(f["cantidad"] for f in ok)
    estados = [existentes[k].estado if k in existentes else "nuevo" for f in ok for k in f["claves"]]
    nuevos_n = estados.count("nuevo")
    actualiza_n = sum(1 for x in estados if x in ("por_recibir", "faltante"))
    omitidos_n = len(estados) - nuevos_n - actualiza_n
    tarimas = {txt(f.get("tarima")) for f in ok if txt(f.get("tarima"))}
    vista = {"filas": len(filas), "equipos": total, "tarimas": len(tarimas), "sueltos": sum(f["cantidad"] for f in ok if not txt(f.get("tarima"))),
             "nuevos": nuevos_n, "actualizados": actualiza_n, "ya_recibidos": omitidos_n,
             "errores": errores[:100], "total_errores": len(errores), "sin_columna": faltan,
             "muestra": [{k: f.get(k, "") for k in ("tarima", "modelo", "descripcion", "grado", "origen_tipo", "origen_folio", "unidad")} | {"cantidad": f["cantidad"], "clave": f["claves"][0], "accion": "nuevo" if f["claves"][0] not in existentes else "actualizar" if existentes[f["claves"][0]].estado in ("por_recibir", "faltante") else "ya recibido"} for f in ok[:8]]}
    if not confirmar:
        return {"confirmado": False, **vista}
    if errores:
        raise HTTPException(422, f"Hay {len(errores)} fila(s) con error. Corrigelas en el Excel y vuelve a cargarlo.")
    if not ok:
        raise HTTPException(422, "No hay equipos validos para importar")
    env = RehabEnvio(archivo=txt(archivo.filename)[:200], entrega=txt(entrega)[:120], nota=txt(nota)[:300], creado_por=u["email"], creado_en=ahora())
    if nuevos_n:
        db.add(env); await db.flush()
        env.folio = f"ENV-{env.id:04d}"
    folios = await _folios_envio(db)
    nuevos, cambiados = [], []
    for f in ok:
        tar = txt(f.get("tarima"))
        for k in f["claves"]:
            e = existentes.get(k)
            if e is None:
                e = RehabEquipo(envio_id=env.id, origen="relacion", bulto="tarima" if tar else "suelto", tarima=f"{env.folio}/{tar}" if tar else "", tarima_nombre=tar[:40], id_carga=k,
                                modelo=txt(f.get("modelo"))[:80], descripcion=txt(f.get("descripcion"))[:250], serie=f["serie"][:80], referencia=txt(f.get("origen_folio"))[:80],
                                grado_servicio=f["grado"], obs_servicio=txt(f.get("observaciones")), ubicacion_prevista=txt(f.get("ubicacion"))[:60], estado="por_recibir", entrega=env.entrega,
                                origen_tipo=f["origen_tipo"], origen_folio=f["origen_folio"], unidad_negocio=f["unidad"], creado_por=u["email"], creado_en=ahora())
                db.add(e); nuevos.append(e)
            elif e.estado in ("por_recibir", "faltante"):
                pref = folios.get(e.envio_id) or ""
                e.id_carga = k
                e.bulto, e.tarima, e.tarima_nombre = ("tarima" if tar else "suelto"), (f"{pref}/{tar}" if tar else ""), tar[:40]
                e.modelo, e.descripcion, e.serie = txt(f.get("modelo"))[:80], txt(f.get("descripcion"))[:250], f["serie"][:80]
                e.referencia, e.grado_servicio, e.obs_servicio = txt(f.get("origen_folio"))[:80], f["grado"], txt(f.get("observaciones"))
                e.ubicacion_prevista = txt(f.get("ubicacion"))[:60]
                e.origen_tipo, e.origen_folio = f["origen_tipo"], f["origen_folio"]
                if f["unidad"]:
                    e.unidad_negocio = f["unidad"]
                cambiados.append(e)
            # un equipo ya recibido/ubicado no se toca: lo fisico manda sobre el Excel
    await db.flush()
    for e in nuevos:
        e.folio = f"REH-{e.id:06d}"
        db.add(RehabHistorial(equipo_id=e.id, fecha=ahora(), usuario=u["email"], accion="PRECARGA", detalle=f"{env.folio} {txt(e.tarima_nombre) or 'suelto'}"))
    for e in cambiados:
        _hist(db, e, u, "RECARGA", f"Actualizado desde {archivo.filename}")
    await log(db, u["email"], "REHAB_IMPORTA", f"{env.folio if nuevos else '-'}: {len(nuevos)} nuevos, {len(cambiados)} actualizados de {archivo.filename}")
    await db.commit()
    return {"confirmado": True, "folio": env.folio if nuevos else "", "id": env.id if nuevos else None, **vista}


# ───────────────────────── serializacion ─────────────────────────
def _ser(e, en_envio=None):
    return {"id": e.id, "folio": txt(e.folio), "id_carga": txt(e.id_carga), "envio": en_envio, "origen": txt(e.origen), "bulto": txt(e.bulto), "tarima": txt(e.tarima), "tarima_nombre": txt(e.tarima_nombre),
            "modelo": txt(e.modelo), "descripcion": txt(e.descripcion), "serie": txt(e.serie), "referencia": txt(e.referencia),
            "grado_servicio": txt(e.grado_servicio), "grado": txt(e.grado), "condicion": txt(e.condicion), "obs_servicio": txt(e.obs_servicio),
            "estado": txt(e.estado), "ubicacion": txt(e.ubicacion), "ubicacion_prevista": txt(e.ubicacion_prevista), "sugerida": txt(e.sugerida), "motivo": txt(e.motivo), "entrega": txt(e.entrega),
            "recibido_por": txt(e.recibido_por), "recibido_en": iso(e.recibido_en), "creado_en": iso(e.creado_en),
            "fecha_carga": iso(e.creado_en), "origen_tipo": txt(e.origen_tipo), "origen_tipo_txt": ORIGENES.get(txt(e.origen_tipo), ""), "origen_folio": txt(e.origen_folio), "unidad_negocio": txt(e.unidad_negocio), "validacion": txt(e.validacion), "validado_por": txt(e.validado_por), "validado_en": iso(e.validado_en), "validacion_nota": txt(e.validacion_nota), "salida_doc_id": txt(e.salida_doc_id), "salida_tipo": txt(e.salida_tipo), "salida_motivo": txt(e.salida_motivo), "salida_ref": txt(e.salida_ref), "salida_en": iso(e.salida_en), "migrado_odoo": bool(e.migrado_odoo)}


async def _folios_envio(db):
    return {i: f for i, f in (await db.execute(select(RehabEnvio.id, RehabEnvio.folio))).all()}


def _hist(db, e, u, accion, detalle=""):
    db.add(RehabHistorial(equipo_id=e.id, fecha=ahora(), usuario=u["email"], accion=accion, detalle=txt(detalle)[:400]))


# ───────────────────────── envios ─────────────────────────
@router.get("/envios")
async def envios(db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    por = defaultdict(lambda: defaultdict(int))
    for env_id, est, n in (await db.execute(select(RehabEquipo.envio_id, RehabEquipo.estado, func.count()).group_by(RehabEquipo.envio_id, RehabEquipo.estado))).all():
        por[env_id][est] += n
    out = []
    for r in (await db.execute(select(RehabEnvio).order_by(RehabEnvio.id.desc()).limit(100))).scalars():
        c = por[r.id]
        tot = sum(c.values())
        out.append({"id": r.id, "folio": r.folio, "archivo": txt(r.archivo), "entrega": txt(r.entrega), "nota": txt(r.nota), "creado_por": txt(r.creado_por), "creado_en": iso(r.creado_en),
                    "total": tot, "por_recibir": c["por_recibir"], "ubicados": c["ubicado"], "faltantes": c["faltante"], "salidos": c["salido"],
                    "abierto": (c["por_recibir"] + c["faltante"]) > 0})
    return {"envios": out}


@router.get("/envios/{eid}")
async def envio(eid: int, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    env = await db.get(RehabEnvio, eid)
    if not env:
        raise HTTPException(404, "Envio no encontrado")
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.envio_id == eid).order_by(RehabEquipo.id))).scalars().all()
    tar = {}
    for e in eqs:
        k = txt(e.tarima) or f"suelto-{e.id}"
        t = tar.setdefault(k, {"tarima": txt(e.tarima), "nombre": txt(e.tarima_nombre) or "Suelto", "bulto": txt(e.bulto), "equipos": []})
        t["equipos"].append(_ser(e, env.folio))
    lista = list(tar.values())
    for t in lista:
        est = {x["estado"] for x in t["equipos"]}
        t["pendiente"] = bool(est & {"por_recibir", "faltante"})
        t["ubicacion"] = next((x["ubicacion"] for x in t["equipos"] if x["ubicacion"]), "")
    return {"envio": {"id": env.id, "folio": env.folio, "archivo": txt(env.archivo), "entrega": txt(env.entrega), "creado_en": iso(env.creado_en)}, "tarimas": lista}


# ───────────────────────── sugerencia de ubicacion ─────────────────────────
async def sugerir_ubicacion(db, u, grado, esp=1, maximo=8, quitar=(), completo=False):
    """Mejores ubicaciones para un equipo/tarima de `grado`: zona del grado, espacio libre (Odoo + rehabilitados),
    sin mezclar grados en una ubicacion, cerca de equipos del mismo grado."""
    zonas = ZONAS_GRADO.get(grado) or ()
    cfg = await cargar_cfg(db)
    ubs = await ubs_visibles(db, u)
    odoo = await ocupadas_por_ubicacion(db, con_rehab=False)
    reh = await ocupacion_rehab(db)
    mismo_rack = {(txt(x.bodega), txt(x.rack)) for x in ubs if grado and grado in reh.get(txt(x.codigo), {}).get("grados", set())}
    opciones, descartadas = [], defaultdict(int)
    for x in ubs:
        if not txt(x.bodega) or (txt(x.tipo) and txt(x.tipo) != "rack"):
            continue
        cod, b, r, n, z = txt(x.codigo), txt(x.bodega), txt(x.rack), txt(x.nivel), txt(x.zona).upper()
        if cod in quitar:
            continue
        o = reh.get(cod, {"esp": 0, "grados": set(), "n": 0})
        v = resolver_nivel(cfg, b, r, n)
        cap = capacidad(x, v)
        libres = cap - odoo.get(cod, 0) - o["esp"]
        if libres < esp:
            descartadas["sin espacio"] += 1; continue
        if o["grados"] and grado not in o["grados"]:
            descartadas["otro grado en la ubicacion"] += 1; continue
        razones, pts = [], 0
        if grado == "D" and AREA_D:
            if any(cod.upper().startswith(p) for p in AREA_D):
                pts += 120; razones.append("Area de no venta")
            else:
                descartadas["fuera del area de no venta"] += 1; continue
        elif zonas and z == zonas[0]:
            pts += 100; razones.append(f"Zona {z}")
        elif zonas and z in zonas:
            pts += 60; razones.append(f"Zona {z} (alternativa para el grado {grado})")
        else:
            pts += 10; razones.append(f"Zona {z or 'sin zona'} (no es la del grado {grado})")
        if grado in o["grados"]:
            pts += 20; razones.append(f"Ya hay equipos grado {grado} aqui")
        elif (b, r) in mismo_rack:
            pts += 8; razones.append(f"Mismo rack que otros {grado}")
        if odoo.get(cod, 0):
            pts -= 5; razones.append("Comparte con mercancia de Odoo")
        if grado in ("AA", "A") and n in ("1", "2"):
            pts += 5; razones.append(f"Nivel {n}, facil acceso")
        if libres < cap:
            pts += 4; razones.append("Completa una ubicacion usada")
        opciones.append({"codigo": cod, "bodega": b, "rack": r, "lado": txt(x.lado), "tramo": txt(x.tramo), "nivel": n, "zona": z, "libres": libres,
                         "razones": razones, "puntaje": pts, "_r": _rack_num(r)})
    opciones.sort(key=lambda o: (-o["puntaje"], o["_r"], o["codigo"]))
    for o in opciones:
        o.pop("_r")
    avisos = []
    if grado == "D" and not AREA_D:
        avisos.append("Los D van a un area de no venta. Define la variable REHAB_AREA_D (prefijos de ubicaciones) para sugerirla; por ahora se sugiere zona BRONCE: confirma con el supervisor")
    return {"grado": grado, "espacios": esp, "avisos": avisos, "opciones": opciones if completo else opciones[:max(1, min(maximo, 20))], "candidatas": len(opciones), "descartadas": dict(descartadas)}


@router.get("/sugerir")
async def sugerir(grado: str, espacios_necesarios: int = 1, maximo: int = 8, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    g = norm_grado(grado)
    if not g:
        raise HTTPException(422, "Grado no valido: usa AA, A, B, C o D")
    return await sugerir_ubicacion(db, u, g, max(1, espacios_necesarios), maximo)


@router.get("/tarima")
async def tarima(envio_id: int, tarima: str = "", equipo_id: int = 0, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Equipos de una tarima (o de un suelto) pendientes de recibir, y la sugerencia para el grado mas bajo que traiga."""
    q = select(RehabEquipo).where(RehabEquipo.envio_id == envio_id)
    q = q.where(RehabEquipo.tarima == tarima) if tarima else q.where(RehabEquipo.id == equipo_id)
    eqs = (await db.execute(q.order_by(RehabEquipo.id))).scalars().all()
    if not eqs:
        raise HTTPException(404, "No encontre esa tarima")
    folios = await _folios_envio(db)
    pend = [e for e in eqs if e.estado in ("por_recibir", "faltante")]
    grado = peor_grado([e.grado or e.grado_servicio for e in pend]) or "B"
    esp = espacios({e.tarima for e in pend if e.tarima}, sum(1 for e in pend if not e.tarima)) or 1
    sug = await sugerir_ubicacion(db, u, grado, esp)
    return {"equipos": [_ser(e, folios.get(e.envio_id)) for e in eqs], "grado_sugerencia": grado, "sugerencia": sug,
            "avisos": (["La tarima trae grados distintos: la sugerencia usa el mas bajo"] if len({e.grado_servicio for e in pend if e.grado_servicio}) > 1 else [])}


# ───────────────────────── recibir y ubicar ─────────────────────────



async def _ubicacion_valida(db, u, escaneada):
    esc = re.sub(r"[^A-Z0-9]", "", txt(escaneada).upper())
    ub = next((x for x in await ubs_visibles(db, u) if re.sub(r"[^A-Z0-9]", "", txt(x.codigo).upper()) == esc), None) if esc else None
    if not ub:
        raise HTTPException(404, "No reconozco esa ubicacion en tus almacenes. Escanea la etiqueta del rack o pidele ayuda al supervisor")
    return ub


async def _colocar(db, u, equipos, ub, grado_ref, esp, motivo):
    """Valida espacio, mezcla de grados y motivo de desvio; devuelve la sugerida."""
    sug = await sugerir_ubicacion(db, u, grado_ref, esp, completo=True)
    sugerida = sug["opciones"][0]["codigo"] if sug["opciones"] else ""
    cod = txt(ub.codigo)
    if cod not in {o["codigo"] for o in sug["opciones"]}:
        reh = await ocupacion_rehab(db)
        o = reh.get(cod, {"esp": 0, "grados": set()})
        if o["grados"] and grado_ref not in o["grados"]:
            raise HTTPException(409, f"Esa ubicacion ya tiene equipos grado {', '.join(sorted(o['grados']))}: no se mezclan grados")
        if not ACEPTA_EXCESO:
            raise HTTPException(409, "Esa ubicacion no tiene espacio libre para este grado")
        if grado_ref == "D" and AREA_D and not any(cod.upper().startswith(p) for p in AREA_D):
            raise HTTPException(409, "Los equipos grado D deben ir al area de no venta")
        # temporal: se acepta mas de lo que cabe; no se exige motivo y queda en bitacora
        await log(db, u["email"], "REHAB_EXCESO", f"{cod}: se ubican {esp} espacio(s) sin espacio libre (aceptado temporalmente)")
        return sugerida
    if cod != sugerida and len(txt(motivo)) < 3:
        raise HTTPException(409, "Es otra ubicacion distinta a la sugerida: indica el motivo (ocupada, danada, indicacion del jefe de almacen)")
    return sugerida


@router.post("/recibir")
async def recibir(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Confirma la llegada de los equipos de una tarima (o sueltos) de un envio, fija su grado final y los ubica.
    body: {equipos:[{id, llego, grado, condicion?}], escaneada, motivo}. Los que no llegaron quedan 'faltante'. Lo hace el jefe de almacen."""
    exige_almacen(u)
    items = body.get("equipos") or []
    ids = [int(i.get("id")) for i in items if i.get("id")]
    if not ids:
        raise HTTPException(422, "No hay equipos que recibir")
    eqs = {e.id: e for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.id.in_(ids)))).scalars()}
    llegan, faltan = [], []
    for i in items:
        e = eqs.get(int(i.get("id") or 0))
        if not e:
            raise HTTPException(404, "Uno de los equipos no existe")
        if e.estado not in ("por_recibir", "faltante"):
            raise HTTPException(409, f"{e.folio} ya esta {e.estado}")
        if i.get("llego"):
            g = norm_grado(i.get("grado"))
            if not g:
                raise HTTPException(422, f"{e.folio}: indica el grado (AA, A, B, C o D)")
            llegan.append((e, g, txt(i.get("condicion"))))
        else:
            faltan.append(e)
    for e in faltan:
        e.estado = "faltante"; _hist(db, e, u, "FALTANTE", "No llego con la tarima")
    if not llegan:
        await db.commit()
        return {"recibidos": 0, "faltantes": len(faltan)}
    if EVIDENCIA_OBLIGATORIA:
        tars = {e.tarima for e, _, _ in llegan if e.tarima}
        con_foto = {t for (t,) in (await db.execute(select(RehabFoto.tarima).where(RehabFoto.tarima.in_(tars)).distinct())).all()} if tars else set()
        sueltos = [e for e, _, _ in llegan if not e.tarima]
        con_foto_eq = {i for (i,) in (await db.execute(select(RehabFoto.equipo_id).where(RehabFoto.equipo_id.in_([e.id for e in sueltos])).distinct())).all()} if sueltos else set()
        sin = [t.split("/", 1)[-1] for t in sorted(tars - con_foto)] + [e.folio for e in sueltos if e.id not in con_foto_eq]
        if sin:
            raise HTTPException(422, "Falta la foto de evidencia de: " + ", ".join(sin) + ". Toma al menos una foto antes de aceptar.")
    prev = {txt(e.ubicacion_prevista) for e, _, _ in llegan if txt(e.ubicacion_prevista)}
    escaneada = body.get("escaneada") or (next(iter(prev)) if len(prev) == 1 else "")
    ub = await _ubicacion_valida(db, u, escaneada)
    grado_ref = peor_grado([g for _, g, _ in llegan])
    esp = espacios({e.tarima for e, _, _ in llegan if e.tarima}, sum(1 for e, _, _ in llegan if not e.tarima)) or 1
    sugerida = await _colocar(db, u, llegan, ub, grado_ref, esp, body.get("motivo"))
    for e, g, cond in llegan:
        if txt(e.grado_servicio) and e.grado_servicio != g:
            _hist(db, e, u, "GRADO", f"Servicio propuso {e.grado_servicio}, almacen confirma {g}")
        e.grado, e.condicion, e.estado, e.ubicacion, e.sugerida = g, cond, "ubicado", txt(ub.codigo), sugerida
        e.motivo = txt(body.get("motivo")) if txt(ub.codigo) != sugerida else ""
        e.recibido_por, e.recibido_en = u["email"], ahora()
        e.validacion, e.validado_por, e.validado_en, e.validacion_nota = "pendiente", "", None, ""
        _hist(db, e, u, "UBICADO", f"{ub.codigo} (sugerida {sugerida}) grado {g}")
    await log(db, u["email"], "REHAB_RECIBE", f"{len(llegan)} equipos -> {ub.codigo} grado {grado_ref}")
    await db.commit()
    return {"recibidos": len(llegan), "faltantes": len(faltan), "ubicacion": txt(ub.codigo), "sugerida": sugerida, "coincide": txt(ub.codigo) == sugerida}


@router.post("/equipos")
async def alta_manual(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Alta directa en almacen (equipo suelto, sin relacion, o sobrante de un envio). body: {bulto, tarima, envio_id?, entrega, escaneada, motivo,
    equipos:[{modelo, descripcion, serie, referencia, grado, condicion, cantidad}], origen_tipo, origen_folio, unidad_negocio}"""
    exige_almacen(u)
    og, un, fo = norm_origen(body.get("origen_tipo")), norm_unidad(body.get("unidad_negocio")), txt(body.get("origen_folio"))[:80]
    og = og or ""
    if not un:
        raise HTTPException(422, "Indica la unidad de negocio (sociedad) duena del equipo")
    items = body.get("equipos") or []
    if not items:
        raise HTTPException(422, "Agrega al menos un equipo")
    bulto = "tarima" if txt(body.get("bulto")) == "tarima" else "suelto"
    ya = (await _existentes(db))[1]
    nuevos, series = [], set()
    for i in items:
        g = norm_grado(i.get("grado"))
        if not g:
            raise HTTPException(422, "Indica el grado de cada equipo (AA, A, B, C o D)")
        if not (txt(i.get("modelo")) or txt(i.get("descripcion"))):
            raise HTTPException(422, "Cada equipo necesita modelo o descripcion")
        serie = txt(i.get("serie")).upper()
        if serie and (serie in ya or serie in series):
            raise HTTPException(409, f"La serie {serie} ya esta registrada")
        series.add(serie)
        cant = max(1, min(int(i.get("cantidad") or 1), 200)) if not serie else 1
        nuevos += [(i, g, serie)] * cant
    envio_id = int(body["envio_id"]) if body.get("envio_id") else None
    env = await db.get(RehabEnvio, envio_id) if envio_id else None
    if envio_id and not env:
        raise HTTPException(404, "Envio no encontrado")
    ub = await _ubicacion_valida(db, u, body.get("escaneada"))
    grado_ref = peor_grado([g for _, g, _ in nuevos])
    esp = (1 if bulto == "tarima" else espacios(set(), len(nuevos))) or 1
    sugerida = await _colocar(db, u, nuevos, ub, grado_ref, esp, body.get("motivo"))
    etiqueta = txt(body.get("tarima"))[:40]
    base = (env.folio if env else "MAN") + "/" + (etiqueta or ahora().strftime("%d%H%M%S"))
    creados = []
    for i, g, serie in nuevos:
        e = RehabEquipo(envio_id=envio_id, origen="sobrante" if env else "manual", bulto=bulto, tarima=base if bulto == "tarima" else "", tarima_nombre=etiqueta,
                        modelo=txt(i.get("modelo"))[:80], descripcion=txt(i.get("descripcion"))[:250], serie=serie[:80], referencia=txt(i.get("referencia"))[:80],
                        grado=g, condicion=txt(i.get("condicion")), estado="ubicado", ubicacion=txt(ub.codigo), sugerida=sugerida,
                        motivo=txt(body.get("motivo")) if txt(ub.codigo) != sugerida else "", entrega=txt(body.get("entrega"))[:120],
                        origen_tipo=og, origen_folio=fo, unidad_negocio=un, validacion="pendiente",
                        recibido_por=u["email"], recibido_en=ahora(), creado_por=u["email"], creado_en=ahora())
        db.add(e); creados.append(e)
    await db.flush()
    for e in creados:
        e.folio = f"REH-{e.id:06d}"
        _hist(db, e, u, "ALTA", f"{'Sobrante de ' + env.folio if env else 'Alta manual'}; {ub.codigo} grado {e.grado}")
    await log(db, u["email"], "REHAB_ALTA", f"{len(creados)} equipos -> {ub.codigo}")
    await db.commit()
    return {"creados": len(creados), "folios": [e.folio for e in creados], "ubicacion": txt(ub.codigo), "sugerida": sugerida, "coincide": txt(ub.codigo) == sugerida}


# ───────────────────────── inventario ─────────────────────────
def _bitacora_filtros(accion, usuario, q, desde, hasta):
    """Condiciones comunes (fecha, usuario, accion, texto) para el historial por equipo y el log general."""
    return {"accion": txt(accion).upper(), "usuario": txt(usuario).lower(), "q": txt(q), "desde": txt(desde), "hasta": txt(hasta)}


async def _bitacora(db, u, accion="", usuario="", q="", desde="", hasta="", limite=500):
    from datetime import datetime, timedelta
    from models.models import InvLog
    f = _bitacora_filtros(accion, usuario, q, desde, hasta)
    lim = max(1, min(int(limite), 2000))
    def _fecha(v, fin=False):
        try:
            d = datetime.strptime(v[:10], "%Y-%m-%d")
        except ValueError:
            return None
        return d + timedelta(days=1) if fin else d
    d0, d1 = _fecha(f["desde"]), _fecha(f["hasta"], True)
    st = select(RehabHistorial, RehabEquipo.folio, RehabEquipo.modelo, RehabEquipo.tarima_nombre, RehabEquipo.unidad_negocio).join(RehabEquipo, RehabEquipo.id == RehabHistorial.equipo_id)
    if f["accion"]:
        st = st.where(RehabHistorial.accion == f["accion"])
    if f["usuario"]:
        st = st.where(func.lower(RehabHistorial.usuario).like(f"%{f['usuario']}%"))
    if f["q"]:
        t = f"%{f['q']}%"
        st = st.where(RehabHistorial.detalle.ilike(t) | RehabEquipo.folio.ilike(t) | RehabEquipo.modelo.ilike(t) | RehabEquipo.tarima_nombre.ilike(t))
    if d0:
        st = st.where(RehabHistorial.fecha >= d0)
    if d1:
        st = st.where(RehabHistorial.fecha < d1)
    out = [{"fecha": iso(h.fecha), "usuario": txt(h.usuario), "accion": txt(h.accion), "detalle": txt(h.detalle), "equipo": txt(fo), "modelo": txt(mo), "tarima": txt(ta), "sociedad": txt(so)}
           for h, fo, mo, ta, so in (await db.execute(st.order_by(RehabHistorial.fecha.desc(), RehabHistorial.id.desc()).limit(lim))).all()]
    # movimientos que no son de un equipo: precios, cargas de archivo, fotos
    g = select(InvLog).where(InvLog.accion.in_(("REHAB_PRECIOS", "REHAB_IMPORTA", "REHAB_FOTO")))
    if f["accion"]:
        g = g.where(InvLog.accion == "REHAB_" + f["accion"].replace("REHAB_", ""))
    if f["usuario"]:
        g = g.where(func.lower(InvLog.usuario).like(f"%{f['usuario']}%"))
    if f["q"]:
        g = g.where(InvLog.detalle.ilike(f"%{f['q']}%"))
    if d0:
        g = g.where(InvLog.fecha >= d0)
    if d1:
        g = g.where(InvLog.fecha < d1)
    for x in (await db.execute(g.order_by(InvLog.fecha.desc()).limit(lim))).scalars().all():
        out.append({"fecha": iso(x.fecha), "usuario": txt(x.usuario), "accion": txt(x.accion).replace("REHAB_", ""), "detalle": txt(x.detalle), "equipo": "", "modelo": "", "tarima": "", "sociedad": ""})
    out.sort(key=lambda r: r["fecha"], reverse=True)
    return out[:lim]


def _exige_bitacora(u):
    if u["rol"] not in ("admin", "gerente_comercial", "auditor"):
        raise HTTPException(403, "La bitacora la consultan el administrador, el gerente comercial y auditoria")


@router.get("/bitacora")
async def bitacora(accion: str = "", usuario: str = "", q: str = "", desde: str = "", hasta: str = "", limite: int = 500, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Registro de todo lo que pasa en el modulo: quien, cuando, que y sobre que equipo."""
    _exige_bitacora(u)
    return {"registros": await _bitacora(db, u, accion, usuario, q, desde, hasta, limite)}


@router.get("/bitacora/exportar")
async def bitacora_exportar(accion: str = "", usuario: str = "", q: str = "", desde: str = "", hasta: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    _exige_bitacora(u)
    filas = [["fecha", "usuario", "accion", "equipo", "modelo", "tarima", "sociedad", "detalle"]]
    for r in await _bitacora(db, u, accion, usuario, q, desde, hasta, 2000):
        filas.append([r["fecha"], r["usuario"], r["accion"], r["equipo"], r["modelo"], r["tarima"], r["sociedad"], r["detalle"]])
    return archivo_csv("bitacora_rehabilitados.csv", filas)


@router.get("/equipos")
async def equipos(estado: str = "", grado: str = "", bodega: str = "", q: str = "", limite: int = 400, sin_sociedad: bool = False, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    stmt = select(RehabEquipo)
    if estado:
        stmt = stmt.where(RehabEquipo.estado == estado)
    else:
        stmt = stmt.where(RehabEquipo.estado != "salido")
    if norm_grado(grado):
        stmt = stmt.where(RehabEquipo.grado == norm_grado(grado))
    if sin_sociedad:
        stmt = stmt.where(func.coalesce(RehabEquipo.unidad_negocio, "") == "")
    if txt(q):
        t = f"%{txt(q)}%"
        stmt = stmt.where(RehabEquipo.modelo.ilike(t) | RehabEquipo.serie.ilike(t) | RehabEquipo.folio.ilike(t) | RehabEquipo.descripcion.ilike(t) | RehabEquipo.ubicacion.ilike(t) | RehabEquipo.referencia.ilike(t))
    filas = (await db.execute(stmt.order_by(RehabEquipo.id.desc()).limit(max(1, min(limite, 1000))))).scalars().all()
    bod = {txt(x.codigo): txt(x.bodega) for x in await ubs_visibles(db, u)}
    folios = await _folios_envio(db)
    out = []
    for e in filas:
        if bodega and bod.get(txt(e.ubicacion)) != bodega:
            continue
        d = _ser(e, folios.get(e.envio_id)); d["bodega"] = bod.get(txt(e.ubicacion), "")
        d["dias"] = (ahora() - e.recibido_en).days if e.recibido_en and e.estado == "ubicado" else None
        out.append(d)
    return {"equipos": out}


@router.get("/resumen")
async def resumen(db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.estado != "salido"))).scalars().all()
    bod = {txt(x.codigo): txt(x.bodega) for x in await ubs_visibles(db, u)}
    por_grado, por_bodega = defaultdict(int), defaultdict(int)
    ub = [e for e in eqs if e.estado == "ubicado"]
    for e in ub:
        por_grado[e.grado or "?"] += 1
        por_bodega[bod.get(txt(e.ubicacion), "Sin mapa")] += 1
    dias = [(ahora() - e.recibido_en).days for e in ub if e.recibido_en]
    viejos = sorted([e for e in ub if e.recibido_en], key=lambda e: e.recibido_en)[:5]
    dif = [e for e in ub if e.sugerida and e.ubicacion != e.sugerida]
    return {"ubicados": len(ub), "por_recibir": sum(1 for e in eqs if e.estado == "por_recibir"), "faltantes": sum(1 for e in eqs if e.estado == "faltante"),
            "por_grado": {g: por_grado.get(g, 0) for g in GRADOS} | ({"?": por_grado["?"]} if por_grado.get("?") else {}), "por_bodega": dict(por_bodega),
            "dias_promedio": round(sum(dias) / len(dias), 1) if dias else None,
            "mas_antiguos": [{"folio": e.folio, "modelo": e.modelo, "grado": e.grado, "dias": (ahora() - e.recibido_en).days, "ubicacion": e.ubicacion} for e in viejos],
            "sin_sociedad": sum(1 for e in eqs if not txt(e.unidad_negocio)), "por_validar": sum(1 for e in ub if txt(e.validacion) == "pendiente"), "con_diferencia": sum(1 for e in ub if txt(e.validacion) == "diferencia"), "distinta_a_sugerida": len(dif), "mas_de_30_dias": sum(1 for d in dias if d > 30)}


@router.get("/equipos/{eid}/historial")
async def historial(eid: int, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    e = await db.get(RehabEquipo, eid)
    if not e:
        raise HTTPException(404, "Equipo no encontrado")
    h = (await db.execute(select(RehabHistorial).where(RehabHistorial.equipo_id == eid).order_by(RehabHistorial.id.desc()))).scalars().all()
    return {"equipo": _ser(e), "historial": [{"fecha": iso(x.fecha), "usuario": txt(x.usuario), "accion": txt(x.accion), "detalle": txt(x.detalle)} for x in h]}


# ───────────────────────── supervisor: grado, ubicacion, salida ─────────────────────────
async def _eq(db, eid):
    e = await db.get(RehabEquipo, eid)
    if not e:
        raise HTTPException(404, "Equipo no encontrado")
    return e


@router.put("/equipos/{eid}/grado")
async def cambiar_grado(eid: int, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    exige_almacen(u)
    e = await _eq(db, eid)
    g, motivo = norm_grado(body.get("grado")), txt(body.get("motivo"))
    if not g:
        raise HTTPException(422, "Grado no valido: usa AA, A, B, C o D")
    if len(motivo) < 3:
        raise HTTPException(422, "Indica el motivo del cambio de grado")
    if g == e.grado:
        raise HTTPException(409, "Ya tiene ese grado")
    if e.estado == "ubicado":
        otros = (await db.execute(select(RehabEquipo).where(RehabEquipo.ubicacion == e.ubicacion, RehabEquipo.estado == "ubicado", RehabEquipo.id != e.id, RehabEquipo.grado != g))).scalars().all()
        if otros:
            raise HTTPException(409, f"En {e.ubicacion} hay equipos de otro grado: reubica primero (no se mezclan grados)")
    ant = e.grado
    e.grado = g
    if txt(body.get("condicion")):
        e.condicion = txt(body["condicion"])
    _hist(db, e, u, "GRADO", f"{ant or '-'} -> {g}: {motivo}")
    _reabrir_validacion(db, e, u)
    await log(db, u["email"], "REHAB_GRADO", f"{e.folio} {ant}->{g}")
    await db.commit()
    return _ser(e)


@router.put("/equipos/{eid}/ubicacion")
async def reubicar(eid: int, body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    exige_almacen(u)
    e = await _eq(db, eid)
    if e.estado != "ubicado":
        raise HTTPException(409, "Solo se reubica un equipo ya ubicado")
    motivo = txt(body.get("motivo"))
    if len(motivo) < 3:
        raise HTTPException(422, "Indica el motivo del cambio de ubicacion")
    ub = await _ubicacion_valida(db, u, body.get("escaneada"))
    if txt(ub.codigo) == e.ubicacion:
        raise HTTPException(409, "Ya esta en esa ubicacion")
    opciones = {o["codigo"] for o in (await sugerir_ubicacion(db, u, e.grado, 1, completo=True))["opciones"]}
    if txt(ub.codigo) not in opciones:
        raise HTTPException(409, "Esa ubicacion no tiene espacio o ya tiene otro grado")
    ant = e.ubicacion
    e.ubicacion = txt(ub.codigo)
    _hist(db, e, u, "REUBICA", f"{ant} -> {e.ubicacion}: {motivo}")
    _reabrir_validacion(db, e, u)
    await log(db, u["email"], "REHAB_REUBICA", f"{e.folio} {ant}->{e.ubicacion}")
    await db.commit()
    return _ser(e)


def _reabrir_validacion(db, e, u):
    """Si cambian grado o ubicacion despues de validar, auditoria debe volver a ser testigo."""
    if txt(e.validacion) in ("validado", "diferencia"):
        e.validacion, e.validado_por, e.validado_en = "pendiente", "", None
        _hist(db, e, u, "REVALIDAR", "Cambio posterior a la validacion: auditoria debe volver a validar")


DOC_TIPOS = {"factura": "Factura", "nota_venta": "Nota de venta"}
_MAGIC = ((b"%PDF", "application/pdf"), (b"\xff\xd8", "image/jpeg"), (b"\x89PNG", "image/png"))


def _mime_doc(datos):
    for m, t in _MAGIC:
        if datos[:len(m)] == m:
            return t
    return "image/webp" if datos[:4] == b"RIFF" and datos[8:12] == b"WEBP" else ""


async def _leer_doc(archivo, obligatorio):
    """Lee el respaldo (PDF o imagen, max 10 MB). Devuelve (bytes, mime) o (None, '') si es opcional y no vino."""
    datos = await archivo.read() if archivo is not None else b""
    if not datos:
        if obligatorio:
            raise HTTPException(422, "Adjunta la factura o nota de venta (PDF o foto)")
        return None, ""
    if len(datos) > 10 * 1024 * 1024:
        raise HTTPException(400, "El archivo pesa mas de 10 MB")
    mime = _mime_doc(datos)
    if not mime:
        raise HTTPException(400, "El respaldo debe ser PDF o imagen (JPG, PNG o WEBP)")
    return datos, mime


@router.post("/salida")
async def salida(ids: str = Form(...), motivo: str = Form(...), tipo_doc: str = Form(...), folio_doc: str = Form(...), archivo: UploadFile = File(...),
                 db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Da de baja uno o varios equipos con UN documento de respaldo (factura o nota de venta): folio + archivo obligatorios."""
    exige_almacen(u)
    try:
        idl = sorted({int(x) for x in re.split(r"[,\s]+", ids) if x})
    except ValueError:
        raise HTTPException(422, "Equipos no validos")
    if not idl or len(idl) > 200:
        raise HTTPException(422, "Elige entre 1 y 200 equipos")
    if tipo_doc not in DOC_TIPOS:
        raise HTTPException(422, "Indica si el respaldo es factura o nota de venta")
    folio_doc, motivo = txt(folio_doc), txt(motivo)
    if len(folio_doc) < 2:
        raise HTTPException(422, "Captura el folio de la factura o nota de venta")
    if len(motivo) < 3:
        raise HTTPException(422, "Indica el motivo de la salida (regreso a Servicio, baja, traslado)")
    if "venta" in motivo.lower():
        raise HTTPException(422, "Las ventas se registran en la pestana Venta (llevan precio, descuento y folio de factura)")
    datos, mime = await _leer_doc(archivo, obligatorio=True)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.id.in_(idl)))).scalars().all()
    if len(eqs) != len(idl):
        raise HTTPException(404, "Alguno de los equipos no existe")
    ya = [e.folio for e in eqs if e.estado == "salido"]
    if ya:
        raise HTTPException(409, "Ya tienen salida: " + ", ".join(ya))
    sin_val = [e.folio for e in eqs if not _libre(e)]
    if sin_val:
        raise HTTPException(409, "Aun no los valida auditoria (no se pueden vender): " + ", ".join(sin_val[:8]))
    doc = RehabDocumento(tipo=tipo_doc, folio=folio_doc[:80], nombre=txt(archivo.filename or "documento")[:150], mime=mime, tam=len(datos), subido_por=u["email"], contenido=datos)
    db.add(doc); await db.flush()
    for e in eqs:
        ant = e.ubicacion
        e.estado, e.salida_motivo, e.salida_ref, e.salida_por, e.salida_en = "salido", motivo[:200], folio_doc[:80], u["email"], ahora()
        e.salida_doc_id, e.salida_tipo = doc.id, tipo_doc
        _hist(db, e, u, "SALIDA", f"{motivo}; {DOC_TIPOS[tipo_doc]} {folio_doc}; estaba en {ant or '-'}")
    await log(db, u["email"], "REHAB_SALIDA", f"{len(eqs)} equipos; {DOC_TIPOS[tipo_doc]} {folio_doc}; {motivo}")
    await db.commit()
    return {"ok": True, "salidas": len(eqs), "documento": doc.id}


def _num(v, campo):
    try:
        return float(txt(v).replace(",", "").replace("$", "").replace("%", "") or 0)
    except ValueError:
        raise HTTPException(422, f"{campo} no es un numero valido")


async def _precios_lista(db):
    return {(txt(m), txt(g)): pr for m, g, pr in (await db.execute(select(RehabPrecio.modelo, RehabPrecio.grado, RehabPrecio.precio))).all() if pr is not None}


@router.put("/unidad")
async def asignar_unidad(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Asigna la sociedad (unidad de negocio) a equipos o a una tarima completa que se cargaron sin ella. body: {ids:[...], unidad}.
    Una tarima no mezcla sociedades: se asigna a todos sus equipos. Cambiar una sociedad ya asignada solo lo hace el administrador."""
    if u["rol"] not in ("admin", "sy"):
        raise HTTPException(403, "La sociedad de lo ya cargado la asigna Servicio y Garantia")
    un = norm_unidad(body.get("unidad"))
    if not un:
        raise HTTPException(422, "Elige la unidad de negocio: " + ", ".join(UNIDADES))
    try:
        idl = sorted({int(x) for x in (body.get("ids") or [])})
    except (TypeError, ValueError):
        raise HTTPException(422, "Equipos no validos")
    if not idl or len(idl) > 500:
        raise HTTPException(422, "Elige entre 1 y 500 equipos")
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.id.in_(idl)))).scalars().all()
    if len(eqs) != len(idl):
        raise HTTPException(404, "Alguno de los equipos no existe")
    tarimas = {txt(e.tarima) for e in eqs if e.tarima}
    if tarimas:                      # la sociedad aplica a toda la tarima
        eqs = list({e.id: e for e in eqs + (await db.execute(select(RehabEquipo).where(RehabEquipo.tarima.in_(tarimas)))).scalars().all()}.values())
    cambia = [e.folio for e in eqs if txt(e.unidad_negocio) and txt(e.unidad_negocio) != un]
    if cambia and u["rol"] != "admin":     # SY solo completa lo que falta; corregir una sociedad ya puesta es del administrador
        raise HTTPException(403, "Estos equipos ya tienen otra sociedad; solo el administrador la cambia: " + ", ".join(cambia[:6]))
    n = 0
    for e in eqs:
        if txt(e.unidad_negocio) != un:
            _hist(db, e, u, "SOCIEDAD", f"{txt(e.unidad_negocio) or 'sin asignar'} -> {un}")
            e.unidad_negocio = un; n += 1
    await log(db, u["email"], "REHAB_SOCIEDAD", f"{n} equipos -> {un}")
    await db.commit()
    return {"ok": True, "actualizados": n}


@router.get("/valor-tarimas")
async def valor_tarimas(db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Valor de cada tarima a precio de lista (suma de los precios de sus equipos en almacen); el descuento se simula en pantalla."""
    no_sy(u)
    precios = await _precios_lista(db)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado", func.coalesce(RehabEquipo.validacion, "").in_(("", "validado"))))).scalars().all()
    por = {}
    for e in eqs:
        t = por.setdefault(txt(e.tarima), {"tarima": txt(e.tarima), "equipos": 0, "valor": 0.0, "sin_precio": 0, "ubicaciones": set(), "grados": set(), "unidades": set()})
        t["equipos"] += 1
        pr = precios.get((txt(e.modelo), txt(e.grado)))
        if pr is None:
            t["sin_precio"] += 1
        else:
            t["valor"] += pr
        if e.ubicacion:
            t["ubicaciones"].add(e.ubicacion)
        t["grados"].add(txt(e.grado))
        if e.unidad_negocio:
            t["unidades"].add(txt(e.unidad_negocio))
    filas = [{**t, "valor": round(t["valor"], 2), "ubicaciones": sorted(t["ubicaciones"]), "grados": sorted(g for g in t["grados"] if g), "unidades": sorted(t["unidades"])} for t in por.values()]
    filas.sort(key=lambda t: (t["tarima"] == "", t["tarima"]))
    return {"filas": filas, "total": round(sum(t["valor"] for t in filas), 2)}


@router.get("/venta/disponibles")
async def venta_disponibles(db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Equipos que se pueden vender: en almacen y validados por auditoria, con su precio de lista."""
    exige_venta(u)
    precios = await _precios_lista(db)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado", func.coalesce(RehabEquipo.validacion, "").in_(("", "validado"))).order_by(RehabEquipo.tarima, RehabEquipo.modelo, RehabEquipo.id).limit(MAX_FILAS))).scalars().all()
    return {"equipos": [{"id": e.id, "folio": e.folio, "tarima": txt(e.tarima), "modelo": txt(e.modelo), "descripcion": txt(e.descripcion), "grado": txt(e.grado),
                         "ubicacion": txt(e.ubicacion), "unidad": txt(e.unidad_negocio), "precio_lista": precios.get((txt(e.modelo), txt(e.grado)))} for e in eqs]}


@router.post("/venta")
async def venta(ids: str = Form(...), descuento_pct: str = Form("0"), tipo_doc: str = Form(...), folio_doc: str = Form(...), cliente: str = Form(""),
                archivo: UploadFile | None = File(None), db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Vende equipos (sueltos o tarimas completas) a precio de lista o con % de descuento y los da de baja.
    El folio de la factura/nota es obligatorio; adjuntar el archivo es opcional."""
    exige_venta(u)
    try:
        idl = sorted({int(x) for x in re.split(r"[,\s]+", ids) if x})
    except ValueError:
        raise HTTPException(422, "Equipos no validos")
    if not idl or len(idl) > 500:
        raise HTTPException(422, "Elige entre 1 y 500 equipos")
    if tipo_doc not in DOC_TIPOS:
        raise HTTPException(422, "Indica si el respaldo es factura o nota de venta")
    folio_doc, cliente = txt(folio_doc), txt(cliente)[:120]
    if len(folio_doc) < 2:
        raise HTTPException(422, "Captura el folio de la factura o nota de venta")
    d = _num(descuento_pct, "El descuento")
    if d < 0 or d > 100:
        raise HTTPException(422, "El descuento debe estar entre 0 y 100 %")
    tope = await cfg_valor(db, "desc_max")
    if u["rol"] not in ("admin", "gerente_comercial") and d > tope:
        raise HTTPException(403, f"Los descuentos mayores a {tope:g} % los registra el gerente comercial")
    rep = (await db.execute(select(func.count()).select_from(RehabEquipo).where(RehabEquipo.salida_ref == folio_doc, RehabEquipo.salida_tipo == tipo_doc,
                                                                               RehabEquipo.estado == "salido", RehabEquipo.venta_precio.is_not(None)))).scalar()
    if rep:
        raise HTTPException(409, f"Ya hay una venta activa con el folio {folio_doc}. Revisa el folio; si fue un error, cancela esa venta primero")
    datos, mime = await _leer_doc(archivo, obligatorio=False)
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.id.in_(idl)).with_for_update())).scalars().all()
    if len(eqs) != len(idl):
        raise HTTPException(404, "Alguno de los equipos no existe")
    ya = [e.folio for e in eqs if e.estado == "salido"]
    if ya:
        raise HTTPException(409, "Ya tienen salida: " + ", ".join(ya))
    fuera = [e.folio for e in eqs if e.estado != "ubicado"]
    if fuera:
        raise HTTPException(409, "Solo se venden equipos ya recibidos y ubicados: " + ", ".join(fuera[:8]))
    ahora_ = ahora()
    apart = sorted({f"{txt(e.tarima_nombre) or e.folio} (apartada por {txt(e.apartado_por)} para {txt(e.apartado_cliente) or 'un cliente'}, hasta {e.apartado_hasta:%d/%m %H:%M})"
                    for e in eqs if e.apartado_hasta and e.apartado_hasta > ahora_ and txt(e.apartado_por) != u["email"] and u["rol"] not in ("admin", "gerente_comercial")})
    if apart:
        raise HTTPException(409, "Hay equipos apartados por otra persona: " + "; ".join(apart[:4]))
    sin_val = [e.folio for e in eqs if not _libre(e)]
    if sin_val:
        raise HTTPException(409, "Aun no los valida auditoria (no se pueden vender): " + ", ".join(sin_val[:8]))
    sin_soc = [e.folio for e in eqs if not txt(e.unidad_negocio)]
    if sin_soc:
        raise HTTPException(409, "Asigna la sociedad (unidad de negocio) antes de vender: " + ", ".join(sin_soc[:8]))
    soc = sorted({txt(e.unidad_negocio) for e in eqs if e.unidad_negocio})
    if len(soc) > 1:
        raise HTTPException(409, "Una factura o nota es de una sola sociedad; separa la venta por sociedad (" + ", ".join(soc) + ")")
    precios = await _precios_lista(db)
    sin_precio = sorted({f"{e.modelo or e.folio} ({e.grado})" for e in eqs if (txt(e.modelo), txt(e.grado)) not in precios})
    if sin_precio:
        raise HTTPException(409, "Comercial debe capturar el precio de lista de: " + ", ".join(sin_precio[:8]))
    doc = None
    if datos:
        doc = RehabDocumento(tipo=tipo_doc, folio=folio_doc[:80], nombre=txt(archivo.filename or "documento")[:150], mime=mime, tam=len(datos), subido_por=u["email"], contenido=datos)
        db.add(doc); await db.flush()
    total = 0.0
    for e in eqs:
        lista = precios[(txt(e.modelo), txt(e.grado))]
        final = round(lista * (1 - d / 100), 2)
        total += final
        ant = e.ubicacion
        e.estado, e.salida_motivo, e.salida_ref, e.salida_por, e.salida_en = "salido", "Venta", folio_doc[:80], u["email"], ahora()
        e.salida_doc_id, e.salida_tipo = (doc.id if doc else None), tipo_doc
        e.venta_precio_lista, e.venta_descuento, e.venta_precio, e.venta_cliente = lista, d, final, cliente
        e.apartado_por = e.apartado_cliente = e.apartado_hasta = e.apartado_en = None
        _hist(db, e, u, "VENTA", f"{DOC_TIPOS[tipo_doc]} {folio_doc}; ${final:,.2f} (lista ${lista:,.2f}, desc {d:g}%){'; ' + cliente if cliente else ''}; estaba en {ant or '-'}")
    await log(db, u["email"], "REHAB_VENTA", f"{len(eqs)} equipos; {DOC_TIPOS[tipo_doc]} {folio_doc}; total ${total:,.2f}; desc {d:g}%")
    await db.commit()
    return {"ok": True, "vendidos": len(eqs), "total": round(total, 2), "documento": doc.id if doc else None}


@router.post("/venta/cancelar")
async def venta_cancelar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Cancela una venta completa (por folio de factura/nota) y regresa sus equipos al inventario. Solo administrador o gerente comercial."""
    if u["rol"] not in ("admin", "gerente_comercial"):
        raise HTTPException(403, "Solo el administrador o el gerente comercial pueden cancelar una venta")
    folio, tipo, motivo = txt(body.get("folio")), txt(body.get("tipo")), txt(body.get("motivo"))
    if len(motivo) < 5:
        raise HTTPException(422, "Escribe el motivo de la cancelacion")
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.salida_ref == folio, RehabEquipo.salida_tipo == tipo, RehabEquipo.estado == "salido", RehabEquipo.venta_precio.is_not(None)))).scalars().all()
    if not eqs:
        raise HTTPException(404, "No hay una venta activa con ese folio")
    mias = {txt(e.tarima) for e in eqs if e.tarima}
    for ub in {e.ubicacion for e in eqs if e.ubicacion}:
        otra = (await db.execute(select(RehabEquipo.tarima_nombre).where(RehabEquipo.estado == "ubicado", RehabEquipo.ubicacion == ub, RehabEquipo.tarima != "", RehabEquipo.tarima.notin_(mias or {""})).limit(1))).first()
        if otra:
            raise HTTPException(409, f"La ubicacion {ub} ya la ocupa la tarima {otra[0]}; reubica esa tarima antes de cancelar la venta")
    for e in eqs:
        _hist(db, e, u, "CANCELAR_VENTA", f"{DOC_TIPOS.get(tipo, tipo)} {folio} cancelada: {motivo}; regresa a {e.ubicacion or '-'}")
        e.estado, e.salida_motivo, e.salida_ref, e.salida_por, e.salida_en, e.salida_doc_id, e.salida_tipo = "ubicado", None, None, None, None, None, None
        e.venta_precio_lista = e.venta_descuento = e.venta_precio = e.venta_cliente = None
    await log(db, u["email"], "REHAB_VENTA_CANCELADA", f"{len(eqs)} equipos; {DOC_TIPOS.get(tipo, tipo)} {folio}; {motivo}")
    await db.commit()
    return {"ok": True, "regresados": len(eqs)}


@router.get("/ventas")
async def ventas(db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Ventas registradas, agrupadas por folio de factura/nota (las 100 mas recientes)."""
    exige_venta(u)
    filas = (await db.execute(select(RehabEquipo.salida_ref, RehabEquipo.salida_tipo, func.max(RehabEquipo.salida_en), func.max(RehabEquipo.salida_por), func.max(RehabEquipo.venta_cliente),
                                     func.max(RehabEquipo.venta_descuento), func.count(), func.sum(RehabEquipo.venta_precio_lista), func.sum(RehabEquipo.venta_precio), func.max(RehabEquipo.salida_doc_id))
                                .where(RehabEquipo.venta_precio.is_not(None)).group_by(RehabEquipo.salida_ref, RehabEquipo.salida_tipo)
                                .order_by(func.max(RehabEquipo.salida_en).desc()).limit(100))).all()
    return {"ventas": [{"folio": r[0], "tipo": r[1], "fecha": iso(r[2]), "usuario": r[3], "cliente": r[4] or "", "descuento": r[5] or 0, "equipos": r[6],
                        "total_lista": round(r[7] or 0, 2), "total": round(r[8] or 0, 2), "documento": r[9]} for r in filas]}


@router.get("/documentos/{did}")
async def documento(did: str, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    d = await db.get(RehabDocumento, did)
    if not d:
        raise HTTPException(404, "Documento no encontrado")
    return Response(d.contenido, media_type=d.mime, headers={"Content-Disposition": f'inline; filename="{re.sub(r"[^A-Za-z0-9._-]", "_", d.nombre or "documento")}"', "Cache-Control": "private, max-age=3600"})


@router.get("/documentos/{did}/info")
async def documento_info(did: str, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    d = await db.get(RehabDocumento, did)
    if not d:
        raise HTTPException(404, "Documento no encontrado")
    return {"id": d.id, "tipo": d.tipo, "tipo_txt": DOC_TIPOS.get(d.tipo, ""), "folio": txt(d.folio), "nombre": txt(d.nombre), "mime": d.mime, "tam": d.tam, "subido_por": txt(d.subido_por), "subido_en": iso(d.subido_en)}


@router.get("/ubicaciones")
async def buscar_ubicaciones(q: str = "", grado: str = "", espacios_necesarios: int = 1, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Autocompletar al capturar la ubicacion: coincidencias con lo que se lleva escrito, con su espacio y si es adecuada para el grado."""
    qn = re.sub(r"[^A-Z0-9]", "", txt(q).upper())
    if len(qn) < 2:
        return {"opciones": []}
    cfg = await cargar_cfg(db)
    ocup = await ocupadas_por_ubicacion(db, con_rehab=False)
    reh = await ocupacion_rehab(db)
    g = norm_grado(grado)
    zonas = ZONAS_GRADO.get(g) or ()
    out = []
    for x in await ubs_visibles(db, u):
        cod = txt(x.codigo)
        cn = re.sub(r"[^A-Z0-9]", "", cod.upper())
        if qn not in cn or not txt(x.bodega) or (txt(x.tipo) and txt(x.tipo) != "rack"):
            continue
        o = reh.get(cod, {"esp": 0, "grados": set()})
        libres = capacidad(x, resolver_nivel(cfg, txt(x.bodega), txt(x.rack), txt(x.nivel))) - ocup.get(cod, 0) - o["esp"]
        mezcla = bool(g and o["grados"] and g not in o["grados"])
        zona = txt(x.zona).upper()
        exceso = libres < max(1, espacios_necesarios) and ACEPTA_EXCESO and not mezcla
        aviso = "Sin espacio libre: se acepta más de una tarima por ahora" if exceso else "Ocupada" if libres < max(1, espacios_necesarios) else f"Ya tiene grado {', '.join(sorted(o['grados']))}: no se mezclan" if mezcla else (f"Zona {zona or 'sin zona'}, no es la del grado {g}" if g and zonas and zona not in zonas else "")
        out.append({"codigo": cod, "zona": zona, "libres": max(libres, 0), "ok": (libres >= max(1, espacios_necesarios) or exceso) and not mezcla, "aviso": aviso, "_p": (not cn.startswith(qn), cn)})
    out.sort(key=lambda o: (not o["ok"], o["_p"]))
    for o in out:
        o.pop("_p")
    return {"opciones": out[:8]}


@router.get("/exportar")
async def exportar(db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """CSV de lo que hay en almacen (para cargar a Odoo cuando se den de alta)."""
    from routers.inventario import archivo_csv
    filas = [["folio", "modelo", "descripcion", "serie", "grado", "estado", "ubicacion", "tarima", "referencia_servicio", "recibido_en", "condicion", "tipo_movimiento", "folio_movimiento", "unidad_negocio"]]
    for e in (await db.execute(select(RehabEquipo).where(RehabEquipo.estado != "salido").order_by(RehabEquipo.id))).scalars():
        filas.append([e.folio, e.modelo, e.descripcion, e.serie, e.grado, e.estado, e.ubicacion, e.tarima_nombre, e.referencia, iso(e.recibido_en), txt(e.condicion).replace("\n", " "), ORIGENES.get(txt(e.origen_tipo), ""), txt(e.origen_folio), txt(e.unidad_negocio)])
    return archivo_csv("equipos_rehabilitados.csv", filas)



# ───────────────────────── lista de precios (Comercial) ─────────────────────────
_ODOO_DESC = {"t": 0, "d": {}}


async def _descripciones(modelos):
    """Descripcion oficial de Odoo por codigo (cache 10 min). Sin Odoo o sin coincidencia: se usa la de la relacion de Servicio."""
    import time
    from services import inv_odoo
    if not inv_odoo.configurado():
        return {}, False
    if time.time() - _ODOO_DESC["t"] > 600 or any(inv_odoo.norm_sku(m) not in _ODOO_DESC["d"] and inv_odoo.norm_sku(m) not in _ODOO_DESC.setdefault("no", set()) for m in modelos):
        try:
            nuevo = await inv_odoo.descripciones_odoo(modelos)
        except Exception:
            return _ODOO_DESC["d"], False
        _ODOO_DESC["d"].update(nuevo); _ODOO_DESC["t"] = time.time()
        _ODOO_DESC["no"] = {inv_odoo.norm_sku(m) for m in modelos} - set(nuevo)
    return _ODOO_DESC["d"], True


async def _lista_precios(db, estado="ubicado", grado=""):
    from services import inv_odoo
    stmt = select(RehabEquipo.modelo, RehabEquipo.grado, func.count(), func.min(RehabEquipo.descripcion)).where(
        RehabEquipo.estado == (estado if estado in ("ubicado", "por_recibir", "faltante") else "ubicado"), RehabEquipo.modelo != "").group_by(RehabEquipo.modelo, RehabEquipo.grado)
    if norm_grado(grado):
        stmt = stmt.where(RehabEquipo.grado == norm_grado(grado))
    stmt = stmt.where(func.coalesce(RehabEquipo.validacion, "").in_(("", "validado")))     # lo pendiente de auditoria no se vende
    filas = (await db.execute(stmt.order_by(RehabEquipo.modelo, RehabEquipo.grado))).all()
    precios = {(txt(m), txt(g)): (pr, iso(en)) for m, g, pr, en in (await db.execute(select(RehabPrecio.modelo, RehabPrecio.grado, RehabPrecio.precio, RehabPrecio.actualizado_en))).all()}
    desc, odoo_ok = await _descripciones([txt(f[0]) for f in filas])
    out = []
    for m, g, n, d_local in filas:
        o = desc.get(inv_odoo.norm_sku(m))
        out.append({"codigo": txt(m), "descripcion": o[1] if o and o[1] else txt(d_local), "en_odoo": bool(o), "cantidad": n, "clasificacion": txt(g),
                    "clasificacion_txt": GRADO_TXT.get(g, ""), "precio": precios.get((txt(m), txt(g)), (None, ""))[0]})
    return out, odoo_ok


@router.get("/lista-precios")
async def lista_precios(estado: str = "ubicado", grado: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Codigo, descripcion (Odoo), cantidad y clasificacion de lo cargado, con el precio de venta capturado."""
    no_sy(u)
    filas, odoo_ok = await _lista_precios(db, estado, grado)
    return {"filas": filas, "odoo_conectado": odoo_ok, "sin_odoo": sum(1 for f in filas if not f["en_odoo"]), "sin_precio": sum(1 for f in filas if f["precio"] is None)}


@router.put("/precios")
async def precios_guardar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """body: {items:[{codigo, clasificacion, precio}]}. precio vacio = quitar el precio."""
    exige_comercial(u)
    n, cambios = 0, []
    for i in body.get("items") or []:
        m, g = txt(i.get("codigo"))[:80], norm_grado(i.get("clasificacion"))
        if not m or not g:
            continue
        raw = txt(i.get("precio")).replace(",", "").replace("$", "")
        try:
            pr = float(raw) if raw else None
        except ValueError:
            raise HTTPException(422, f"Precio no valido para {m} ({g}): {raw}")
        if pr is not None and pr < 0:
            raise HTTPException(422, f"El precio de {m} ({g}) no puede ser negativo")
        r = await db.get(RehabPrecio, (m, g))
        if not r:
            if pr is None:
                continue
            r = RehabPrecio(modelo=m, grado=g); db.add(r)
        if r.precio != pr:
            cambios.append(f"{m} {g}: {'-' if r.precio is None else f'{r.precio:,.2f}'} -> {'quitado' if pr is None else f'{pr:,.2f}'}")
        r.precio, r.actualizado_por, r.actualizado_en = pr, u["email"], ahora()
        n += 1
    for c in cambios[:200]:
        await log(db, u["email"], "REHAB_PRECIOS", c)
    await db.commit()
    return {"ok": True, "guardados": n}


@router.get("/lista-precios/exportar")
async def lista_precios_exportar(estado: str = "ubicado", grado: str = "", db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Excel: Codigo, Descripcion, Cantidad, Clasificacion, Precio de venta (en amarillo; Comercial lo llena y se puede volver a cargar)."""
    no_sy(u)
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    filas, _ = await _lista_precios(db, estado, grado)
    wb = Workbook(); ws = wb.active; ws.title = "Lista de precios"
    ws.append(["Codigo", "Descripcion", "Cantidad", "Clasificacion", "Precio de venta"])
    for f in filas:
        ws.append([f["codigo"], f["descripcion"], f["cantidad"], f["clasificacion"], f["precio"]])
    for c in ws[1]:
        c.font, c.fill, c.alignment = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="1F3A5F"), Alignment(vertical="center")
    for r in range(2, ws.max_row + 1):
        ws.cell(r, 5).fill = PatternFill("solid", fgColor="FFF2B3"); ws.cell(r, 5).number_format = '"$"#,##0.00'
    for col, w in (("A", 18), ("B", 52), ("C", 10), ("D", 15), ("E", 16)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    g = wb.create_sheet("Clasificacion")
    g.append(["Clasificacion", "Que significa"])
    for k in GRADOS:
        g.append([k, GRADO_TXT[k]])
    g.column_dimensions["B"].width = 60
    b = io.BytesIO(); wb.save(b)
    return Response(b.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="lista_precios_rehabilitados.xlsx"'})


@router.post("/precios/importar")
async def precios_importar(archivo: UploadFile = File(...), db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Carga los precios que Comercial lleno en el Excel exportado (columnas Codigo, Clasificacion, Precio de venta)."""
    exige_comercial(u)
    from openpyxl import load_workbook
    try:
        ws = load_workbook(io.BytesIO(await archivo.read()), data_only=True, read_only=True).worksheets[0]
    except Exception:
        raise HTTPException(422, "No pude abrir el Excel. Usa el archivo descargado de la lista de precios (.xlsx)")
    filas = list(ws.iter_rows(values_only=True))
    if not filas:
        raise HTTPException(422, "El archivo esta vacio")
    cab = [_h(c) for c in filas[0]]
    try:
        ic, ig, ip = cab.index("codigo"), cab.index("clasificacion"), next(i for i, c in enumerate(cab) if c.startswith("precio"))
    except (ValueError, StopIteration):
        raise HTTPException(422, "Faltan columnas: Codigo, Clasificacion y Precio de venta")
    items, ignoradas = [], 0
    for r in filas[1:]:
        if not txt(r[ic] if ic < len(r) else "") or r[ip] is None or txt(r[ip]) == "":
            ignoradas += 1; continue
        items.append({"codigo": r[ic], "clasificacion": r[ig], "precio": r[ip]})
    r = await precios_guardar({"items": items}, db, u)
    return {**r, "sin_precio_en_archivo": ignoradas}


# ───────────────────────── fotos de tarimas / equipos recibidos ─────────────────────────
MAX_FOTOS = 12


def _fotos_de(stmt, tarima, equipo_id):
    if tarima:
        return stmt.where(RehabFoto.tarima == tarima)
    return stmt.where(RehabFoto.equipo_id == equipo_id)


@router.get("/fotos")
async def fotos_lista(tarima: str = "", equipo_id: int = 0, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    if not tarima and not equipo_id:
        raise HTTPException(422, "Indica la tarima o el equipo")
    q = _fotos_de(select(RehabFoto.id, RehabFoto.nota, RehabFoto.subido_por, RehabFoto.subido_en), tarima, equipo_id).order_by(RehabFoto.subido_en)
    return {"fotos": [{"id": i, "nota": n or "", "por": p or "", "en": iso(e)} for i, n, p, e in (await db.execute(q)).all()]}


@router.post("/fotos")
async def fotos_subir(archivo: UploadFile = File(...), tarima: str = Form(""), equipo_id: int = Form(0), nota: str = Form(""),
                      db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    exige_almacen(u)
    tarima = txt(tarima)
    if not tarima and not equipo_id:
        raise HTTPException(422, "Indica la tarima o el equipo")
    if tarima and not (await db.execute(select(RehabEquipo.id).where(RehabEquipo.tarima == tarima).limit(1))).first():
        raise HTTPException(404, "No existe esa tarima")
    if not tarima and not await db.get(RehabEquipo, equipo_id):
        raise HTTPException(404, "No existe ese equipo")
    n = (await db.execute(_fotos_de(select(func.count()).select_from(RehabFoto), tarima, equipo_id))).scalar() or 0
    if n >= MAX_FOTOS:
        raise HTTPException(400, f"Maximo {MAX_FOTOS} fotos por tarima o equipo.")
    datos = await archivo.read()
    if len(datos) > 15 * 1024 * 1024:
        raise HTTPException(400, "La foto pesa demasiado (maximo 15 MB).")
    from routers.ov import _procesar_foto
    grande, mini = _procesar_foto(datos)
    f = RehabFoto(tarima=tarima, equipo_id=None if tarima else equipo_id, nota=txt(nota)[:120], nombre=txt(archivo.filename or "foto.jpg")[:150],
                  tam=len(grande), subido_por=u["email"], contenido=grande, miniatura=mini)
    db.add(f)
    await log(db, u["email"], "REHAB_FOTO", f"{tarima or 'equipo ' + str(equipo_id)}")
    await db.commit()
    return {"ok": True, "id": f.id}


@router.get("/fotos/{fid}")
async def fotos_ver(fid: str, mini: bool = False, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    f = await db.get(RehabFoto, fid)
    if not f:
        raise HTTPException(404, "Foto no encontrada")
    return Response(content=(f.miniatura if mini and f.miniatura else f.contenido), media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@router.delete("/fotos/{fid}")
async def fotos_borrar(fid: str, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    exige_almacen(u)
    f = await db.get(RehabFoto, fid)
    if not f:
        raise HTTPException(404, "Foto no encontrada")
    await db.delete(f)
    await db.commit()
    return {"ok": True}


# ───────────────────────── validacion de auditoria (testigo de la recepcion) ─────────────────────────
@router.get("/validaciones")
async def validaciones(estado: str = "pendiente", db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Equipos recibidos que esperan al testigo de auditoria, agrupados por ubicacion y tarima. estado: pendiente | diferencia."""
    est = "diferencia" if estado == "diferencia" else "pendiente"
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.estado == "ubicado", RehabEquipo.validacion == est).order_by(RehabEquipo.recibido_en, RehabEquipo.id))).scalars().all()
    bod = {txt(x.codigo): txt(x.bodega) for x in await ubs_visibles(db, u)}
    grupos, orden = {}, []
    for e in eqs:
        k = (txt(e.ubicacion), txt(e.tarima) or f"eq{e.id}")
        if k not in grupos:
            grupos[k] = {"ubicacion": txt(e.ubicacion), "bodega": bod.get(txt(e.ubicacion), ""), "tarima": txt(e.tarima), "tarima_nombre": txt(e.tarima_nombre) or "Suelto",
                         "recibido_por": txt(e.recibido_por), "recibido_en": iso(e.recibido_en), "equipos": [], "propio": txt(e.recibido_por) == u["email"]}
            orden.append(k)
        grupos[k]["equipos"].append(_ser(e))
    return {"estado": est, "grupos": [grupos[k] for k in orden], "total": len(eqs)}


@router.post("/validar")
async def validar(body: dict, db: AsyncSession = Depends(get_db), u: dict = Depends(reh_user)):
    """Auditoria como testigo: confirma que lo recibido coincide (ok) o reporta una diferencia (con nota). Quien recibio no puede validar.
    body: {ids:[...], resultado: 'ok'|'diferencia', nota}"""
    exige_auditor(u)
    ids = [int(i) for i in body.get("ids") or []]
    if not ids or len(ids) > 300:
        raise HTTPException(422, "Elige los equipos a validar")
    res, nota = ("validado" if body.get("resultado") == "ok" else "diferencia"), txt(body.get("nota"))[:300]
    if res == "diferencia" and len(nota) < 3:
        raise HTTPException(422, "Describe la diferencia que encontraste")
    eqs = (await db.execute(select(RehabEquipo).where(RehabEquipo.id.in_(ids)))).scalars().all()
    if len(eqs) != len(set(ids)):
        raise HTTPException(404, "Alguno de los equipos no existe")
    for e in eqs:
        if e.estado != "ubicado" or txt(e.validacion) not in ("pendiente", "diferencia"):
            raise HTTPException(409, f"{e.folio} no esta pendiente de validar")
        if txt(e.recibido_por) == u["email"]:
            raise HTTPException(403, f"{e.folio}: quien recibe no puede ser su propio testigo; debe validarlo otra persona de auditoria")
    for e in eqs:
        e.validacion, e.validado_por, e.validado_en, e.validacion_nota = res, u["email"], ahora(), nota
        _hist(db, e, u, "VALIDADO" if res == "validado" else "DIFERENCIA", nota or "Coincide con lo recibido")
    await log(db, u["email"], "REHAB_VALIDA", f"{len(eqs)} equipos: {res} {nota}")
    await db.commit()
    return {"ok": True, "resultado": res, "equipos": len(eqs)}
