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
	get_session_invoices,
	make_closing_entry_from_opening,
)
from erpnext.stock.get_item_details import get_price_list_rate_for
from erpnext.stock.stock_ledger import NegativeStockError

from retail_management.cashier_access import CASHIER_ROLE

REQUEST = "Retail Sale Request"
STOCK_ERROR = "На этой торговой точке недостаточно товара."


class CashierError(Exception):
	def __init__(self, code, message, status=400):
		super().__init__(message)
		self.code, self.status = code, status


def _fail(code, message, status=400):
	raise CashierError(code, message, status)


def _error(code, message, status):
	frappe.clear_messages()
	frappe.local.response["http_status_code"] = status
	return {"error": {"code": code, "message": message}}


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
					return _error(exc.code, str(exc), exc.status)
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

	user = frappe.session.user
	if user in ("Guest", "Administrator") or CASHIER_ROLE not in frappe.get_roles(user):
		_fail("forbidden", "Доступно только назначенному кассиру.", 403)
	if not frappe.db.get_value("User", user, "enabled", for_update=lock):
		_fail("forbidden", "Учётная запись отключена.", 403)
	assignments = frappe.get_all("POS Profile User", filters={"user": user}, pluck="parent")
	profiles = frappe.get_all("POS Profile", filters={"name": ["in", assignments], "disabled": 0}, pluck="name")
	if len(profiles) != 1:
		_fail("forbidden", "Кассиру должна быть назначена одна действующая касса.", 403)
	profile = frappe.get_doc("POS Profile", profiles[0])
	if not all((profile.company, profile.warehouse, profile.cost_center, profile.customer,
		profile.selling_price_list, profile.currency, profile.update_stock)):
		_fail("configuration", "Касса не настроена для проведения продаж.", 409)
	if lock:
		frappe.db.get_value("Warehouse", profile.warehouse, "name", for_update=True)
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


def _shift(profile, *, must_exist=True):
	shifts = frappe.get_all("POS Opening Entry", filters={"status": "Open", "docstatus": 1,
		"pos_profile": profile.name}, fields=["name", "user", "company", "period_start_date"], limit=2)
	if not shifts and not must_exist:
		return None
	if len(shifts) != 1 or shifts[0].user != frappe.session.user or shifts[0].company != profile.company:
		_fail("shift", "Для операции нужна собственная открытая смена.", 409)
	return shifts[0]


def _product(profile, code):
	from retail_management.catalog_schema import ARCHIVED

	item = frappe.db.get_value("Item", code,
		["name", "item_name", "item_group", "image", "stock_uom", "is_stock_item", "is_sales_item",
			"disabled", "has_variants", "has_serial_no", "has_batch_no", "variant_of", ARCHIVED], as_dict=True)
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
	rate = get_price_list_rate_for(frappe._dict(
		price_list=profile.selling_price_list, customer=profile.customer, stock_uom=item.stock_uom,
		uom=item.stock_uom, qty=qty, transaction_date=getdate(),
	), item.name)
	if not rate or rate <= 0:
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


@_endpoint("GET")
def context(**fields):
	from retail_management.store_model import STORE

	_fields(fields)
	profile = _scope()
	shift = _shift(profile, must_exist=False)
	outlet = profile.get("retail_outlet_template") or profile.name
	label = frappe.db.get_value(STORE, {"warehouse": profile.warehouse}, "store_name")
	return {"outlet": outlet, "outlet_label": label or outlet, "currency": profile.currency,
		"payments": [row.mode_of_payment for row in profile.payments], "shift": shift.name if shift else None}


@_endpoint("GET")
def lookup(**fields):
	_fields(fields, ("query",))
	profile = _scope()
	query = _text(fields["query"])
	# Use exact SKU or barcode. No free-form filters, field lists or warehouse parameters.
	from retail_management.barcodes import registered_parent

	code = registered_parent(query) or query
	item = _product(profile, code)
	attrs = frappe.get_all("Item Variant Attribute", filters={"parent": code, "parenttype": "Item"},
		fields=["attribute", "attribute_value"])
	from retail_management.catalog_photos import approved_urls

	fallback = frappe.db.get_value("Item", item.variant_of, "image") if item.variant_of else None
	approved = approved_urls((item.image, fallback))
	photo = next((url for url in (item.image, fallback) if url in approved), None)
	return {"sku": code, "name": item.item_name, "category": item.item_group, "photo": photo,
		"attributes": attrs, "barcodes": frappe.get_all("Item Barcode", filters={"parent": code},
			pluck="barcode"), "price": _price(profile, item, 1), "currency": profile.currency,
		"available": max(0, _stock(profile, code))}


@_endpoint("POST", retry=True)
def open_shift(**fields):
	_fields(fields, ("opening",))
	profile = _scope(lock=True)
	opening = _money(fields["opening"])
	if shift := _shift(profile, must_exist=False):
		return {"shift": shift.name}
	mode = next((row.mode_of_payment for row in profile.payments if row.default), None)
	if not mode:
		_fail("configuration", "Укажите способ оплаты по умолчанию для кассы.", 409)
	doc = frappe.get_doc({
		"doctype": "POS Opening Entry", "company": profile.company, "pos_profile": profile.name,
		"user": frappe.session.user, "posting_date": getdate(), "period_start_date": now_datetime(),
		"balance_details": [{"mode_of_payment": mode, "opening_amount": opening}],
	})
	doc.insert(ignore_permissions=True).submit()
	return {"shift": doc.name}


