"""Cashier projections, server quotes and checkout on ordinary ERPNext invoices."""

import json
import re
from collections import defaultdict
from datetime import timedelta

import frappe
from frappe.query_builder import Order
from frappe.query_builder.functions import CombineDatetime, IfNull, Lower
from frappe.utils import flt, get_datetime, getdate, now_datetime
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_payments, get_session_invoices

from retail_management import cashier
from retail_management.barcodes import registered_parent
from retail_management.catalog_photos import approved_urls
from retail_management.catalog_schema import ALIASES, ARCHIVED
from retail_management.pos_pricing import rates

QUOTE = "Retail POS Quote"
TTL = timedelta(minutes=30)
PAGE = 20


def sale_scope(profile, key):
	return cashier._hash([frappe.session.user, profile.company, profile.warehouse, key])


def _money(value):
	return flt(value, 2)


def _page(value):
	if not re.fullmatch(r"[1-9][0-9]{0,5}", str(value)):
		cashier._fail("invalid_page", "Укажите номер страницы.")
	return int(value)


def _available(profile, items, *, lock=False):
	bin_doc = frappe.qb.DocType("Bin")
	query = (frappe.qb.from_(bin_doc).select(bin_doc.item_code, bin_doc.actual_qty, bin_doc.reserved_stock)
		.where((bin_doc.warehouse == profile.warehouse) & bin_doc.item_code.isin(list(items))))
	rows = (query.for_update() if lock else query).run()
	return {code: max(0, flt(actual) - flt(reserved)) for code, actual, reserved in rows}


def product_cards(profile, items, *, prices=None):
	if not items:
		return []
	mapped = {item.name: item for item in items}
	if prices is None:
		prices = rates(profile, mapped, {name: 1 for name in mapped})
	available = _available(profile, mapped)
	attrs = defaultdict(dict)
	for row in frappe.get_all("Item Variant Attribute", filters={"parent": ["in", list(mapped)],
		"parenttype": "Item"}, fields=["parent", "attribute", "attribute_value"]):
		attrs[row.parent][row.attribute] = row.attribute_value
	parents = [item.variant_of for item in items if item.variant_of]
	fallbacks = {row.name: row.image for row in frappe.get_all("Item", filters={"name": ["in", parents]},
		fields=["name", "image"])} if parents else {}
	approved = approved_urls([*(item.image for item in items), *fallbacks.values()])
	cards = []
	for name, item in mapped.items():
		if name not in prices:
			continue
		size, color = (next((attrs[name][alias] for alias in aliases if alias in attrs[name]), None)
			for aliases in ALIASES)
		photo = next((url for url in (item.image, fallbacks.get(item.variant_of)) if url in approved), None)
		cards.append({"sku": name, "name": item.item_name, "size": size, "color": color, "photo": photo,
			"price": _money(prices[name]), "currency": profile.currency, "available": available.get(name, 0)})
	return cards


def search_products(profile, text, page):
	page = _page(page)
	item = frappe.qb.DocType("Item")
	code = registered_parent(text)
	if code:
		try:
			matched = cashier._product(profile, code)
		except cashier.CashierError:
			return {"rows": [], "next": False}
		return {"rows": product_cards(profile, [matched]) if page == 1 else [], "next": False}
	mask = "%" + text.lower().replace("%", "").replace("_", "").replace("\\", "") + "%"
	if mask == "%%":
		return {"rows": [], "next": False}
	query = (frappe.qb.from_(item).select(item.name, item.item_name, item.stock_uom, item.image, item.variant_of)
		.where((item.disabled == 0) & (item.is_stock_item == 1) & (item.is_sales_item == 1)
			& (item.has_variants == 0) & (item.has_serial_no == 0) & (item.has_batch_no == 0)
			& (IfNull(item[ARCHIVED], 0) == 0)
			& ((item.name == text) | Lower(item.name).like(mask) | Lower(item.item_name).like(mask))))
	if profile.item_groups:
		from frappe.query_builder import Criterion

		group = frappe.qb.DocType("Item Group")
		bounds = frappe.get_all("Item Group", filters={"name": ["in", [row.item_group for row in profile.item_groups]]},
			fields=["lft", "rgt"])
		groups = frappe.qb.from_(group).select(group.name).where(Criterion.any(
			[(group.lft >= row.lft) & (group.rgt <= row.rgt) for row in bounds]))
		query = query.where(item.item_group.isin(groups))
	rows = query.orderby(item.item_name, item.name).offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True)
	return {"rows": product_cards(profile, rows[:PAGE]), "next": len(rows) > PAGE}


