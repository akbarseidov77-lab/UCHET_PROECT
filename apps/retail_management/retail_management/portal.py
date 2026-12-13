from urllib.parse import quote

import frappe

from retail_management.cashier_access import CASHIER_ROLE
from retail_management.localization import OWNER_ROLE

OWNER_SECTIONS = (
	("Продажи", ("Sales Invoice", "Документы продажи и возвраты")),
	("Товары", ("Item", "Каталог товаров"), ("Item Group", "Категории"), ("Item Price", "Цены товаров")),
	("Закупки", ("Purchase Receipt", "Приходы товара"), ("Purchase Invoice", "Документы закупки")),
	("Склад и остатки", ("Stock Entry", "Складские операции"), ("Stock Balance", "Остатки товаров", "report"),
		("Stock Ledger", "История движения товаров", "report")),
	("Поставщики", ("Supplier", "Поставщики")),
	("Инвентаризация", ("Stock Reconciliation", "Инвентаризации")),
	("Торговые точки", ("Warehouse", "Склады"), ("POS Profile", "Профили касс")),
	("Финансы и расходы", ("Journal Entry", "Бухгалтерские операции")),
	("Аналитика", ("Gross Profit", "Валовая прибыль", "report")),
)


def authenticate(role, route):
	if frappe.session.user == "Guest":
		frappe.local.flags.redirect_location = "/login?redirect-to=" + route
		raise frappe.Redirect
	if role not in frappe.get_roles():
		frappe.throw("Эта страница недоступна для вашей роли.", frappe.PermissionError)


def owner_page(context):
	authenticate(OWNER_ROLE, "/retail-owner")
	context.title = "Управление магазином"
	context.csrf_token = frappe.sessions.get_csrf_token()
	context.sections = []
	for title, *destinations in OWNER_SECTIONS:
		links = []
		for name, label, *kind in destinations:
			if kind:
				report = frappe.db.get_value("Report", name, ["ref_doctype", "disabled"], as_dict=True)
				if not report or report.disabled or not frappe.has_permission(report.ref_doctype, "report"):
					continue
				if not frappe.get_doc("Report", name).is_permitted():
					continue
				link = f"/desk/query-report/{quote(name)}"
			else:
				if not frappe.has_permission(name, "read"):
					continue
				link = f"/desk/{frappe.scrub(name).replace('_', '-')}"
			links.append({"label": label, "url": link})
		if links:
			context.sections.append({"title": title, "links": links})


def cashier_page(context):
	authenticate(CASHIER_ROLE, "/retail-cashier")
	context.title = "Рабочее место кассира"
	context.csrf_token = frappe.sessions.get_csrf_token()


def staff_page(context):
	authenticate(OWNER_ROLE, "/retail-staff")
	from retail_management.staff import _companies
	from retail_management.cashier import CashierError

	try:
		_companies()
	except CashierError:
		frappe.throw("Раздел сотрудников недоступен.", frappe.PermissionError)
	context.title = "Сотрудники"
	context.csrf_token = frappe.sessions.get_csrf_token()
