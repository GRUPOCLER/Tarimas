"""Existencias de Odoo: ubicaciones sin codigo de barras (solo 'Exis' por defecto), codigos recortados a 40 y dominio correcto. Sin base de datos."""
import os, sys, asyncio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from services import inv_odoo as O
fallas = []
def chk(c, m):
    if not c: fallas.append(m)
LOCS = {1: {"id": 1, "barcode": "ADISR1AC01N01", "complete_name": "ADIS-R01/ADIS-R01-A-C01-N01"}, 2: {"id": 2, "barcode": False, "complete_name": "ALM-PT/Exis/ADIS"},
        3: {"id": 3, "barcode": False, "complete_name": "SUC-NORTE/Existencias/Pasillo-muy-largo-que-pasa-de-los-cuarenta-caracteres"}, 4: {"id": 4, "barcode": "", "complete_name": "ALM-PT/Exis"}}
VISTO = {}
async def rpc(model, metodo, args, kw=None):
    if model == "stock.quant":
        VISTO["dom"] = args[0]; d = args[0]
        pat = next((t[2] for t in d if isinstance(t, list) and t[0] == "location_id.complete_name"), None)
        ok = [i for i in (1, 2, 3, 4) if pat is None or LOCS[i]["barcode"] or pat.lower() in LOCS[i]["complete_name"].lower()]
        if "|" not in d and not pat and any(isinstance(t, list) and t == ["location_id.barcode", "!=", False] for t in d): ok = [i for i in ok if LOCS[i]["barcode"]]
        return [{"product_id": [10, "[SKU1] x"], "location_id": [i, "n"], "quantity": 5, "reserved_quantity": 0} for i in ok]
    if model == "stock.location": return [LOCS[i] for i in args[0][0][2]]
    if model == "product.product": return [{"id": 10, "default_code": "SKU1", "name": "x"}]
O.rpc = rpc
async def main():
    os.environ.pop("INVENTARIO_SIN_CODIGO", None)
    r = await O.existencias_odoo(); cods = sorted(x["barcode"] for x in r)
    chk(cods == ["ADISR1AC01N01", "ALM-PT/Exis", "ALM-PT/Exis/ADIS"], f"por defecto solo codigos y Exis: {cods}")
    d = VISTO["dom"]; chk("|" in d and ["location_id.complete_name", "ilike", "ALM-PT/Exis"] in d, f"dominio con barcode o nombre Exis: {d}")
    os.environ["INVENTARIO_SIN_CODIGO"] = "*"
    r = await O.existencias_odoo(); cods = [x["barcode"] for x in r]
    chk(len(cods) == 4 and all(len(c) <= 40 for c in cods), f"con * entran todas y ninguna pasa de 40: {cods}")
    chk("|" not in VISTO["dom"], "con * no se filtra por nombre")
    os.environ["INVENTARIO_SIN_CODIGO"] = ""
    r = await O.existencias_odoo(); chk([x["barcode"] for x in r] == ["ADISR1AC01N01"], "vacio = como antes, solo con codigo de barras")
    print("FALLAS:", "; ".join(fallas) if fallas else "ninguna")
asyncio.run(main())