def _mode(profile, name):
	from retail_management.register import TRANSFER
	from retail_management.purchases import _mode_account

	mode = next((mode for mode in cashier._payments(profile) if mode["name"] == name), None)
	if not mode:
		cashier._fail("invalid_payment", "Этот способ оплаты не разрешён для кассы.")
	if name == TRANSFER:
		_, kind, account_type = _mode_account(name, profile.company, profile.currency)
		if (kind, account_type) != ("Bank", "Bank"):
			cashier._fail("configuration", "Проверьте счёт перевода на карту.", 409)
	return mode


def _checkout(profile, payment, basket, *, check_stock, prices=None):
	shift = cashier._shift(profile, lock=True)
	if getdate(shift.period_start_date) != getdate():
		cashier._fail("shift", "Закройте смену за прошлый день и откройте новую.", 409)
	mode = _mode(profile, payment)
	doc, lines, snapshot = prepare(profile, basket, check_stock=check_stock, prices=prices)
	return shift, mode, doc, lines, snapshot


def prepare(profile, basket, *, check_stock, prices=None):
	price_list = frappe.db.get_value("Price List", profile.selling_price_list,
		["enabled", "selling", "currency"], as_dict=True)
	if not price_list or not price_list.enabled or not price_list.selling or price_list.currency != profile.currency:
		cashier._fail("configuration", "Розничный прайс изменился. Проверьте настройки кассы.", 409)
	# Item Price native changes use the same Item lock. A locking read of the applicable
	# rows then sees prices committed even after this transaction first read the profile.
	items = {code: cashier._product(profile, code, lock=True) for code, _ in basket}
	values = rates(profile, items, dict(basket), lock=True)
	stock = _available(profile, items, lock=True) if check_stock else {}
	lines = []
	for code, qty in basket:
		if check_stock and stock.get(code, 0) < qty:
			cashier._fail("insufficient_stock", f"Остаток артикула {code}: {stock.get(code, 0):g} шт.", 409)
		if code not in values:
			cashier._fail("item_unavailable", f"Для артикула {code} нет действующей розничной цены.", 409)
		lines.append({"item_code": code, "qty": qty, "uom": items[code].stock_uom, "warehouse": profile.warehouse,
			"cost_center": profile.cost_center, "price_list_rate": values[code], "rate": values[code]})
	from retail_management.register import apply_prices
	changes = apply_prices(profile, lines, prices)
	stamp = now_datetime()
	doc = frappe.get_doc({"doctype": "Sales Invoice", "company": profile.company, "customer": profile.customer,
		"retail_manual_prices": json.dumps(changes, ensure_ascii=False) if changes else None,
		"disable_rounded_total": int(bool(changes)),
		"currency": profile.currency, "selling_price_list": profile.selling_price_list,
		"pos_profile": profile.name, "is_pos": 1, "is_created_using_pos": 1, "update_stock": 1,
		"cost_center": profile.cost_center, "items": lines, "set_posting_time": 1,
		"posting_date": stamp.date(), "posting_time": stamp.time()})
	with cashier._posting_permissions():
		cashier._prepare_invoice(doc)
	snapshot = _invoice_values(doc)
	if snapshot["total"] <= 0 or len(snapshot["items"]) != len(lines):
		cashier._fail("configuration", "Настройки цены не позволяют провести продажу.", 409)
	return doc, lines, snapshot


def _invoice_values(doc):
	return {**({"changes": json.loads(doc.retail_manual_prices)} if doc.retail_manual_prices else {}),
		"currency": doc.currency, "total": _money(doc.rounded_total or doc.grand_total),
		"items": [{"sku": row.item_code, "name": row.item_name, "qty": flt(row.qty),
			"price": flt(row.rate), "amount": _money(row.amount)} for row in doc.items]}


def create_quote(profile, key, payment, basket, prices=None):
	from retail_management import discounts

	shift, mode, invoice, _, snapshot = _checkout(profile, payment, basket, check_stock=True, prices=prices)
	scope = sale_scope(profile, key)
	basket_hash = cashier._hash([payment, basket] + ([prices] if prices else []))
	snapshot, _ = discounts.apply(profile, scope, shift, basket_hash, invoice, snapshot)
	doc = frappe.get_doc({"doctype": QUOTE, "scope_key": scope,
		"shift": shift.name, "basket_hash": basket_hash, "snapshot": json.dumps(snapshot)})
	doc.insert(ignore_permissions=True)
	return {"quote": doc.name, **snapshot, "cash": mode["cash"], "shift": shift.name}


def payable(snapshot):
	# Names can be edited independently of the terms.
	return [snapshot.get("changes"), snapshot["currency"], snapshot["total"], snapshot.get("approval"), snapshot.get("before_discount"),
		[(r["sku"], r["qty"], r["price"], r["amount"]) for r in snapshot["items"]]]


