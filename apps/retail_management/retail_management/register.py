"""Owner-only register configuration and per-invoice price terms."""
import json

import frappe

from retail_management import cashier, staff
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.store_model import STORE

TRANSFER = "Перевод на карту"


def limit(profile, *, lock=False):
	if CASHIER_ROLE not in frappe.get_roles():
		return 100
	return frappe.db.get_value("Company", profile.company, "retail_price_limit", for_update=lock) or 0


def apply_prices(profile, lines, prices):
	if prices is None:
		return []
	if not isinstance(prices, list) or not 1 <= len(prices) <= len(lines):
		cashier._fail("invalid_price", "Проверьте изменённые цены.")
	maximum = limit(profile, lock=True)
	available = {line["item_code"]: line for line in lines}
	changes = []
	for entry in prices:
		if not isinstance(entry, dict) or set(entry) != {"sku", "price", "reason"}:
			cashier._fail("invalid_price", "Укажите товар, цену и причину.")
		sku = cashier._text(entry["sku"])
		line = available.pop(sku, None)
		price = cashier._money(entry["price"])
		if not line or not price:
			cashier._fail("invalid_price", "Цена должна быть больше нуля. Проверьте артикул.")
		base = line["rate"]
		base_cents, price_cents = round(base * 100), round(price * 100)
		below_floor = price_cents * 10000 < base_cents * (10000 - round(maximum * 100))
		if not maximum or (maximum < 100 and (price > base or below_floor)):
			cashier._fail("price_limit", "Цена вне разрешённого диапазона. Запросите скидку.", 409)
		changes.append({"sku": sku, "original": base, "price": price, "qty": line["qty"],
			"reason": cashier._text(entry["reason"], 250)})
		line["rate"] = line["price_list_rate"] = price
	return changes


@cashier._endpoint("GET")
def options(**fields):
	cashier._fields(fields)
	companies = staff._companies()
	return {
		"stores": frappe.get_all(STORE, filters={"company": ["in", companies], "active": 1},
			fields=["company", "store_name", "pos_template"]),
		"accounts": frappe.get_all("Account", filters={"company": ["in", companies], "is_group": 0,
			"disabled": 0, "account_type": "Bank"}, fields=["company", "name"]),
		"companies": frappe.get_all("Company", filters={"name": ["in", companies]},
			fields=["name", "retail_price_limit"]),
		"assigned": [p.retail_outlet_template for p in staff._assignments(frappe.session.user) if not p.disabled],
	}


@cashier._endpoint("GET")
def changes(**fields):
	from retail_management.pos import _page
	cashier._fields(fields, ("page",))
	rows = frappe.get_all("Sales Invoice", filters={"company": ["in", staff._companies()], "docstatus": 1,
		"is_return": 0, "retail_manual_prices": ["is", "set"]}, fields=["name", "creation", "owner",
		"pos_profile", "retail_manual_prices"], order_by="creation desc, name desc",
		start=(_page(fields["page"]) - 1) * 30, limit=30)
	for row in rows:
		row.changes = json.loads(row.pop("retail_manual_prices"))
	return rows


@cashier._endpoint("POST", retry=True)
def assign(**fields):
	cashier._fields(fields, ("outlet",))
	companies = staff._companies()
	user = frappe.session.user
	frappe.db.get_value("User", user, "name", for_update=True)
	outlet = staff._template(fields["outlet"], companies)
	current = staff._assignments(user)
	if len(current) > 1 or any(not p.retail_outlet_template or p.company not in companies for p in current):
		cashier._fail("assignment", "Проверьте существующие назначения с администратором.")
	if current and current[0].retail_outlet_template == outlet.name and not current[0].disabled:
		return True
	if frappe.db.exists("POS Opening Entry", {"user": user, "status": "Open", "docstatus": 1}):
		cashier._fail("shift", "Сначала закройте свою смену.")
	staff._grant(user, outlet, current[0] if current else None, owner=True)
	return True


@cashier._endpoint("POST", retry=True)
def configure(**fields):
	cashier._fields(fields, ("company", "limit", "account"))
	company = cashier._text(fields["company"])
	if company not in staff._companies():
		cashier._fail("forbidden", "Организация недоступна.", 403)
	maximum = cashier._money(fields["limit"])
	if maximum > 100:
		cashier._fail("price_limit", "Выберите значение от 0 до 100.")
	currency = frappe.db.get_value("Company", company, "default_currency", for_update=True)
	frappe.db.set_value("Company", company, "retail_price_limit", maximum)
	if fields["account"]:
		account = cashier._text(fields["account"])
		if not frappe.db.get_value("Account", {"name": account, "company": company, "account_type": "Bank",
			"is_group": 0, "disabled": 0, "account_currency": currency}, "name", for_update=True):
			cashier._fail("bank", "Выберите действующий банковский счёт организации в валюте кассы.")
		with cashier._posting_permissions():
			_transfer(company, account)
	return True


def _transfer(company, account):
	if frappe.db.exists("Mode of Payment", TRANSFER):
		mode = frappe.get_doc("Mode of Payment", TRANSFER, for_update=True)
		if mode.type != "Bank" or not mode.enabled:
			cashier._fail("bank", "Проверьте тип и доступность способа оплаты.")
	else:
		mode = frappe.new_doc("Mode of Payment")
		mode.update({"mode_of_payment": TRANSFER, "type": "Bank", "enabled": 1})
	link = next((row for row in mode.accounts if row.company == company), None)
	if link and link.default_account != account:
		cashier._fail("bank", "Счёт уже привязан. Измените привязку в ERPNext после сверки.")
	if not link:
		mode.append("accounts", {"company": company, "default_account": account})
		mode.save()
	warehouses = frappe.get_all(STORE, filters={"company": company, "active": 1}, pluck="warehouse")
	if not warehouses:
		cashier._fail("configuration", "Сначала назначьте торговую точку.")
	for name in frappe.get_all("POS Profile", filters={"company": company, "warehouse": ["in", warehouses],
		"update_stock": 1, "disabled": 0}, pluck="name", order_by="name"):
		profile = frappe.get_doc("POS Profile", name, for_update=True)
		if not any(row.mode_of_payment == TRANSFER for row in profile.payments):
			if frappe.db.exists("POS Opening Entry", {"pos_profile": name, "status": "Open", "docstatus": 1}):
				cashier._fail("shift", "Закройте смены перед подключением перевода.")
			profile.append("payments", {"mode_of_payment": TRANSFER})
			profile.save()
