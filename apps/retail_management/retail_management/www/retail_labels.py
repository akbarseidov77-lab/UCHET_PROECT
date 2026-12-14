import frappe

from retail_management.barcodes import companies
from retail_management.cashier import CashierError
from retail_management.localization import OWNER_ROLE

no_cache = True
sitemap = False


def get_context(context):
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=/retail-labels"
		raise frappe.Redirect
	try:
		companies()
	except CashierError as exc:
		frappe.throw(str(exc), frappe.PermissionError)
	context.title = "Штрихкоды и этикетки"
	context.owner_navigation = OWNER_ROLE in frappe.get_roles()
	context.csrf_token = frappe.sessions.get_csrf_token()
