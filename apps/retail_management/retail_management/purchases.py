"""Receipt, invoice, payment and supplier-return transactions using ERPNext."""

import json
import re

import frappe
from frappe.utils import flt, getdate, now_datetime
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.purchase_invoice.mapper import make_debit_note
from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_invoice, make_purchase_return

from retail_management import purchase_access, suppliers
from retail_management.cashier import _endpoint, _fail, _fields, _hash, _money, _posting_permissions, _text
from retail_management.catalog import _input
from retail_management.catalog_schema import ARCHIVED as ITEM_ARCHIVED
from retail_management.purchase_schema import ARCHIVED
from retail_management.store_model import STORE

REQUEST = "Retail Purchase Request"


def _date(value):
	if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
		_fail("invalid_date", "Укажите дату документа.")
	try:
		date = getdate(value)
	except (ValueError, frappe.ValidationError):
		_fail("invalid_date", "Проверьте дату документа.")
	if date > getdate():
		_fail("invalid_date", "Дата документа не может быть в будущем.")
	return date


def _store(company, store, *, lock=False):
	row = frappe.db.get_value(STORE, {"company": company, "name": _text(store)},
		["name", "warehouse", "cost_center", "active"], as_dict=True)
	if not row:
		_fail("forbidden", "Торговая точка недоступна.", 403)
	if lock:
		warehouse = frappe.db.get_value("Warehouse", row.warehouse,
			["company", "disabled", "is_group"], as_dict=True, for_update=True)
		if not warehouse or warehouse.company != company or warehouse.disabled or warehouse.is_group:
			_fail("configuration", "Проверьте склад торговой точки.", 409)
		row = frappe.db.get_value(STORE, row.name,
			["name", "warehouse", "cost_center", "active"], as_dict=True, for_update=True)
	return row


def _receipt(company, name, *, lock=False):
	name = _text(name)
	if not frappe.db.get_value("Purchase Receipt", {"name": name, "company": company}, "name", for_update=lock):
		_fail("forbidden", "Поступление недоступно.", 403)
	return frappe.get_doc("Purchase Receipt", name)


def _receipt_store(doc, *, lock=False):
	warehouses = {row.warehouse for row in doc.items}
	if len(warehouses) != 1:
		_fail("native_workflow", "Документ с несколькими складами обработайте в ERPNext.", 409)
	store = frappe.db.get_value(STORE, {"company": doc.company, "warehouse": warehouses.pop()})
	if not store:
		_fail("forbidden", "Склад не связан с торговой точкой организации.", 403)
	return _store(doc.company, store, lock=lock)


def _id(company, key, operation, data, *, namespace=None):
	if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
		_fail("invalid_key", "Передайте ключ операции длиной от 16 до 80 символов.")
	scope = [frappe.session.user, company, key]
	if namespace:
		scope.insert(0, namespace)
	return _hash(scope), _hash([operation, data])


def _previous(identity):
	name, fingerprint = identity
	row = frappe.db.get_value(REQUEST, name, ["fingerprint", "result_json"], as_dict=True, for_update=True)
	if row:
		if row.fingerprint != fingerprint:
			_fail("key_conflict", "Ключ уже использован для другой операции или других данных.", 409)
		return json.loads(row.result_json)


def _remember(identity, result):
	name, fingerprint = identity
	doc = frappe.get_doc({"doctype": REQUEST, "name": name, "fingerprint": fingerprint,
		"result_json": json.dumps(result)})
	doc.flags.name_set = True
	try:
		doc.insert(ignore_permissions=True)
	except frappe.DuplicateEntryError as exc:
		# Roll back stock, invoice and payment together before retrying against the committed key.
		raise frappe.QueryDeadlockError("Concurrent purchase request") from exc
	return result


def _save(doc, *, submit=False):
	actor = frappe.session.user
	# Internal mapping and submit need stock/account permissions for a server-selected document.
	with _posting_permissions():
		if doc.is_new():
			doc.owner = doc.modified_by = actor
			doc.creation = doc.modified = now_datetime()
			doc.flags.keep_user_and_timestamp = True
		doc.save()
		if submit:
			doc.submit()
	return doc


def _qty(value):
	if type(value) is not int or not 1 <= value <= 1_000_000:
		_fail("invalid_qty", "Укажите количество целых штук от 1 до 1 000 000.")
	return value


