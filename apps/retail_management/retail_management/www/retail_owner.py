import frappe

from retail_management import finance
from retail_management.cashier import CashierError
from retail_management.excel_schema import ROLE as EXCEL_ROLE
from retail_management.localization import OWNER_ROLE
from retail_management.portal import authenticate, owner_page

no_cache = True
sitemap = False


def get_context(context):
	context.dashboard_attendance = OWNER_ROLE in frappe.get_roles()
	context.dashboard_excel = bool({EXCEL_ROLE, OWNER_ROLE} & set(frappe.get_roles()))
	if finance.ROLE in frappe.get_roles() and OWNER_ROLE not in frappe.get_roles():
		authenticate(finance.ROLE, "/retail-owner")
		context.title = "Обзор бизнеса"
		context.csrf_token = frappe.sessions.get_csrf_token()
		context.sections = []
	else:
		owner_page(context)
	try:
		finance.companies()
	except CashierError:
		frappe.throw("Аналитический кабинет недоступен.", frappe.PermissionError)
