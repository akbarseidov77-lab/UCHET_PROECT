"""Fixed-scope cashier operations. The HTTP request owns the database transaction."""

import hashlib
import json
import re
from contextlib import contextmanager
from functools import wraps
from time import sleep

import frappe
from frappe.utils import flt, get_datetime, getdate, now_datetime
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
	build_invoice_query,
	make_closing_entry_from_opening,
)
from erpnext.stock.stock_ledger import NegativeStockError

from retail_management.cashier_access import CASHIER_ROLE

REQUEST = "Retail Sale Request"
STOCK_ERROR = "На этой торговой точке недостаточно товара."


class CashierError(Exception):
	def __init__(self, code, message, status=400, data=None):
		super().__init__(message)
		self.code, self.status, self.data = code, status, data


def _fail(code, message, status=400):
	raise CashierError(code, message, status)


def _error(code, message, status, data=None):
	frappe.clear_messages()
	frappe.local.response["http_status_code"] = status
	return {"error": {"code": code, "message": message, **(data or {})}}


def _endpoint(method, *, retry=False, sensitive=False):
	def decorate(operation):
		@wraps(operation)
		def handle(**fields):
			frappe.flags.disable_traceback = True
			for attempt in range(3 if retry else 1):
				try:
					result = operation(**fields)
					frappe.clear_messages()
					return result
				except CashierError as exc:
					frappe.db.rollback()
					return _error(exc.code, str(exc), exc.status, exc.data)
				except NegativeStockError:
					frappe.db.rollback()
					return _error("insufficient_stock", STOCK_ERROR, 409)
				except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
					frappe.db.rollback()
					if retry and attempt < 2:
						sleep(0.04 * (attempt + 1))
						continue
					return _error("busy", "Касса занята. Повторите запрос с тем же ключом.", 409)
				except Exception as exc:
					frappe.db.rollback()
					logger = frappe.logger("retail_cashier")
					if sensitive:
						logger.error("Staff operation failed: %s (%s)", operation.__name__, type(exc).__name__)
					else:
						logger.exception("Cashier operation failed: %s", operation.__name__)
					return _error("operation_failed", "Операция не выполнена. Обратитесь к администратору.", 500)

		return frappe.whitelist(methods=[method])(handle)
	return decorate


def _fields(given, required=()):
	# The Frappe RPC router adds cmd itself.
	if (set(given) | set(frappe.form_dict or {})) - {"cmd"} != set(required):
		_fail("invalid_fields", "Переданы недопустимые или неполные параметры.")


def _scope(lock=False):
	from retail_management.store_model import ensure_active
	from retail_management import staff

	user = frappe.session.user
	owner = CASHIER_ROLE not in frappe.get_roles(user)
	companies = staff._companies() if owner else None
	if user in ("Guest", "Administrator"):
		_fail("forbidden", "Доступно только назначенному кассиру.", 403)
	if not frappe.db.get_value("User", user, "enabled", for_update=lock):
		_fail("forbidden", "Учётная запись отключена.", 403)
	assignments = frappe.get_all("POS Profile User", filters={"user": user}, pluck="parent")
	if not assignments:
		_fail("forbidden", "Сначала назначьте торговую точку.", 403)
	profiles = frappe.get_all("POS Profile", filters={"name": ["in", assignments], "disabled": 0}, pluck="name")
	if len(profiles) != 1:
		_fail("forbidden", "Кассиру должна быть назначена одна действующая касса.", 403)
	profile_name = profiles[0]
	if lock:
		selected_warehouse = frappe.db.get_value("POS Profile", profile_name, "warehouse")
		if not selected_warehouse:
			_fail("configuration", "Касса не настроена для проведения продаж.", 409)
		frappe.db.get_value("Warehouse", selected_warehouse, "name", for_update=True)
	profile = frappe.get_doc("POS Profile", profile_name, for_update=lock)
	if owner and (profile.company not in companies or not profile.retail_outlet_template):
		_fail("forbidden", "Назначьте личную кассу владельца.", 403)
	if lock and (profile.warehouse != selected_warehouse or profile.disabled or not profile.update_stock):
		_fail("configuration", "Назначение кассы изменилось. Повторите запрос.", 409)
	if not all((profile.company, profile.warehouse, profile.cost_center, profile.customer,
		profile.selling_price_list, profile.currency, profile.update_stock)):
		_fail("configuration", "Касса не настроена для проведения продаж.", 409)
	warehouse = frappe.db.get_value("Warehouse", profile.warehouse, ["company", "is_group", "disabled"],
		as_dict=True)
	center = frappe.db.get_value("Cost Center", profile.cost_center, ["company", "is_group", "disabled"],
		as_dict=True)
	prices = frappe.db.get_value("Price List", profile.selling_price_list, ["currency", "selling", "enabled"],
		as_dict=True)
	if (
		not warehouse or warehouse.company != profile.company or warehouse.is_group or warehouse.disabled
		or not center or center.company != profile.company or center.is_group or center.disabled
		or not prices or not prices.enabled or not prices.selling or prices.currency != profile.currency
		or frappe.db.get_value("Company", profile.company, "default_currency") != profile.currency
		or frappe.db.get_single_value("POS Settings", "invoice_type") != "Sales Invoice"
		or frappe.db.get_single_value("Stock Settings", "allow_negative_stock")
	):
		_fail("configuration", "Настройки кассы или склада не позволяют провести операцию.", 409)
	ensure_active(profile.warehouse, lock=lock)
	return profile


