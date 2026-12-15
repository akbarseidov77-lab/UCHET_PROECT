import frappe
from retail_management.cashier import CashierError
from retail_management.excel_import import companies
from retail_management.excel_schema import ROLE
from retail_management.localization import OWNER_ROLE
from retail_management.portal import authenticate

no_cache = True
sitemap = False


def get_context(context):
	role = ROLE if ROLE in frappe.get_roles() else OWNER_ROLE
	authenticate(role, "/retail-excel")
	try:
		companies()
	except CashierError:
		frappe.throw("Раздел импорта и экспорта недоступен.", frappe.PermissionError)
	context.title = "Импорт и экспорт"
	context.csrf_token = frappe.sessions.get_csrf_token()
