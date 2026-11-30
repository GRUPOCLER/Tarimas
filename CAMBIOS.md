
## Refacciones: mejoras de surtido, entrega y evidencia
- OV y PDF se guardan juntos (POST /api/ov/con-pdf); surtido (operador) ve el PDF de la OV.
- Surtido agrupa SKU repetidos (suma) y los escaneos se reparten entre partidas; POST /surtido/sku fija el total.
- Ubicacion por SKU en el catalogo (columna UBICACION, importar CSV, edicion). Orden de ruta: Z-A; sin ubicacion, por SKU.
- Entrega con PDF ilegible: SAP lo envia a revision; el gerente lo registra con folio y motivo. Ya no queda sin salida.
- Fotos de evidencia en preparacion: varias a la vez, por caja, reducidas, miniaturas, ZIP (requiere pillow).
- Nada de esto escribe en Odoo.

## Cargas masivas (frontend /cargas)
- Pantalla para gerentes/admin: plantilla CSV descargable (medidas de racks prellenada con el plano, clases ORO/PLATA/BRONCE, ubicacion por SKU) y carga que actualiza los datos. No escribe en Odoo.