def _shift(profile, *, must_exist=True, lock=False):
	doc = frappe.qb.DocType("POS Opening Entry")
	query = (frappe.qb.from_(doc).select(doc.name, doc.user, doc.company, doc.period_start_date)
		.where((doc.status == "Open") & (doc.docstatus == 1) & (doc.pos_profile == profile.name)).limit(2))
	shifts = (query.for_update() if lock else query).run(as_dict=True)
	if not shifts and not must_exist:
		return None
	if len(shifts) != 1 or shifts[0].user != frappe.session.user or shifts[0].company != profile.company:
		_fail("shift", "Для операции нужна собственная открытая смена.", 409)
	return shifts[0]


def _product(profile, code, *, lock=False):
	from retail_management.catalog_schema import ARCHIVED

	item = frappe.db.get_value("Item", code,
		["name", "item_name", "item_group", "image", "stock_uom", "is_stock_item", "is_sales_item",
			"disabled", "has_variants", "has_serial_no", "has_batch_no", "variant_of", ARCHIVED], as_dict=True, for_update=lock)
	if (not item or item.disabled or not item.is_stock_item or not item.is_sales_item or item.has_variants
		or item.has_serial_no or item.has_batch_no or item.get(ARCHIVED)):
		_fail("item_unavailable", "Товар не найден или недоступен для продажи.", 404)
	if profile.item_groups:
		group = frappe.db.get_value("Item Group", item.item_group, ["lft", "rgt"], as_dict=True)
		parents = frappe.get_all("Item Group", filters={"name": ["in", [x.item_group for x in profile.item_groups]],
			"lft": ["<=", group.lft], "rgt": [">=", group.rgt]}, pluck="name")
		if not parents:
			_fail("item_unavailable", "Товар не найден или недоступен для продажи.", 404)
	return item


def _price(profile, item, qty):
	from retail_management.pos_pricing import rates

	rate = rates(profile, {item.name: item}, {item.name: qty}).get(item.name)
	if rate is None:
		_fail("item_unavailable", "Для товара нет действующей розничной цены.", 409)
	return rate


def _stock(profile, code, *, lock=False):
	return flt(frappe.db.get_value("Bin", {"warehouse": profile.warehouse, "item_code": code},
		"actual_qty", for_update=lock))


def _text(value, limit=140):
	if not isinstance(value, str) or not value or len(value) > limit or value.strip() != value:
		_fail("invalid_fields", "Переданы недопустимые параметры.")
	return value


def _money(value):
	if type(value) not in (float, int) or not 0 <= value <= 100_000_000 or flt(value, 2) != value:
		_fail("invalid_fields", "Укажите неотрицательную сумму с точностью до копеек.")
	return value


