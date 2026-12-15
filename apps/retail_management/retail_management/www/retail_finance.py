import frappe

from retail_management import finance
from retail_management.cashier import CashierError
from retail_management.localization import OWNER_ROLE
from retail_management.portal import authenticate

no_cache = True
sitemap = False


def get_context(context):
	role = finance.ROLE if finance.ROLE in frappe.get_roles() else OWNER_ROLE
	authenticate(role, "/retail-finance")
	try:
		finance.companies()
	except CashierError:
		frappe.throw("Финансовый раздел недоступен.", frappe.PermissionError)
	context.title = "Финансы"
	context.csrf_token = frappe.sessions.get_csrf_token()
