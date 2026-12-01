"""SAP Business One: 'Informe de lotes en documento' (entrega de World Korei, p. ej. TL_108880.pdf)."""
import re

_RE_ITEM = re.compile(r'^\s*(\d{1,3})\s+([A-Z0-9][A-Z0-9\-./]*)\s+(.+?)\s+([\d,]+(?:\.\d+)?)(?:\s+[\d,]+\.\d+)?\s*$', re.M)


def _num(s: str) -> float:
    return float(s.replace(',', ''))


def parsear_sap_lotes(texto: str) -> dict:
    avisos = []
    m = re.search(r'Entrega\s+(\d+)', texto)
    folio = f'TL_{m.group(1)}' if m else ''

    m = re.search(r'Hasta\s+(.+?)\s+Fecha\s+(\d{2})/(\d{2})/(\d{4})', texto)
    cliente = m.group(1).strip() if m else ''
    fecha = f'{m.group(4)}-{m.group(3)}-{m.group(2)}' if m else ''
    m = re.search(r'\b([A-Z&Ñ]{3,4}\d{6}[A-Z0-9]{3})\b', texto)
    rfc = m.group(1) if m else ''

    # Direccion: lineas entre "Hasta ..." e "Informe de lotes", sin las etiquetas de la columna derecha
    lineas = texto.split('\n')
    ini = next((i for i, l in enumerate(lineas) if re.match(r'\s*Hasta\s', l)), None)
    fin = next((i for i, l in enumerate(lineas) if re.search(r'Informe de lotes', l, re.I)), None)
    dir_partes = []
    if ini is not None and fin is not None:
        for l in lineas[ini + 1:fin]:
            l = re.sub(r'Tiempo\s+\d+:\d+', '', l)
            l = re.sub(r'N[uú]mero de\b', '', l, flags=re.I)
            if rfc:
                l = l.replace(rfc, '')
            l = l.strip()
            if not l or re.match(r'^(identificaci[oó]n|fiscal:?|MX|,)$', l, re.I):
                continue
            dir_partes.append(l)
    direccion = re.sub(r'\s+,', ',', re.sub(r'\s+', ' ', ' '.join(dir_partes))).strip(' ,')

    # Partidas: "# | Numero de articulo | Descripcion | Cantidad | Total"
    cuerpo = texto
    h = re.search(r'N[uú]mero de art[ií]culo.*\n', texto)
    if h:
        cuerpo = texto[h.end():]
    cuerpo_lineas = cuerpo.split('\n')
    acumulado = {}
    esperado = 1   # las partidas van numeradas 1, 2, 3...; asi no se confunden con las filas de la tabla de lotes
    for i, l in enumerate(cuerpo_lineas):
        mi = _RE_ITEM.match(l)
        if not mi or int(mi.group(1)) != esperado:
            continue
        esperado += 1
        clave, desc, cant = mi.group(2), mi.group(3), _num(mi.group(4))
        if i > 0:  # la descripcion suele venir partida: primera mitad en la linea anterior
            prev = cuerpo_lineas[i - 1].strip()
            if prev and not re.match(r'^\d', prev) and not re.search(r'Descripci|Almac|Lote|Cantidad|Total', prev, re.I):
                desc = re.sub(r'\s+MXP$', '', prev) + ' ' + desc
        desc = re.sub(r'\s+', ' ', desc).strip()
        if cant <= 0:
            continue
        if abs(cant - round(cant)) > 0.001:
            avisos.append(f'{clave}: cantidad fraccionaria ({cant:g}); se redondeo.')
        if clave in acumulado:
            acumulado[clave]['cantidad_total'] += int(round(cant))
        else:
            acumulado[clave] = {'clave': clave, 'descripcion': desc[:120], 'cantidad_total': int(round(cant)), 'unidad': 'Unidades'}
    if not acumulado:
        avisos.append('No se pudieron leer las partidas del informe de lotes: revisa el PDF.')
    return {
        'num_entrega': folio or f'KO-{__import__("time").time_ns()}',
        'nombre_cliente': cliente, 'rfc_cliente': rfc, 'direccion': direccion, 'orden': '',
        'fecha_entrega': fecha, 'comercializador': 'Korei', 'sucursal': '',
        'productos': list(acumulado.values()), 'avisos': avisos,
    }
