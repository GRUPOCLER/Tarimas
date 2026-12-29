"""Alias del cliente unico de Odoo (services/odoo_http.py): la plataforma tiene un solo login, conexiones compartidas y solo lectura."""
import sys
from services import odoo_http
sys.modules[__name__] = odoo_http
