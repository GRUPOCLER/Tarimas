
## Refacciones: mejoras de surtido, entrega y evidencia
- OV y PDF se guardan juntos (POST /api/ov/con-pdf); surtido (operador) ve el PDF de la OV.
- Surtido agrupa SKU repetidos (suma) y los escaneos se reparten entre partidas; POST /surtido/sku fija el total.
- Ubicacion por SKU en el catalogo (columna UBICACION, importar CSV, edicion). Orden de ruta: Z-A; sin ubicacion, por SKU.
- Entrega con PDF ilegible: SAP lo envia a revision; el gerente lo registra con folio y motivo. Ya no queda sin salida.
- Fotos de evidencia en preparacion: varias a la vez, por caja, reducidas, miniaturas, ZIP (requiere pillow).
- Nada de esto escribe en Odoo.

## Cargas masivas (frontend /cargas)
- Pantalla para gerentes/admin: plantilla CSV descargable (medidas de racks prellenada con el plano, clases ORO/PLATA/BRONCE, ubicacion por SKU) y carga que actualiza los datos. No escribe en Odoo.

## Recepcion y acomodo: operacion (recibos, tarimas, confirmacion, tablero)
- /api/recepcion: recibos de Odoo (SOLO LECTURA) por acomodar, armado de tarimas (piezas_tarima capturado o calculado con pesos y medidas), registro del acomodo con escaneo y motivo de desvio, aviso al supervisor, cierre automatico cuando Odoo muestra la existencia en la ubicacion, tablero del supervisor.
- Variable de entorno ACOMODO_GENERICA: texto del nombre de la ubicacion generica en Odoo (ej. GENERICA). Sin ella se listan todos los recibos recientes.
- Tabla nueva acomodo_registro; columna prod_clase.piezas_tarima (CSV de clases acepta piezas_tarima).
- Pendiente de validar contra el Odoo real: lectura de stock.picking / stock.move.line.

## Recepcion y acomodo: alcance por almacen y semaforo
- Reutiliza usuarios_almacenes (Administracion): quien tenga almacenes asignados solo ve recibos, racks, sugerencias y tablero de esos almacenes; sin asignacion o admin ve todo. Ubicaciones sin almacen conocido se ocultan a usuarios restringidos.
- inv_ubicaciones.almacen_id/almacen se completan solos leyendo Odoo (stock.location.warehouse_id), maximo cada 10 min.
- Semaforo verde/amarillo/rojo (con texto) en recibos, KPIs, zonas y estado de traspaso.

- Mapa de Inventario: /mapa devuelve rack y capacidad (k) por ubicacion para la vista Ocupacion.

- /api/ov-reportes (resumen y csv): reporteria de Control de OV. Jefe/gerente/admin ven al equipo; los demas roles solo sus OV. Solo lectura.

- Embarques, carga de PDF: (1) nota de entrega Odoo 19 con cantidades sin decimales y lote/serie ya se lee (antes 0 productos); lee cliente y orden del nuevo encabezado. (2) Nuevo lector para el "Informe de lotes en documento" de SAP (World Korei, TL_xxxx). (3) Dos altas en el mismo segundo ya no chocan por llave duplicada.

- Refacciones: reabrir caja con motivo obligatorio (gerente/admin, o cualquiera si hay correccion autorizada); lista de empaque por OV (/api/ov/{id}/packing); "Corregir preparacion" (la pide cualquiera, la autoriza un gerente; si la pide un gerente queda autorizada) que regresa la OV a preparacion para reacomodar cajas y reimprimir etiquetas nuevas sin pedir permiso; "Regresar un paso" solo administrador. Todo en la bitacora de la OV (ov_bitacora, ov_correcciones) y en la linea de tiempo. Columna nueva ov_cajas.reimpresion_libre (se crea sola).

- Guias de paqueteria: tabla guias_envio y POST /api/guias/ingesta (token en variable GUIAS_TOKEN) que recibe las filas de la hoja de Google via Apps Script; reenviar no duplica (llave OV+guia). Se cruzan por OV, factura o entrega. Aparecen en detalle de OV, detalle de entrega, listas de empaque (Embarques y Refacciones) y seguimiento al cliente. No van en etiquetas. Solo lectura: no escribe en Odoo ni SAP.

## Equipos rehabilitados (Servicio y Garantia -> almacen, aun sin Odoo)
- /api/rehab: precarga de la relacion de envio en Excel o CSV (plantilla descargable, encabezados tolerantes, vista previa con errores por fila, series unicas), recibir por tarima o suelto (confirma llegada, grado final AA/A/B/C/D, nota obligatoria en C y D, ubicacion confirmada por escaneo, faltantes), alta manual (suelto o sobrante), inventario, resumen, historial por equipo, cambio de grado / reubicacion / salida (gerente), exportar CSV.
- Sugerido de ubicacion por grado: AA y A en ORO/PLATA, B en PLATA/BRONCE, C y D en BRONCE (los D van al area de no venta si se define REHAB_AREA_D, prefijos de ubicaciones separados por coma). No se mezclan grados en una ubicacion.
- La ocupacion (sugerido de acomodo, mapa, tablero) suma estos equipos: una tarima = 1 espacio; sueltos: REHAB_SUELTOS_POR_ESPACIO (por defecto 1 equipo por espacio).
- Tablas nuevas rehab_envios, rehab_equipos, rehab_historial (se crean solas). Odoo no se modifica.