def _outlet_label(profile):
	from retail_management.store_model import STORE

	return frappe.db.get_value(STORE, {"warehouse": profile.warehouse}, "store_name") or (
		profile.get("retail_outlet_template") or profile.name)


def _payments(profile):
	rows = {row.name: row.type for row in frappe.get_all("Mode of Payment",
		filters={"name": ["in", [row.mode_of_payment for row in profile.payments]], "enabled": 1},
		fields=["name", "type"])}
	return [{"name": row.mode_of_payment, "cash": rows[row.mode_of_payment] == "Cash", "default": bool(row.default)}
		for row in profile.payments if row.mode_of_payment in rows]


@_endpoint("GET")
def context(**fields):
	from retail_management.register import limit

	_fields(fields)
	profile = _scope()
	shift = _shift(profile, must_exist=False)
	user = frappe.session.user
	payments = _payments(profile)
	return {"price_limit": limit(profile), "outlet": profile.get("retail_outlet_template") or profile.name,
		"outlet_label": _outlet_label(profile),
		"cashier": frappe.db.get_value("User", user, "full_name"), "currency": profile.currency,
		"payments": [mode["name"] for mode in payments], "payment_options": payments,
		"shift": shift.name if shift else None, "opened_at": shift.period_start_date if shift else None,
		"device_scope": _hash([user, profile.company, profile.warehouse, profile.name])}


@_endpoint("GET")
def lookup(**fields):
	from retail_management.barcodes import registered_parent
	from retail_management.pos import product_cards

	_fields(fields, ("query",))
	profile = _scope()
	query = _text(fields["query"])
	item = _product(profile, registered_parent(query) or query)
	return product_cards(profile, [item], prices={item.name: _price(profile, item, 1)})[0]


@_endpoint("GET")
def search(**fields):
	from retail_management.pos import search_products

	_fields(fields, ("query", "page"))
	return search_products(_scope(), _text(fields["query"]), fields["page"])


@_endpoint("POST", retry=True)
def open_shift(**fields):
	_fields(fields, ("opening", "cash_mode") if "cash_mode" in fields else ("opening",))
	profile = _scope(lock=True)
	opening = _money(fields["opening"])
	if shift := _shift(profile, must_exist=False, lock=True):
		return {"shift": shift.name}
	payments = _payments(profile)
	cash = [mode for mode in payments if mode["cash"]]
	mode = fields.get("cash_mode") or next((mode["name"] for mode in cash if mode["default"]),
		cash[0]["name"] if len(cash) == 1 else None)
	if not payments or (mode and mode not in {row["name"] for row in cash}) or (opening and not mode):
		_fail("invalid_payment", "Выберите назначенный наличный способ для начальной суммы.")
	doc = frappe.get_doc({
		"doctype": "POS Opening Entry", "company": profile.company, "pos_profile": profile.name,
		"user": frappe.session.user, "posting_date": getdate(), "period_start_date": now_datetime(),
		"balance_details": [{"mode_of_payment": mode or payments[0]["name"], "opening_amount": opening}],
	})
	doc.insert(ignore_permissions=True).submit()
	return {"shift": doc.name}


@_endpoint("POST", retry=True)
def close_shift(**fields):
	_fields(fields, ("counted", "shift") if "shift" in fields else ("counted",))
	profile = _scope(lock=True)
	if fields.get("shift"):
		opening = frappe.db.get_value("POS Opening Entry", {"name": _text(fields["shift"]),
			"company": profile.company, "pos_profile": profile.name, "user": frappe.session.user,
			"docstatus": 1}, ["name", "status", "pos_closing_entry"], as_dict=True, for_update=True)
		if not opening:
			_fail("forbidden", "Смена недоступна.", 403)
		if opening.status == "Closed" and opening.pos_closing_entry:
			return {"shift": opening.name, "closed": True}
		shift = _shift(profile, lock=True)
		if shift.name != opening.name:
			_fail("shift", "Выбранная смена уже не действует.", 409)
	else:
		shift = _shift(profile, lock=True)
	return _close_opening(shift.name, profile.name, fields["counted"])