def _lines(rows, store):
	if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
		_fail("invalid_items", "Укажите от 1 до 100 товарных позиций.")
	basket = {}
	for row in rows:
		if not isinstance(row, dict) or set(row) != {"sku", "qty", "price"}:
			_fail("invalid_items", "Для строки обязательны артикул, количество и закупочная цена.")
		code = _text(row["sku"])
		if code in basket:
			_fail("duplicate_item", "Объедините строки одного артикула.")
		basket[code] = (_qty(row["qty"]), _money(row["price"]))
	items = frappe.get_all("Item", filters={"name": ["in", list(basket)]},
		fields=["name", "stock_uom", "disabled", "has_variants", "is_stock_item", "is_purchase_item",
			"has_serial_no", "has_batch_no", ITEM_ARCHIVED])
	products = {item.name: item for item in items}
	result = []
	for code, (qty, price) in sorted(basket.items()):
		item = products.get(code)
		if not item or item.disabled or item.get(ITEM_ARCHIVED) or item.has_variants or not (
			item.is_stock_item and item.is_purchase_item
		) or item.has_serial_no or item.has_batch_no:
			_fail("invalid_item", f"Артикул {code} недоступен для простой закупки.", 409)
		if price <= 0:
			_fail("invalid_price", "Закупочная цена должна быть больше нуля.")
		result.append({"item_code": code, "qty": qty, "received_qty": qty, "rejected_qty": 0,
			"rate": price, "warehouse": store.warehouse, "cost_center": store.cost_center,
			"uom": item.stock_uom, "stock_uom": item.stock_uom, "conversion_factor": 1})
	return result


def _editable(doc):
	return (doc.docstatus == 0 and not doc.is_return and not any(
		row.purchase_order or row.rejected_qty or row.serial_and_batch_bundle or row.conversion_factor != 1
		for row in doc.items
	))


def _bill_values(number, date):
	return _input(number, 100), _date(date)


def _invoice_names(receipt):
	invoice = frappe.qb.DocType("Purchase Invoice")
	line = frappe.qb.DocType("Purchase Invoice Item")
	return (frappe.qb.from_(invoice).join(line).on(line.parent == invoice.name).select(invoice.name)
		.where((invoice.company == receipt.company) & (invoice.supplier == receipt.supplier)
			& (invoice.docstatus < 2) & (invoice.is_return == 0) & (line.purchase_receipt == receipt.name))
		.distinct().run(pluck=True))


def _make_invoice(doc, store, number, bill_date):
	if _invoice_names(doc):
		_fail("already_billed", "Для поступления уже существует финансовый документ.", 409)
	with _posting_permissions():
		invoice = make_purchase_invoice(doc.name, args={"merge_taxes": True})
	invoice.update_stock = 0
	invoice.is_paid = 0
	invoice.bill_no = number
	invoice.bill_date = bill_date
	invoice.posting_date = max(doc.posting_date, bill_date)
	invoice.due_date = max(getdate(invoice.due_date), invoice.posting_date)
	invoice.cost_center = store.cost_center
	return _save(invoice, submit=True)


def _mode_account(name, company, currency):
	mode = frappe.db.get_value("Mode of Payment", {"name": _text(name), "enabled": 1}, ["name", "type"],
		as_dict=True)
	account = frappe.db.get_value("Mode of Payment Account", {"parent": name, "company": company,
		"parenttype": "Mode of Payment"}, "default_account") if mode else None
	values = frappe.db.get_value("Account", account, ["account_type", "account_currency", "company",
		"disabled", "is_group"], as_dict=True) if account else None
	if (not values or values.disabled or values.is_group or values.company != company
		or values.account_currency != currency or values.account_type not in ("Cash", "Bank")):
		_fail("configuration", "Укажите настроенный способ оплаты со счётом этой организации в её валюте.", 409)
	return account, mode.type, values.account_type


