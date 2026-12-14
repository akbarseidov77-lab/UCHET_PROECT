import frappe

from retail_management import purchase_access
from retail_management.cashier import CashierError
from retail_management.localization import OWNER_ROLE


def page(context, route, title):
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=" + route
		raise frappe.Redirect
	try:
		purchase_access.companies()
	except CashierError as exc:
		frappe.throw(str(exc), frappe.PermissionError)
	context.purchase_order_access = frappe.has_permission("Purchase Order", "read")
	context.title = title
	context.owner_navigation = OWNER_ROLE in frappe.get_roles()
	context.csrf_token = frappe.sessions.get_csrf_token()
