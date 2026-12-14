"""Opt-in synthetic configuration for an isolated stage 2 site."""

import frappe
from frappe.desk.page.setup_wizard.setup_wizard import enable_setup_wizard_complete
from frappe.permissions import update_permission_property
from frappe.utils import getdate

from erpnext.setup.setup_wizard.operations.install_fixtures import install
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.localization import OWNER_ROLE, apply

COMPANY = "Тестовый магазин одежды"
ABBR = "RT2"
PRICE_LIST = "Розница RT2"
OWNER = "owner@retail.example.com"
ADMIN = "tech@retail.example.com"
CASHIERS = ("cashier1@retail.example.com", "cashier2@retail.example.com")
MODES = ("Наличные RT2", "Карта RT2", "СБП RT2")


def ensure(doctype, filters, **values):
	if name := frappe.db.exists(doctype, filters):
		return frappe.get_doc(doctype, name)
	doc = frappe.get_doc({"doctype": doctype, **filters, **values})
	if "name" in filters:
		doc.flags.name_set = True
	return doc.insert()


def install_if_enabled():
	if frappe.conf.get("retail_demo") == 1:
		configure()


def require_demo():
	if frappe.conf.get("retail_demo") != 1:
		frappe.throw("Enable retail_demo only on an isolated synthetic site.")
	if frappe.session.user != "Administrator":
		frappe.throw("Administrator required", frappe.PermissionError)


def configure():
	require_demo()
	apply()
	frappe.get_single("Stock Settings").update(
		{"valuation_method": "FIFO", "allow_negative_stock": 0}
	).save()
	country = frappe.db.get_value("Country", {"code": "ru"}, "name")
	if not frappe.db.exists("Warehouse Type", "Transit"):
		install(country)
	year = getdate().year
	ensure("Fiscal Year", {"year": f"RT2 {year}"}, year_start_date=f"{year}-01-01",
		year_end_date=f"{year}-12-31")
	ensure("UOM", {"uom_name": "Штука"}, must_be_whole_number=1)
	company = ensure(
		"Company",
		{"company_name": COMPANY},
		abbr=ABBR,
		default_currency="RUB",
		country=country,
		chart_of_accounts="Standard",
		enable_perpetual_inventory=1,
	)
	ensure("Role", {"role_name": CASHIER_ROLE}, desk_access=1)
	ensure("Role", {"role_name": OWNER_ROLE}, desk_access=1)
	for email, label, roles in (
		(OWNER, "Владелец RT2", (OWNER_ROLE, "Accounts Manager", "Stock Manager", "Sales Manager", "Purchase Manager")),
		(ADMIN, "Технический администратор RT2", ("System Manager",)),
		(CASHIERS[0], "Кассир RT2 №1", (CASHIER_ROLE,)),
		(CASHIERS[1], "Кассир RT2 №2", (CASHIER_ROLE,)),
	):
		ensure(
			"User", {"email": email}, first_name=label, language="ru", send_welcome_email=0,
			user_type="System User", roles=[{"role": role} for role in roles],
		)
	owner = frappe.get_doc("User", {"email": OWNER})
	if OWNER_ROLE not in {row.role for row in owner.roles}:
		owner.add_roles(OWNER_ROLE)
	ensure("User Permission", {"user": owner.name, "allow": "Company", "for_value": COMPANY},
		apply_to_all_doctypes=1)
	# Revoke permissions left by exploratory Stage 2 fixtures on an existing demo site.
	for doctype in ("Item", "Item Price", "POS Profile", "Warehouse"):
		if frappe.db.exists("Custom DocPerm", {"parent": doctype, "role": CASHIER_ROLE}):
			update_permission_property(doctype, CASHIER_ROLE, 0, "read", 0)
	ensure("Price List", {"price_list_name": PRICE_LIST}, currency="RUB", selling=1, enabled=1)
	customer = ensure("Customer", {"customer_name": "Розничный клиент RT2"}, customer_type="Individual")
	for mode, kind in zip(MODES, ("Cash", "Bank", "Bank"), strict=True):
		ensure(
			"Mode of Payment", {"mode_of_payment": mode}, type=kind,
			accounts=[{"company": COMPANY, "default_account": company.default_cash_account}],
		)
	root_cost_center = frappe.db.get_value(
		"Cost Center", {"company": COMPANY, "is_group": 1, "parent_cost_center": ["is", "not set"]}, "name"
	)
	for index, email in enumerate(CASHIERS, 1):
		cashier = frappe.db.get_value("User", {"email": email}, "name")
		label = f"Магазин №{index}"
		warehouse = ensure("Warehouse", {"warehouse_name": label, "company": COMPANY})
		center = ensure(
			"Cost Center", {"cost_center_name": label, "company": COMPANY},
			parent_cost_center=root_cost_center,
		)
		profile = ensure(
			"POS Profile", {"name": label}, company=COMPANY, warehouse=warehouse.name,
			cost_center=center.name, write_off_cost_center=center.name,
			write_off_account=company.write_off_account or company.default_expense_account, selling_price_list=PRICE_LIST, currency="RUB",
			customer=customer.name, update_stock=1, allow_rate_change=0, allow_discount_change=0,
			allow_warehouse_change=0,
			payments=[{"mode_of_payment": mode, "default": i == 0} for i, mode in enumerate(MODES)],
			applicable_for_users=[{"user": cashier, "default": 1}],
		)
		for doctype, value in (("Warehouse", warehouse.name), ("POS Profile", profile.name)):
			ensure("User Permission", {"user": cashier, "allow": doctype, "for_value": value},
				apply_to_all_doctypes=1)
	frappe.get_single("POS Settings").update({"invoice_type": "Sales Invoice"}).save()
	# The opt-in test installer has provisioned the organisation and prerequisites.
	for app in ("frappe", "erpnext"):
		enable_setup_wizard_complete(app)
	frappe.clear_cache()

	from retail_management.catalog_schema import install as install_catalog
	from retail_management.store_model import migrate

	migrate()
	install_catalog()
