import frappe

from retail_management.cashier import CashierError
from retail_management.localization import OWNER_ROLE
from retail_management.portal import authenticate
from retail_management.staff import _companies

no_cache = True
sitemap = False


def get_context(context):
	authenticate(OWNER_ROLE, "/retail-returns")
	try:
		_companies()
	except CashierError:
		frappe.throw("Раздел продаж и возвратов недоступен.", frappe.PermissionError)
	context.title = "Продажи и возвраты"
	context.csrf_token = frappe.sessions.get_csrf_token()