def _check_quote(scope, shift, fields, basket_hash, current):
	row = frappe.db.get_value(QUOTE, {"name": cashier._text(fields["quote"]), "scope_key": scope,
		"shift": shift.name, "owner": frappe.session.user}, ["snapshot", "basket_hash", "creation"],
		as_dict=True, for_update=True)
	if not row or row.basket_hash != basket_hash or get_datetime(row.creation) + TTL < now_datetime():
		cashier._fail("quote_required", "Получите итог для этой корзины и подтвердите оплату.", 409)
	previous = json.loads(row.snapshot)

	if payable(previous) != payable(current):
		raise cashier.CashierError("price_changed", "Цена изменилась. Подтвердите новую сумму.", 409,
			{"previous": previous, "current": current})


def complete_sale(profile, key, payment, basket, fields, post):
	from retail_management import discounts

	scope = sale_scope(profile, key)
	prices = fields.get("prices")
	basket_hash = cashier._hash([payment, basket] + ([prices] if prices else []))
	fingerprint = cashier._hash([payment, basket, fields.get("quote"), fields.get("received")] + ([prices] if prices else []))
	prior = frappe.db.get_value(cashier.REQUEST, scope, ["fingerprint", "result_json"], as_dict=True, for_update=True)
	if prior:
		legacy = "quote" not in fields and prior.fingerprint == basket_hash
		if not legacy and prior.fingerprint != fingerprint:
			cashier._fail("key_conflict", "Этот ключ уже использован для другой корзины или оплаты.", 409)
		return json.loads(prior.result_json)
	if "quote" not in fields:
		cashier._fail("quote_required", "Получите итог для этой корзины и подтвердите оплату.", 409)
	shift, mode, doc, lines, base = _checkout(profile, payment, basket, check_stock=True, prices=prices)
	current, approval = discounts.apply(profile, scope, shift, basket_hash, doc, base)
	approved_discount = doc.discount_amount
	_check_quote(scope, shift, fields, basket_hash, current)
	received = fields["received"]
	if mode["cash"]:
		received = cashier._money(received)
		if received < current["total"]:
			cashier._fail("insufficient_cash", "Полученная сумма меньше итога покупки.", 409)
	elif received is not None:
		cashier._fail("invalid_payment", "Полученную сумму указывают только для наличных.")
	doc = post(doc, payment)
	if (
		doc.company != profile.company or doc.pos_profile != profile.name or doc.owner != frappe.session.user
		or not doc.update_stock or doc.is_return or doc.discount_amount != approved_discount
		or doc.retail_discount_request != (approval.name if approval else None)
		or doc.selling_price_list != profile.selling_price_list or doc.currency != profile.currency
		or len(doc.payments) != 1 or doc.payments[0].mode_of_payment != payment
		or flt(doc.payments[0].amount, 2) != current["total"]
		or (discounts.summary(doc, base) if approval else _invoice_values(doc)) != current
		or len(doc.items) != len(lines)
		or any(
			row.item_code != line["item_code"] or row.stock_qty != line["qty"]
			or row.warehouse != profile.warehouse or row.cost_center != profile.cost_center
			or row.rate != flt(line["rate"], row.precision("rate"))
			or row.discount_amount or row.discount_percentage
			for row, line in zip(doc.items, lines, strict=True)
		)
	):
		cashier._fail("configuration", "Проверьте параметры утверждённых цен или оплаты кассы.", 409)
	result = {"sale": doc.name, "date": str(doc.posting_date), "time": str(doc.posting_time),
		"outlet": cashier._outlet_label(profile), "payment": payment, "received": received,
		"change": _money(received - current["total"]) if mode["cash"] else None, **current}
	record = frappe.get_doc({"doctype": cashier.REQUEST, "name": scope, "fingerprint": fingerprint,
		"invoice": doc.name, "result_json": json.dumps(result)})
	record.flags.name_set = True
	record.insert(ignore_permissions=True)
	discounts.use(approval, doc.name)
	return result


def purge_quotes():
	frappe.db.delete(QUOTE, {"creation": ["<", now_datetime() - timedelta(days=1)]})


def lock_closing_outlet(doc, method=None):
	warehouse = frappe.db.get_value("POS Profile", doc.pos_profile, "warehouse") if doc.pos_profile else None
	if warehouse:
		frappe.db.get_value("Warehouse", warehouse, "name", for_update=True)


