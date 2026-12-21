import frappe
from retail_management import cashier, historical_sales
from retail_management.portal import cashier_page

no_cache = True
sitemap = False


def get_context(context):
	context.can_history = bool(historical_sales.scoped_companies())
	context.history_mode = context.can_history and frappe.form_dict.get("mode") == "history"
	if context.history_mode:
		context.title = "Историческая продажа"
		context.history_identity = cashier._hash(["history-page", frappe.session.user])
		context.csrf_token = frappe.sessions.get_csrf_token()
	else:
		cashier_page(context)
