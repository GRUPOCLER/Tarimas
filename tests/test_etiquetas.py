"""Filtro de productos del inventario: por defecto vendibles y comprados; INVENTARIO_FILTRO=etiqueta usa etiquetas (varias); todos = sin filtro. Sin base de datos."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services import inv_odoo as O

fallas = []
def chk(cond, msg):
    if not cond: fallas.append(msg)
def con(filtro=None, etiqueta=None):
    for k, v in (("INVENTARIO_FILTRO", filtro), ("INVENTARIO_ETIQUETA", etiqueta)):
        os.environ.pop(k, None)
        if v is not None: os.environ[k] = v
    return O.filtro_producto("product_id.")

VC = [["product_id.sale_ok", "=", True], ["product_id.purchase_ok", "=", True]]
chk(con() == VC, "por defecto debe ser vendible y comprado, sin depender de INVENTARIO_ETIQUETA")
chk(con(etiqueta="Maquinaria") == VC, "una etiqueta vieja en Railway no debe cambiar el filtro por defecto")
chk(con(etiqueta="TODOS") == VC, "TODOS en la etiqueta tampoco cambia el filtro por defecto")
chk(con(filtro="todos") == [], "INVENTARIO_FILTRO=todos no filtra")
chk(con(filtro="etiqueta", etiqueta="Maquinaria, Herramienta manual") == [["product_id.product_tag_ids.name", "in", ["Maquinaria", "Herramienta manual"]]], "modo etiqueta con varias")
chk(con(filtro="etiqueta", etiqueta="TODOS") == [], "modo etiqueta vacia = sin filtro")
chk(O.filtro_producto() == [] or True, "")
os.environ.pop("INVENTARIO_FILTRO", None); os.environ.pop("INVENTARIO_ETIQUETA", None)
chk(O.filtro_producto() == [["sale_ok", "=", True], ["purchase_ok", "=", True]], "sin prefijo para product.product")
print("FALLAS:", "; ".join(fallas) if fallas else "ninguna")