def shift_summary(profile, shift):
	from retail_management.returns import settlement_totals

	invoices = get_session_invoices(shift.period_start_date, now_datetime(), profile.name, frappe.session.user)
	opening = {row.mode_of_payment: row.opening_amount for row in frappe.get_all("POS Opening Entry Detail",
		filters={"parent": shift.name, "parenttype": "POS Opening Entry"}, fields=["mode_of_payment", "opening_amount"])}
	takings = {row.mode_of_payment: row.amount for row in get_payments(invoices)}
	modes = {row["name"]: row["cash"] for row in cashier._payments(profile)}
	adjustments = settlement_totals(shift.name)
	amounts = []
	for name, cash in modes.items():
		if name not in opening and name not in takings and name not in adjustments:
			continue
		sales = takings.get(name, 0)
		refunds = adjustments.get(name, {}).get("refunds", 0)
		receipts = adjustments.get(name, {}).get("receipts", 0)
		net = _money(sales + receipts - refunds)
		amounts.append({"name": name, "cash": cash, "opening": _money(opening.get(name, 0)),
			"sales": _money(sales), "refunds": _money(refunds), "exchange_receipts": _money(receipts),
			"net": net, "expected": _money(opening.get(name, 0) + net)})
	return {"shift": shift.name, "opened_at": shift.period_start_date,
		"sales_count": sum(not row.is_return for row in invoices), "quantity": sum(row.total_qty for row in invoices),
		"total": _money(sum(row["net"] for row in amounts)), "currency": profile.currency, "payments": amounts}


def shift_history(profile, page):
	page = _page(page)
	rows = frappe.get_all("POS Opening Entry", filters={"pos_profile": profile.name, "user": frappe.session.user,
		"company": profile.company, "docstatus": 1}, fields=["name", "period_start_date", "status"],
		order_by="period_start_date desc, name desc", start=(page - 1) * PAGE, limit=PAGE + 1)
	return {"rows": rows[:PAGE], "next": len(rows) > PAGE}


def _own_sales(profile):
	doc = frappe.qb.DocType("Sales Invoice")
	query = (frappe.qb.from_(doc).select(doc.name.as_("sale"), doc.posting_date.as_("date"),
		doc.posting_time.as_("time"), doc.rounded_total, doc.grand_total, doc.currency,
		doc.total_qty.as_("quantity"), doc.retail_discount_request)
		.where((doc.company == profile.company) & (doc.owner == frappe.session.user)
			& (doc.pos_profile == profile.name) & (doc.docstatus == 1) & (doc.is_pos == 1)
			& (doc.is_created_using_pos == 1) & (doc.is_return == 0)))
	return query, doc


def _details(profile, rows):
	if not rows:
		return rows
	names = [row.sale for row in rows]
	lines = defaultdict(list)
	discounted = {row.sale for row in rows if row.pop("retail_discount_request", None)}
	for item in frappe.get_all("Sales Invoice Item", filters={"parenttype": "Sales Invoice", "parent": ["in", names]},
		fields=["parent", "item_code", "item_name", "qty", "rate", "amount", "net_amount"], order_by="idx"):
		lines[item.parent].append({"sku": item.item_code, "name": item.item_name, "qty": item.qty,
			"price": item.rate, "amount": item.net_amount if item.parent in discounted else item.amount})
	payments = defaultdict(list)
	for row in frappe.get_all("Sales Invoice Payment", filters={"parenttype": "Sales Invoice", "parent": ["in", names]},
		fields=["parent", "mode_of_payment"], order_by="idx"):
		payments[row.parent].append(row.mode_of_payment)
	label = cashier._outlet_label(profile)
	for row in rows:
		row.total = row.pop("rounded_total") or row.grand_total
		row.pop("grand_total")
		row.outlet = label
		row.items = lines[row.sale]
		row.payment = ", ".join(payments[row.sale])
	return rows


def sale_history(profile, name, page):
	page = _page(page)
	if name:
		shift = frappe.db.get_value("POS Opening Entry", {"name": cashier._text(name), "pos_profile": profile.name,
			"user": frappe.session.user, "company": profile.company, "docstatus": 1},
			["name", "period_start_date", "pos_closing_entry", "status"], as_dict=True)
		if not shift:
			cashier._fail("forbidden", "Смена недоступна.", 403)
	else:
		shift = cashier._shift(profile, must_exist=False)
	if not shift:
		return {"rows": [], "next": False}
	query, doc = _own_sales(profile)
	if shift.get("pos_closing_entry"):
		query = query.where(doc.pos_closing_entry == shift.pos_closing_entry)
	else:
		query = query.where((IfNull(doc.pos_closing_entry, "") == "")
			& (CombineDatetime(doc.posting_date, doc.posting_time) >= shift.period_start_date))
	rows = (query.orderby(doc.posting_date, doc.posting_time, doc.name, order=Order.desc)
		.offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True))
	return {"rows": _details(profile, rows[:PAGE]), "next": len(rows) > PAGE}


def own_receipt(profile, name):
	query, doc = _own_sales(profile)
	rows = query.where(doc.name == cashier._text(name)).limit(1).run(as_dict=True)
	if not rows:
		cashier._fail("forbidden", "Продажа недоступна.", 403)
	return _details(profile, rows)[0]
