"""Keep the cashier role on the narrow HTTP surface, including token-authenticated requests."""

import frappe

CASHIER_ROLE = "Retail Pilot Cashier"
METHODS = {
	"retail_management.attendance.context",
	"retail_management.attendance.save",
	"retail_management.adjustments.find",
	"retail_management.adjustments.lines",
	"retail_management.adjustments.preview",
	"retail_management.adjustments.submit",
	"retail_management.cashier.context",
	"retail_management.cashier.lookup",
	"retail_management.cashier.search",
	"retail_management.cashier.quote",
	"retail_management.cashier.restore",
	"retail_management.cashier.status",
	"retail_management.cashier.history",
	"retail_management.cashier.shifts",
	"retail_management.cashier.receipt",
	"retail_management.cashier.closing_preview",
	"retail_management.cashier.open_shift",
	"retail_management.cashier.close_shift",
	"retail_management.cashier.sale",
	"retail_management.cashier.sales",
	"retail_management.cashier.shift_totals",
	"retail_management.discounts.request",
	"retail_management.discounts.status",
	"frappe.auth.get_logged_user",
	"login",
	"logout",
}


def enforce_http_boundary():
	if frappe.session.user in ("Guest", "Administrator") or CASHIER_ROLE not in frappe.get_roles():
		return
	if not frappe.db.get_value("User", frappe.session.user, "enabled"):
		frappe.flags.disable_traceback = True
		frappe.throw("Учётная запись отключена.", frappe.PermissionError)
	path = frappe.request.path
	if path == "/retail-cashier" and frappe.request.method in ("GET", "HEAD"):
		return
	if any(path == f"/api/method/{method}" for method in METHODS):
		return
	frappe.flags.disable_traceback = True
	frappe.throw("Используйте разрешённый API кассы.", frappe.PermissionError)