@_endpoint("GET")
def options(**fields):
	_fields(fields, ("company",))
	companies = purchase_access.companies()
	company = purchase_access.company(fields["company"]) if fields["company"] else companies[0]
	currency = frappe.db.get_value("Company", company, "default_currency")
	mode = frappe.qb.DocType("Mode of Payment")
	child = frappe.qb.DocType("Mode of Payment Account")
	account = frappe.qb.DocType("Account")
	modes = (frappe.qb.from_(mode).join(child).on(child.parent == mode.name).join(account)
		.on(account.name == child.default_account).select(mode.name, mode.type)
		.where((mode.enabled == 1) & (child.company == company) & (account.company == company)
			& (account.account_currency == currency) & account.account_type.isin(["Cash", "Bank"])
			& (account.disabled == 0) & (account.is_group == 0)).orderby(mode.name).run(as_dict=True))
	return {"company": company, "companies": companies, "currency": currency, "today": getdate(),
		"stores": frappe.get_all(STORE, filters={"company": company},
			fields=["name", "store_name", "warehouse", "active"], order_by="store_name"),
		"modes": modes, "categories": frappe.get_all("Item Group", pluck="name", order_by="name")}


def _make_payment(invoice, amount, mode, ref, date):
	outstanding = flt(invoice.outstanding_amount, 2)
	currency = frappe.db.get_value("Company", invoice.company, "default_currency")
	if invoice.docstatus != 1 or invoice.is_return or invoice.invoice_is_blocked() or invoice.currency != currency:
		_fail("invalid_invoice", "Счёт недоступен для простой оплаты.", 409)
	if invoice.party_account_currency != currency or not 0 < amount <= outstanding:
		_fail("overpayment", "Сумма оплаты должна быть положительной и не больше остатка задолженности.", 409)
	if date < invoice.posting_date:
		_fail("invalid_date", "Дата оплаты не может предшествовать дате счёта.")
	account, kind, account_type = _mode_account(mode, invoice.company, currency)
	if (kind == "Bank" or account_type == "Bank") and not ref:
		_fail("invalid_reference", "Для банковской оплаты укажите ссылку или номер платежа.")
	with _posting_permissions():
		payment = get_payment_entry("Purchase Invoice", invoice.name, bank_account=account,
			reference_date=date, payment_type="Pay")
	if len(payment.references) != 1 or payment.deductions:
		_fail("native_workflow", "График платежей или скидки обработайте в штатном ERPNext.", 409)
	if payment.paid_from != account or payment.paid_to != invoice.credit_to:
		_fail("configuration", "Проверьте платёжный и расчётный счета.", 409)
	payment.references[0].allocated_amount = amount
	payment.update({"paid_amount": amount, "received_amount": amount, "mode_of_payment": mode,
		"reference_no": ref or None, "reference_date": date, "posting_date": date})
	return _save(payment, submit=True)


def _payment_values(value):
	if not isinstance(value, dict) or set(value) != {"amount", "mode", "reference", "date"}:
		_fail("invalid_payment", "Укажите сумму, способ, дату и при необходимости номер оплаты.")
	return (_money(value["amount"]), _text(value["mode"]), _input(value["reference"], 100, optional=True),
		_date(value["date"]))


@_endpoint("POST", retry=True)
def save_receipt(**fields):
	_fields(fields, ("company", "store", "receipt", "version", "supplier", "date", "delivery_note",
		"items", "action", "bill", "payment", "key"))
	company = purchase_access.company(fields["company"])
	store = _store(company, fields["store"], lock=True)
	identity = _id(company, fields["key"], "receipt", {k: v for k, v in fields.items() if k != "key"})
	if result := _previous(identity):
		return result
	action = fields["action"]
	if action not in ("draft", "receive") or not store.active:
		_fail("invalid_action", "Выберите действующую точку и допустимое действие.", 409)
	payment, bill = fields["payment"], fields["bill"]
	if (action == "draft" and (bill is not None or payment is not None)) or (payment is not None and bill is None):
		_fail("invalid_payment", "Счёт и оплату можно оформить только при проведении поступления.")
	if bill is not None and (not isinstance(bill, dict) or set(bill) != {"number", "date"}):
		_fail("invalid_bill", "Укажите номер и дату счёта поставщика.")
	bill_args = _bill_values(bill["number"], bill["date"]) if bill is not None else None
	payment_args = _payment_values(payment) if payment is not None else None
	date = _date(fields["date"])
	supplier = suppliers._supplier(fields["supplier"], lock=True)
	if frappe.db.get_value("Supplier", supplier.name, "is_internal_supplier"):
		_fail("invalid_supplier", "Внутреннего поставщика обработайте штатным документом ERPNext.", 409)
	if supplier.disabled or supplier.get(ARCHIVED):
		_fail("supplier_archived", "Поставщик архивирован или отключён.", 409)
	if fields["receipt"]:
		doc = _receipt(company, fields["receipt"], lock=True)
		if (not _editable(doc) or _receipt_store(doc).name != store.name
			or str(doc.modified) != fields["version"]):
			_fail("changed", "Черновик изменился. Откройте документ заново.", 409)
	else:
		doc = frappe.new_doc("Purchase Receipt")
	doc.update({"company": company, "supplier": supplier.name, "set_warehouse": store.warehouse,
		"posting_date": date, "posting_time": now_datetime().time(),
		"set_posting_time": 1, "supplier_delivery_note": _input(fields["delivery_note"], 100, optional=True),
		"currency": frappe.db.get_value("Company", company, "default_currency"), "conversion_rate": 1,
		"items": _lines(fields["items"], store)})
	_save(doc, submit=action == "receive")
	invoice = _make_invoice(doc, store, *bill_args) if bill_args else None
	paid = _make_payment(invoice, *payment_args) if payment_args else None
	return _remember(identity, {"receipt": doc.name, "invoice": invoice.name if invoice else None,
		"payment": paid.name if paid else None})


