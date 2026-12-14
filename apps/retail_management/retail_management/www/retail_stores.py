import frappe

from retail_management.cashier import CashierError
from retail_management.localization import OWNER_ROLE
from retail_management.portal import authenticate
from retail_management.stores import _administrator, _companies

no_cache = True
sitemap = False


def get_context(context):
	if not _administrator():
		authenticate(OWNER_ROLE, "/retail-stores")
	try:
		_companies()
	except CashierError as exc:
		frappe.throw(str(exc), frappe.PermissionError)
	context.owner_navigation = OWNER_ROLE in frappe.get_roles()
	context.title = "Торговые точки"
	context.csrf_token = frappe.sessions.get_csrf_token()