@_endpoint("POST", retry=True)
def close_shift(**fields):
	_fields(fields, ("counted",))
	profile = _scope(lock=True)
	shift = _shift(profile)
	return _close_opening(shift.name, profile.name, fields["counted"])


def _close_opening(shift, profile_name, counted):
	profile = frappe.get_doc("POS Profile", profile_name)
	if not isinstance(counted, dict) or set(counted) - {p.mode_of_payment for p in profile.payments}:
		_fail("invalid_fields", "Укажите суммы по назначенным способам оплаты.")
	for amount in counted.values():
		_money(amount)
	# The standard closing factory reads Sales Invoice and updates the linked opening.
	# Elevate only for the authorized, server-selected opening; restore the cashier immediately.
	session_user = frappe.session.user
	with _posting_permissions():
		opening = frappe.get_doc("POS Opening Entry", shift)
		doc = make_closing_entry_from_opening(opening)
		if not set(row.mode_of_payment for row in doc.payment_reconciliation) <= counted.keys():
			_fail("invalid_fields", "Укажите фактические суммы по всем использованным способам оплаты.")
		for row in doc.payment_reconciliation:
			row.closing_amount = counted[row.mode_of_payment]
		doc.owner = session_user
		doc.creation = doc.modified = now_datetime()
		doc.modified_by = session_user
		doc.flags.keep_user_and_timestamp = True
		doc.insert().submit()
	return {"shift": shift, "closed": True}


def _canonical(fields):
	_fields(fields, ("key", "payment", "items"))
	key = fields["key"]
	if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
		_fail("invalid_key", "Укажите ключ операции длиной от 16 до 80 символов.")
	payment = _text(fields["payment"])
	items = fields["items"]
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
	return key, payment, sorted(basket.items())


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
	with _posting_permissions():
		doc.set_missing_values()
		doc.ignore_pricing_rule = 1
		doc.calculate_taxes_and_totals()
		selected = next((row for row in doc.payments if row.mode_of_payment == payment), None)
		if selected is None:
			_fail("configuration", "Способ оплаты не настроен для проведения.", 409)
		selected.amount = doc.rounded_total or doc.grand_total
		doc.set("payments", [selected])
		doc.insert().submit()
	return doc


@_endpoint("POST", retry=True)
def sale(**fields):
	key, payment, basket = _canonical(fields)
	profile = _scope(lock=True)
	scope = _hash([frappe.session.user, profile.company, profile.warehouse, key])
	fingerprint = _hash([payment, basket])
	prior = frappe.db.get_value(REQUEST, scope, ["fingerprint", "result_json"], as_dict=True, for_update=True)
	if prior:
		if prior.fingerprint != fingerprint:
			_fail("key_conflict", "Этот ключ уже использован для другой корзины или оплаты.", 409)
		return json.loads(prior.result_json)
	if getdate(_shift(profile).period_start_date) != getdate():
		_fail("shift", "Закройте смену за прошлый день и откройте новую.", 409)
	if payment not in {row.mode_of_payment for row in profile.payments}:
		_fail("invalid_payment", "Этот способ оплаты не разрешён для кассы.")
	lines = []
	for code, qty in basket:
		item = _product(profile, code)
		if _stock(profile, code, lock=True) < qty:
			_fail("insufficient_stock", STOCK_ERROR, 409)
		lines.append({"item_code": code, "qty": qty, "uom": item.stock_uom,
			"warehouse": profile.warehouse, "cost_center": profile.cost_center, "rate": _price(profile, item, qty)})
	doc = frappe.get_doc({
		"doctype": "Sales Invoice", "company": profile.company, "customer": profile.customer,
		"currency": profile.currency, "selling_price_list": profile.selling_price_list,
		"pos_profile": profile.name, "is_pos": 1, "is_created_using_pos": 1, "update_stock": 1,
		"cost_center": profile.cost_center, "items": lines,
	})
	doc = _post_invoice(doc, payment)

	# Fail closed if a profile rule, extension, or item default changed a security-sensitive field.
	if (
		doc.company != profile.company or doc.pos_profile != profile.name or doc.owner != frappe.session.user
		or not doc.update_stock or doc.is_return or doc.discount_amount
		or doc.selling_price_list != profile.selling_price_list or doc.currency != profile.currency
		or len(doc.payments) != 1 or doc.payments[0].mode_of_payment != payment
		or len(doc.items) != len(lines)
		or any(
			row.item_code != line["item_code"] or row.stock_qty != line["qty"]
			or row.warehouse != profile.warehouse or row.cost_center != profile.cost_center
			or row.rate != flt(line["rate"], row.precision("rate")) or row.discount_amount or row.discount_percentage
			for row, line in zip(doc.items, lines, strict=True)
		)
	):
		_fail("configuration", "Настройки продажи не совпадают с утверждёнными параметрами кассы.", 409)
	result = {"sale": doc.name, "total": doc.rounded_total or doc.grand_total, "currency": doc.currency}
	record = frappe.get_doc({"doctype": REQUEST, "name": scope, "fingerprint": fingerprint,
		"invoice": doc.name, "result_json": json.dumps(result)})
	record.flags.name_set = True
	record.insert(ignore_permissions=True)
	return json.loads(record.result_json)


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
	_fields(fields)
	profile = _scope()
	shift = _shift(profile)
	invoices = get_session_invoices(shift.period_start_date, now_datetime(), profile.name, frappe.session.user)
	return {"sales_count": sum(not row.is_return for row in invoices),
		"total": sum(row.grand_total for row in invoices), "currency": profile.currency}
