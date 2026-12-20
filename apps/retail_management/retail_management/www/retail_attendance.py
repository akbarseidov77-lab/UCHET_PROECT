import frappe
from retail_management.attendance import owner_companies
from retail_management.cashier import CashierError
from retail_management.localization import OWNER_ROLE
from retail_management.portal import authenticate

no_cache = True
sitemap = False


def get_context(context):
	authenticate(OWNER_ROLE, "/retail-attendance")
	try:
		owner_companies()
	except CashierError as error:
		frappe.throw(str(error), frappe.PermissionError)
	context.title = "Посещаемость и конверсия"
	context.csrf_token = frappe.sessions.get_csrf_token()
