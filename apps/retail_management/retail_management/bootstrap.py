"""Initialize an empty retail site from an administrator's local configuration."""

import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import frappe
from frappe.desk.page.setup_wizard.setup_wizard import enable_setup_wizard_complete
from frappe.utils import getdate, validate_email_address
from frappe.utils.password import update_password

from erpnext.setup.setup_wizard.operations.install_fixtures import install
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.localization import OWNER_ROLE, SETTINGS
from retail_management.store_model import STORE, migrate

OWNER_ROLES = (OWNER_ROLE, "Accounts Manager", "Stock Manager", "Sales Manager", "Purchase Manager")


def _create(doctype, **fields):
	return frappe.get_doc({"doctype": doctype, **fields}).insert()


def _account(company, name, kind):
	if not name or not frappe.db.exists("Account", {"name": name, "company": company,
		"is_group": 0, "disabled": 0, "account_type": kind}):
		frappe.throw(f"Выберите активный счёт типа {kind} организации.")
	return name


def _user(settings, roles, language, secrets):
	email = validate_email_address(settings["email"].strip(), throw=True)
	password = (secrets / settings["password_file"]).read_text().strip()
	if len(password) < 16:
		frappe.throw("Пароль новой учётной записи должен содержать не менее 16 символов.")
	doc = _create("User", email=email, first_name=settings["name"], language=language,
		send_welcome_email=0, user_type="System User", roles=[{"role": value} for value in roles])
	update_password(doc.name, password)
	return doc.name


def configure(settings, secrets):
	if frappe.session.user != "Administrator" or frappe.conf.get("retail_demo"):
		frappe.throw("Настройка доступна администратору на новом рабочем сайте.", frappe.PermissionError)
	if frappe.db.exists("Company", {}) or frappe.db.exists(STORE, {}):
		frappe.throw("Для начальной настройки нужен пустой сайт.")
	secrets = Path(secrets)
	users = [settings["administrator"], settings["owner"], *settings.get("cashiers", [])]
	alleged = [user["password_file"] for user in users]
	if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) for name in alleged):
		frappe.throw("Используйте файлы паролей из закрытого каталога настройки.")
	passwords = [(secrets / name).read_text().strip() for name in alleged]
	site_password = secrets / "site-admin"
	if (len(set(passwords)) != len(users) or len(set(u["email"].strip().lower() for u in users)) != len(users)
		or (site_password.is_file() and site_password.read_text().strip() in passwords)):
		frappe.throw("Укажите отдельные адреса и пароли для всех сотрудников.")
	try:
		ZoneInfo(settings["timezone"])
	except ZoneInfoNotFoundError:
		frappe.throw("Выберите часовой пояс из базы IANA.")
	language, currency = settings["language"], settings["currency"]
	if not frappe.db.exists("Language", language) or not frappe.db.exists("Currency", currency):
		frappe.throw("Проверьте код языка и валюты.")
	country = frappe.db.get_value("Country", {"code": settings["country"].lower()})
	if not country:
		frappe.throw("Проверьте код страны.")
	locale = {**SETTINGS, "language": language, "time_zone": settings["timezone"], "currency": currency}
	frappe.get_single("System Settings").update(locale).save()
	frappe.get_single("Stock Settings").update({"valuation_method": "FIFO", "allow_negative_stock": 0}).save()
	for role in (OWNER_ROLE, CASHIER_ROLE):
		if not frappe.db.exists("Role", role):
			_create("Role", role_name=role, desk_access=1)
	if not frappe.db.exists("Warehouse Type", "Transit"):
		install(country)
	year = getdate().year
	if not frappe.db.exists("Fiscal Year", {"year_start_date": f"{year}-01-01", "year_end_date": f"{year}-12-31"}):
		_create("Fiscal Year", year=str(year), year_start_date=f"{year}-01-01", year_end_date=f"{year}-12-31")
	uom = settings["uom"]
	if not frappe.db.exists("UOM", uom):
		_create("UOM", uom_name=uom, must_be_whole_number=1)
	frappe.defaults.set_global_default("retail_stock_uom", uom)
	name = settings["company"]
	company = _create("Company", company_name=name, abbr=settings["abbreviation"], default_currency=currency,
		country=country, chart_of_accounts=settings.get("chart", "Standard"), enable_perpetual_inventory=1)
	ledger = settings.get("accounts", {})
	cash = _account(name, ledger.get("cash") or company.default_cash_account, "Cash")
	bank = ledger.get("bank") or frappe.db.get_value("Account",
		{"company": name, "account_type": "Bank", "is_group": 0, "disabled": 0})
	if any(method["type"] == "Bank" for method in settings["payments"]):
		if not bank:
			parent = frappe.db.get_value("Account", {"company": name, "account_type": "Bank", "is_group": 1})
			if not parent:
				frappe.throw("В плане счетов нужна группа банковских счетов.")
			bank = _create("Account", company=name, account_name="Безналичная выручка",
				parent_account=parent, account_type="Bank", account_currency=currency).name
		bank = _account(name, bank, "Bank")
	cashier_users = [_user(user, (CASHIER_ROLE,), language, secrets) for user in settings.get("cashiers", [])]
	_user(settings["administrator"], ("System Manager",), language, secrets)
	owner = _user(settings["owner"], OWNER_ROLES, language, secrets)
	_create("User Permission", user=owner, allow="Company", for_value=name, apply_to_all_doctypes=1)
	price = _create("Price List", price_list_name=settings["price_list"], currency=currency, selling=1, enabled=1)
	customer = _create("Customer", customer_name=settings["walk_in_customer"], customer_type="Individual")
	payments = []
	for index, method in enumerate(settings["payments"]):
		if method["type"] not in ("Cash", "Bank"):
			frappe.throw("Выберите наличный или безналичный способ оплаты.")
		account = cash if method["type"] == "Cash" else bank
		doc = _create("Mode of Payment", mode_of_payment=method["name"], type=method["type"],
			accounts=[{"company": name, "default_account": account}])
		payments.append({"mode_of_payment": doc.name, "default": index == 0})
	if not payments:
		frappe.throw("Добавьте хотя бы один способ оплаты.")
	store, warehouse = settings["store"], settings["warehouse"]
	wh = _create("Warehouse", company=name, warehouse_name=warehouse)
	root = frappe.db.get_value("Cost Center", {"company": name, "is_group": 1,
		"parent_cost_center": ["is", "not set"]})
	center = _create("Cost Center", company=name, parent_cost_center=root, cost_center_name=store)
	profile = _create("POS Profile", name=store, company=name, warehouse=wh.name, cost_center=center.name,
		write_off_cost_center=center.name, write_off_account=company.write_off_account or company.default_expense_account,
		selling_price_list=price.name, currency=currency, customer=customer.name, update_stock=1,
		allow_rate_change=0, allow_discount_change=0, allow_warehouse_change=0, payments=payments,
		applicable_for_users=[{"user": user, "default": 1} for user in cashier_users])
	for user in cashier_users:
		for dt, value in (("Warehouse", wh.name), ("POS Profile", profile.name)):
			_create("User Permission", user=user, allow=dt, for_value=value, apply_to_all_doctypes=1)
	frappe.get_single("POS Settings").update({"invoice_type": "Sales Invoice"}).save()
	migrate()
	point = frappe.get_doc(STORE, {"company": name, "pos_template": profile.name})
	point.address = settings.get("address", "")
	point.save()
	for app in ("frappe", "erpnext"):
		enable_setup_wizard_complete(app)
	frappe.clear_cache()
	return point.name