@_endpoint("GET")
def closing_preview(**fields):
	from retail_management.pos import shift_summary

	_fields(fields)
	profile = _scope()
	return shift_summary(profile, _shift(profile))


def _close_opening(shift, profile_name, counted):
	from retail_management.returns import settlement_totals

	profile = frappe.get_doc("POS Profile", profile_name)
	if not isinstance(counted, dict) or set(counted) - {p.mode_of_payment for p in profile.payments}:
		_fail("invalid_fields", "Укажите суммы по назначенным способам оплаты.")
	cash_modes = {row["name"] for row in _payments(profile) if row["cash"]}
	for mode, amount in counted.items():
		_money(-amount if mode not in cash_modes and type(amount) in (int, float) and amount < 0 else amount)
	# The standard closing factory reads Sales Invoice and updates the linked opening.
	# Elevate only for the authorized, server-selected opening; restore the cashier immediately.
	session_user = frappe.session.user
	with _posting_permissions():
		opening = frappe.get_doc("POS Opening Entry", shift)
		doc = make_closing_entry_from_opening(opening)
		current = build_invoice_query("Sales Invoice", opening.user, profile_name,
			doc.period_start_date, doc.period_end_date).for_update().run(as_dict=True)
		if {row.name for row in current} != {row.sales_invoice for row in doc.sales_invoices}:
			_fail("busy", "За время сверки появилась продажа. Обновите данные смены.", 409)
		reconciliation = {row.mode_of_payment: row for row in doc.payment_reconciliation}
		for balance in opening.balance_details:
			mode = balance.mode_of_payment
			owned = reconciliation.get(mode)
			if owned is None and balance.opening_amount:
				owned = doc.append("payment_reconciliation", {"mode_of_payment": mode, "expected_amount": 0})
				reconciliation[mode] = owned
			if owned is not None:
				owned.opening_amount = flt(balance.opening_amount, 2)
				owned.expected_amount = flt(owned.expected_amount + owned.opening_amount, 2)
		for mode, amounts in settlement_totals(shift, lock=True).items():
			owned = reconciliation.get(mode)
			if owned is None:
				owned = doc.append("payment_reconciliation", {"mode_of_payment": mode, "expected_amount": 0})
				reconciliation[mode] = owned
			owned.expected_amount = flt(owned.expected_amount + amounts["receipts"] - amounts["refunds"], 2)
		if not reconciliation.keys() <= counted.keys():
			_fail("invalid_fields", "Укажите фактические суммы по всем использованным способам оплаты.")
		for row in doc.payment_reconciliation:
			row.closing_amount = counted[row.mode_of_payment]
			row.difference = flt(row.closing_amount - row.expected_amount, 2)
		doc.owner = session_user
		doc.creation = doc.modified = now_datetime()
		doc.modified_by = session_user
		doc.flags.keep_user_and_timestamp = True
		doc.insert().submit()
	return {"shift": shift, "closed": True}


def _canonical(fields):
	key = fields["key"]
	if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
		_fail("invalid_key", "Укажите ключ операции длиной от 16 до 80 символов.")
	return key, _text(fields["payment"]), _basket(fields["items"])


def _basket(items):
	if not isinstance(items, list) or not 1 <= len(items) <= 40:
		_fail("invalid_items", "Добавьте от 1 до 40 позиций.")
	basket = {}
	for line in items:
		if not isinstance(line, dict) or set(line) != {"sku", "qty"}:
			_fail("invalid_items", "В позиции допустимы только артикул и количество.")
		code = _text(line["sku"])
		qty = line["qty"]
		if type(qty) is not int or not 1 <= qty <= 1000 or code in basket:
			_fail("invalid_items", "Укажите целое количество и уникальный артикул для каждой позиции.")
		basket[code] = qty
	return sorted(basket.items())


def _hash(value):
	return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@contextmanager
def _posting_permissions():
	"""Use core posting permissions without attaching them to the authenticated session."""
	session = frappe.local.session
	frappe.local.session = frappe._dict(session)
	try:
		frappe.set_user("Administrator")
		yield
	finally:
		frappe.set_user(session.user)
		frappe.local.session = session


