"""Contrato comun de los conectores.

ventas:    {ref, fecha(date), sku_origen, canal (o None), equipo, etiquetas[list], almacen, cliente, documento, cantidad, monto}
stock:     {sku_origen, almacen, cantidad, reservado}
oc:        {referencia, sku_origen, almacen, cantidad_pendiente, fecha_esperada(date|None), proveedor}
seguridad: {sku_origen, almacen, minimo, maximo, disparador}
productos: {sku, descripcion, categoria, costo, precio}
"""
ERPS = ("ODOO", "SAP", "R1")
ERPS_ARCHIVO = ("SAP", "R1")
SIN_CANAL = "SIN CANAL"