@_endpoint("POST", retry=True)
def invoice(**fields):
	_fields(fields, ("company", "receipt", "number", "date", "key"))
	company = purchase_access.company(fields["company"])
	doc = _receipt(company, fields["receipt"])
	store = _receipt_store(doc, lock=True)
	doc = _receipt(company, doc.name, lock=True)
	identity = _id(company, fields["key"], "invoice", [doc.name, fields["number"], fields["date"]])
	if result := _previous(identity):
		return result
	if doc.docstatus != 1 or doc.is_return:
		_fail("invalid_receipt", "Сначала проведите исходное поступление.", 409)
	created = _make_invoice(doc, store, *_bill_values(fields["number"], fields["date"]))
	return _remember(identity, {"invoice": created.name})


@_endpoint("POST", retry=True)
def pay(**fields):
	_fields(fields, ("company", "receipt", "invoice", "payment", "key"))
	company = purchase_access.company(fields["company"])
	receipt = _receipt(company, fields["receipt"], lock=True)
	_receipt_store(receipt)
	if receipt.docstatus != 1 or receipt.is_return or fields["invoice"] not in _invoice_names(receipt):
		_fail("forbidden", "Счёт не связан с проведённым поступлением.", 403)
	invoice = frappe.db.get_value("Purchase Invoice", fields["invoice"], "name", for_update=True)
	identity = _id(company, fields["key"], "payment", [receipt.name, invoice, fields["payment"]])
	if result := _previous(identity):
		return result
	financial = frappe.get_doc("Purchase Invoice", invoice)
	if {row.purchase_receipt for row in financial.items} != {receipt.name}:
		_fail("native_workflow", "Счёт по нескольким поступлениям оплатите в ERPNext.", 409)
	created = _make_payment(financial, *_payment_values(fields["payment"]))
	return _remember(identity, {"payment": created.name})


def _previous_returns(doc):
	line = frappe.qb.DocType("Purchase Receipt Item")
	receipt = frappe.qb.DocType("Purchase Receipt")
	from frappe.query_builder.functions import Sum

	rows = (frappe.qb.from_(line).join(receipt).on(line.parent == receipt.name)
		.select(line.purchase_receipt_item, Sum(line.qty).as_("qty"))
		.where((receipt.return_against == doc.name) & (receipt.docstatus == 1))
		.groupby(line.purchase_receipt_item).run(as_dict=True))
	return {row.purchase_receipt_item: -row.qty for row in rows}


def _return_quantities(receipt, rows, store):
	if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
		_fail("invalid_items", "Выберите позиции для возврата.")
	original = {row.name: row for row in receipt.items}
	previous = _previous_returns(receipt)
	result, stock = {}, {}
	for row in rows:
		if not isinstance(row, dict) or set(row) != {"row", "qty"} or not isinstance(row["row"], str):
			_fail("invalid_items", "Проверьте строки возврата.")
		name = row["row"]
		qty = _qty(row["qty"])
		item = original.get(name)
		if (not item or name in result or item.conversion_factor != 1 or item.uom != item.stock_uom
			or qty > item.qty - previous.get(name, 0)):
			_fail("return_limit", "Количество возврата превышает допустимое для исходной строки.", 409)
		result[name] = qty
		stock[item.item_code] = stock.get(item.item_code, 0) + qty
	if frappe.db.get_single_value("Stock Settings", "allow_negative_stock"):
		_fail("configuration", "Отключите отрицательные остатки в настройках склада.", 409)
	for sku, qty in sorted(stock.items()):
		available = frappe.db.get_value("Bin", {"warehouse": store.warehouse, "item_code": sku}, "actual_qty",
			for_update=True)
		if flt(available) < qty:
			_fail("insufficient_stock", f"Недостаточно товара {sku} на складе исходной точки.", 409)
	return result