def _post_invoice(doc, payment):
	stamp = now_datetime()
	doc.update({"owner": frappe.session.user, "modified_by": frappe.session.user,
		"creation": stamp, "modified": stamp})
	doc.flags.keep_user_and_timestamp = True
	doc.flags.retail_discount = bool(doc.retail_discount_request or doc.retail_manual_prices)
	with _posting_permissions():
		# Checkout has already populated the native defaults and calculated the approved totals.
		selected = next((row for row in doc.payments if row.mode_of_payment == payment), None)
		if selected is None:
			_fail("configuration", "Способ оплаты не настроен для проведения.", 409)
		selected.amount = doc.rounded_total or doc.grand_total
		doc.set("payments", [selected])
		doc.insert().submit()
	return doc


def _prepare_invoice(doc):
	doc.ignore_pricing_rule = 1
	doc.set_missing_values()
	doc.calculate_taxes_and_totals()
	return doc


@_endpoint("POST")
def restore(**fields):
	from retail_management.pos import product_cards

	_fields(fields, ("items",))
	profile = _scope()
	basket = _basket(fields["items"])
	items = []
	for code, qty in basket:
		try:
			items.append(_product(profile, code))
		except CashierError as exc:
			if exc.code != "item_unavailable":
				raise
	return {"rows": product_cards(profile, items)}


@_endpoint("POST", retry=True)
def quote(**fields):
	from retail_management.pos import create_quote

	_fields(fields, ("key", "payment", "items", *(["prices"] if "prices" in fields else [])))
	return create_quote(_scope(lock=True), *_canonical(fields), prices=fields.get("prices"))


@_endpoint("POST", retry=True)
def sale(**fields):
	from retail_management.pos import complete_sale

	new = "quote" in fields or "received" in fields
	_fields(fields, ("key", "payment", "items", "quote", "received", *(["prices"] if "prices" in fields else [])) if new else ("key", "payment", "items"))
	key, payment, basket = _canonical(fields)
	return complete_sale(_scope(lock=True), key, payment, basket, fields, _post_invoice)


@_endpoint("POST", retry=True)
def status(**fields):
	from retail_management.pos import sale_scope

	_fields(fields, ("key",))
	profile = _scope(lock=True)
	key = fields["key"]
	if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
		_fail("invalid_key", "Проверьте ключ операции.")
	result = frappe.db.get_value(REQUEST, sale_scope(profile, key), "result_json", for_update=True)
	return {"state": "complete", "result": json.loads(result)} if result else {"state": "unknown"}


@_endpoint("GET")
def history(**fields):
	from retail_management.pos import sale_history

	_fields(fields, ("shift", "page"))
	return sale_history(_scope(), fields["shift"], fields["page"])


@_endpoint("GET")
def shifts(**fields):
	from retail_management.pos import shift_history

	_fields(fields, ("page",))
	return shift_history(_scope(), fields["page"])


@_endpoint("GET")
def receipt(**fields):
	from retail_management.pos import own_receipt

	_fields(fields, ("sale",))
	return own_receipt(_scope(), fields["sale"])


@_endpoint("GET")
def sales(**fields):
	_fields(fields)
	profile = _scope()
	shift = _shift(profile)
	rows = frappe.get_all("Sales Invoice", filters={"owner": frappe.session.user, "company": profile.company,
		"pos_profile": profile.name, "docstatus": 1, "is_created_using_pos": 1, "is_return": 0,
		"posting_date": [">=", getdate(shift.period_start_date)], "pos_closing_entry": ["is", "not set"]},
		fields=["name", "posting_date", "posting_time", "rounded_total", "grand_total", "currency"],
		order_by="posting_date desc, posting_time desc", limit=100)
	return [{"sale": row.name, "total": row.rounded_total or row.grand_total, "currency": row.currency}
		for row in rows if get_datetime(f"{row.posting_date} {row.posting_time}") >= shift.period_start_date]


@_endpoint("GET")
def shift_totals(**fields):
	from retail_management.pos import shift_summary

	_fields(fields)
	profile = _scope()
	return shift_summary(profile, _shift(profile))
