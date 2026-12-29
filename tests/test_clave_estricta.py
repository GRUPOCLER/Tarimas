import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services.inv_core import norm_clave
from services.inv_odoo import norm_sku
F = []
for f in (norm_clave, norm_sku):
    if f("RMW1.5-0") == f("RMW150"): F.append("RMW1.5-0 se confunde con RMW150")
    if f("RMW10-0") == f("RMW100") or f("RMW1-0") == f("RMW10"): F.append("RMW10-0/RMW1-0 se confunden")
    if f(" rmw150 ") != f("RMW150") or f("A\u2013B") != f("A-B"): F.append("mayusculas, espacios o guion largo")
print("FALLAS:", F or "ninguna")