def _return_lines(doc, key, quantities):
	items = [row for row in doc.items if row.get(key) in quantities]
	if {row.get(key) for row in items} != set(quantities):
		_fail("native_workflow", "Состав связанных документов требует обработки в ERPNext.", 409)
	for row in items:
		row.qty = -quantities[row.get(key)]
		row.stock_qty = row.qty * row.conversion_factor
		if row.meta.has_field("received_qty"):
			row.received_qty = row.qty
	doc.set("items", items)


def _credit(original, returned, quantities, reason):
	by_receipt_line = {row.pr_detail: row for row in original.items
		if row.purchase_receipt == returned.return_against}
	if (not set(quantities) <= set(by_receipt_line)
		or any(qty > by_receipt_line[name].qty for name, qty in quantities.items())):
		_fail("native_workflow", "Частичное покрытие счётом обработайте штатным возвратом ERPNext.", 409)
	with _posting_permissions():
		credit = make_debit_note(original.name)
	_return_lines(credit, "purchase_invoice_item", {by_receipt_line[name].name: qty for name, qty in quantities.items()})
	credit.update_stock = 0
	credit.is_paid = 0
	credit.posting_date = returned.posting_date
	credit.bill_no = None
	credit.remarks = reason
	original_refs = {row.name: row.pr_detail for row in original.items}
	return_refs = {row.purchase_receipt_item: row.name for row in returned.items}
	for row in credit.items:
		# Keep the return delivery reference instead of billing the original receipt twice.
		row.purchase_receipt = returned.name
		row.pr_detail = return_refs[original_refs[row.purchase_invoice_item]]
	with _posting_permissions():
		credit.calculate_taxes_and_totals()
	credit.update_outstanding_for_self = int(flt(original.outstanding_amount) < abs(flt(credit.grand_total)))
	return _save(credit, submit=True)


@_endpoint("POST", retry=True)
def return_goods(**fields):
	_fields(fields, ("company", "receipt", "items", "reason", "date", "key"))
	company = purchase_access.company(fields["company"])
	receipt = _receipt(company, fields["receipt"])
	store = _receipt_store(receipt, lock=True)
	receipt = _receipt(company, receipt.name, lock=True)
	identity = _id(company, fields["key"], "return", [receipt.name, fields["items"], fields["reason"], fields["date"]])
	if result := _previous(identity):
		return result
	if receipt.docstatus != 1 or receipt.is_return:
		_fail("invalid_receipt", "Для возврата выберите проведённое исходное поступление.", 409)
	date = _date(fields["date"])
	if date < receipt.posting_date:
		_fail("invalid_date", "Возврат не может быть раньше исходного поступления.")
	reason = _input(fields["reason"], 500)
	invoices = _invoice_names(receipt)
	if len(invoices) > 1:
		_fail("native_workflow", "Возврат по нескольким счетам обработайте в ERPNext.", 409)
	original = None
	if invoices:
		frappe.db.get_value("Purchase Invoice", invoices[0], "name", for_update=True)
		original = frappe.get_doc("Purchase Invoice", invoices[0])
		if original.docstatus != 1 or len({row.purchase_receipt for row in original.items}) != 1:
			_fail("native_workflow", "Проверьте состав и статус связанного счёта в ERPNext.", 409)
	quantities = _return_quantities(receipt, fields["items"], store)
	with _posting_permissions():
		returned = make_purchase_return(receipt.name)
	_return_lines(returned, "purchase_receipt_item", quantities)
	returned.update({"posting_date": date, "posting_time": now_datetime().time(),
		"set_posting_time": 1, "remarks": reason, "supplier_delivery_note": None})
	_save(returned, submit=True)
	credit = _credit(original, returned, quantities, reason) if original else None
	return _remember(identity, {"return_receipt": returned.name, "credit": credit.name if credit else None})
