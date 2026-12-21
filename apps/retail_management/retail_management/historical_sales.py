"""Backdated sales. Ledger documents are always submitted by ERPNext."""

import json
from contextlib import contextmanager
from datetime import date, datetime, time
from decimal import Decimal

import frappe
from frappe.query_builder import Order
from frappe.utils import getdate, now_datetime

from erpnext.accounts.doctype.accounting_period.accounting_period import ClosedAccountingPeriod
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import StockFreezeError
from erpnext.stock.utils import get_valuation_method
from retail_management import barcodes, cashier, history_archive, pos, purchases
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.history_archive import DOCTYPE, EVENT
from retail_management.localization import OWNER_ROLE
from retail_management.store_model import STORE

INPUTS = ("company", "store", "date", "time", "mode", "payment", "reference", "reason", "comment", "items")


def allowed():
	roles = set(frappe.get_roles())
	return (frappe.session.user not in ("Guest", "Administrator") and CASHIER_ROLE not in roles
		and bool(roles & {OWNER_ROLE, "System Manager"}))


def scoped_companies():
	user = frappe.session.user
	if not allowed() or not frappe.db.get_value("User", user, "enabled"):
		return []
	result = frappe.get_all("User Permission", filters={"user": user, "allow": "Company",
		"apply_to_all_doctypes": 1}, pluck="for_value")
	return sorted(set(result))


def _companies():
	result = scoped_companies()
	if not result:
		cashier._fail("forbidden", "Исторические продажи доступны владельцу и назначенному администратору организации.", 403)
	return result


def _company(value):
	if cashier._text(value) not in _companies():
		cashier._fail("forbidden", "Организация недоступна.", 403)
	return value


def _outlet(company, name, *, lock=False):
	store = purchases._store(company, name, lock=lock)
	profile = frappe.db.get_value(STORE, store.name, "pos_template", for_update=lock)
	if not profile:
		cashier._fail("configuration", "Назначьте действующий профиль торговой точке.", 409)
	profile = frappe.get_doc("POS Profile", profile, for_update=lock)
	if ((profile.company, profile.warehouse, profile.cost_center) != (company, store.warehouse, store.cost_center)
		or profile.currency != frappe.get_cached_value("Company", company, "default_currency")
		or not profile.customer):
		cashier._fail("configuration", "Проверьте профиль, валюту и склад торговой точки.", 409)
	return store, profile


def _past(day, clock):
	try:
		actual = date.fromisoformat(day)
		hours = time.fromisoformat(clock) if clock else time(23, 59, 59)
		if str(actual) != day or hours.tzinfo or (clock and clock not in (
			hours.isoformat(timespec="minutes"), hours.isoformat(timespec="seconds"))):
			raise ValueError
	except (TypeError, ValueError):
		cashier._fail("date", "Проверьте фактическую дату и время.")
	stamp = datetime.combine(actual, hours)
	if stamp.date() >= getdate():
		cashier._fail("date", "Выберите прошедший день. Текущие продажи оформляются обычной кассой.")
	return stamp


def _number(value):
	return Decimal(str(value or 0))


def _rounded(value):
	return float(value.quantize(Decimal("0.01")))


def _items(profile, items, mode):
	if not isinstance(items, list) or not 1 <= len(items) <= 40:
		cashier._fail("basket", "Добавьте от 1 до 40 артикулов.")
	chosen = {}
	for row in items:
		if not isinstance(row, dict) or set(row) != {"sku", "qty", "price", "discount", "cost"}:
			cashier._fail("basket", "Проверьте состав, цены, скидки и себестоимость.")
		sku = cashier._text(row["sku"])
		price = cashier._money(row["price"])
		discount = cashier._money(row["discount"])
		cost = None if row["cost"] is None else cashier._money(row["cost"])
		qty = purchases._qty(row["qty"])
		if sku in chosen or not 1 <= qty <= 1000 or price <= discount or mode == "ledger" and cost is not None:
			cashier._fail("basket", "Артикулы должны быть уникальны. Проверьте количество, скидку и себестоимость.")
		chosen[sku] = (qty, price, discount, cost)
	result = []
	for sku, (qty, price, discount, cost) in sorted(chosen.items()):
		if mode == "ledger":
			item = cashier._product(profile, sku, lock=True)
		else:
			item = frappe.db.get_value("Item", sku, ["name", "item_name", "stock_uom", "has_variants", "is_stock_item"],
				as_dict=True)
			if not item or item.has_variants or not item.is_stock_item:
				cashier._fail("item", "Выберите существующий складской артикул.", 409)
		result.append({"sku": sku, "label": item.item_name, "uom": item.stock_uom, "qty": qty,
			"price": price, "discount": discount, "rate": _rounded(_number(price) - _number(discount)),
			"cost": cost, "amount": _rounded((_number(price) - _number(discount)) * qty)})
	return result


def _financial_period(stamp, company):
	stock = frappe.get_single("Stock Settings")
	for limit in (frappe.db.get_value("Company", company, "accounts_frozen_till_date"), stock.stock_frozen_upto):
		if limit and stamp.date() <= getdate(limit):
			cashier._fail("frozen", "Выбранная дата находится в закрытом периоде.", 409)
	if stock.stock_frozen_upto_days and (getdate() - stamp.date()).days >= stock.stock_frozen_upto_days:
		cashier._fail("frozen", "Выбранная дата находится за пределами открытого складского периода.", 409)
	if stock.allow_negative_stock:
		cashier._fail("stock", "Для исторического проведения требуется запрет отрицательных остатков.", 409)
	if frappe.db.exists("Repost Item Valuation", {"company": company, "docstatus": 1,
		"status": ["not in", ["Completed", "Skipped"]]}):
		cashier._fail("repost", "Организация ожидает завершения пересчёта себестоимости.", 409)


def _stock(profile, stamp, lines, *, invoice=None):
	"""Limit writes to a stock history whose later documents can be kept intact."""
	_financial_period(stamp, profile.company)
	for row in lines:
		if get_valuation_method(row["sku"], profile.company) != "FIFO":
			cashier._fail("valuation", f"Для {row['sku']} требуется FIFO.", 409)
		filters = {"item_code": row["sku"], "warehouse": profile.warehouse, "is_cancelled": 0}
		future = {**filters, "posting_datetime": [">=", stamp]}
		if invoice:
			future["voucher_no"] = ["!=", invoice]
		if frappe.db.get_value("Stock Ledger Entry", future, "name", for_update=True):
			cashier._fail("later_stock", f"По {row['sku']} есть последующие или одновременные движения. "
				"Требуется сверка и штатный перерасчёт в ERPNext.", 409)
		if invoice:
			continue
		previous = frappe.db.get_value("Stock Ledger Entry", {**filters, "posting_datetime": ["<", stamp]},
			["qty_after_transaction", "stock_queue"], order_by="posting_datetime desc, creation desc, name desc",
			as_dict=True, for_update=True)
		if not previous or previous.qty_after_transaction < row["qty"]:
			cashier._fail("historical_stock", f"На выбранную дату недостаточно товара {row['sku']}.", 409)
		remaining = _number(row["qty"])
		cost = Decimal(0)
		for qty, rate, *_ in json.loads(previous.stock_queue or "[]"):
			take = min(remaining, max(Decimal(0), _number(qty)))
			cost += take * _number(rate)
			remaining -= take
			if not remaining:
				break
		if remaining:
			cashier._fail("fifo", f"Нельзя подтвердить исторические слои FIFO для {row['sku']}.", 409)
		row["cost_total"] = _rounded(cost)


@contextmanager
def _native_period():
	try:
		yield
	except (ClosedAccountingPeriod, StockFreezeError):
		cashier._fail("frozen", "ERPNext закрыл выбранную дату для складских или финансовых документов.", 409)


def _invoice(profile, stamp, lines):
	doc = frappe.get_doc({"doctype": "Sales Invoice", "company": profile.company, "customer": profile.customer,
		"currency": profile.currency, "conversion_rate": 1, "selling_price_list": profile.selling_price_list,
		"update_stock": 1, "is_pos": 0, "is_created_using_pos": 0, "disable_rounded_total": 1,
		"set_posting_time": 1, "posting_date": stamp.date(), "posting_time": stamp.time(),
		"cost_center": profile.cost_center, "items": [
			{"item_code": row["sku"], "qty": row["qty"], "uom": row["uom"], "warehouse": profile.warehouse,
				"cost_center": profile.cost_center, "rate": row["rate"], "price_list_rate": row["rate"]} for row in lines]})
	with _native_period(), cashier._posting_permissions():
		cashier._prepare_invoice(doc)
	expected = sum((_number(row["amount"]) for row in lines), Decimal(0))
	if (_number(doc.grand_total) != expected or doc.conversion_rate != 1 or doc.advances or
		any((row.item_code, row.stock_qty, _number(row.rate), row.warehouse) !=
			(line["sku"], line["qty"], _number(line["rate"]), profile.warehouse)
			for row, line in zip(doc.items, lines, strict=True))):
		cashier._fail("invoice", "Налоги, валюта или настройки изменяют подтверждённый итог. Проверьте документ в ERPNext.", 409)
	return doc


def _plan(fields):
	company = _company(fields["company"])
	store, profile = _outlet(company, fields["store"], lock=True)
	stamp = _past(fields["date"], fields["time"])
	mode = fields["mode"]
	if mode not in ("ledger", "archive"):
		cashier._fail("mode", "Выберите режим учёта.")
	reference = cashier._text(fields["reference"], 120)
	reason = cashier._text(fields["reason"], 300)
	comment = cashier._text(fields["comment"], 500) if fields["comment"] else ""
	payment = cashier._text(fields["payment"])
	pos._mode(profile, payment)
	lines = _items(profile, fields["items"], mode)
	doc = None
	if mode == "ledger":
		if not store.active:
			cashier._fail("store", "Учётная продажа требует действующей торговой точки.", 409)
		_stock(profile, stamp, lines)
		doc = _invoice(profile, stamp, lines)
	else:
		for row in lines:
			row["cost_total"] = None if row["cost"] is None else _rounded(_number(row["cost"]) * row["qty"])
	total = _rounded(sum((_number(row["amount"]) for row in lines), Decimal(0)))
	cost = _rounded(sum((_number(row["cost_total"]) for row in lines), Decimal(0))) if all(
		row["cost_total"] is not None for row in lines) else None
	return {"company": company, "store": store.name, "date": str(stamp.date()), "time": fields["time"],
		"mode": mode, "payment": payment, "reference": reference, "reason": reason, "comment": comment,
		"cost_center": profile.cost_center, "currency": profile.currency, "items": lines, "total": total,
		"cost": cost, "margin": None if cost is None else _rounded(_number(total) - _number(cost)),
		"posting_time": stamp.time().isoformat()}, doc


def _event(operation, action, reason, old=None, new=None):
	frappe.get_doc({"doctype": EVENT, "operation": operation, "action": action, "reason": reason,
		"old_payload": json.dumps(old, ensure_ascii=False) if old else None,
		"new_payload": json.dumps(new, ensure_ascii=False) if new else None}).insert(ignore_permissions=True)


def _paid(doc, plan):
	account, _, _ = purchases._mode_account(plan["payment"], plan["company"], plan["currency"])
	invoice = purchases._save(doc, submit=True)
	if (invoice.is_pos or invoice.is_created_using_pos or invoice.pos_profile or
		invoice.grand_total != plan["total"] or invoice.outstanding_amount != plan["total"]):
		cashier._fail("invoice", "В проведённом счёте изменились параметры оплаты.", 409)
	with cashier._posting_permissions():
		payment = get_payment_entry("Sales Invoice", invoice.name, bank_account=account, payment_type="Receive")
	if (len(payment.references) != 1 or payment.deductions or
		(payment.paid_from, payment.paid_to) != (invoice.debit_to, account)):
		cashier._fail("payment", "Проверьте счета и график платежей.", 409)
	payment.update({"mode_of_payment": plan["payment"], "posting_date": plan["date"], "reference_date": plan["date"],
		"reference_no": plan["reference"], "cost_center": plan["cost_center"]})
	payment = purchases._save(payment, submit=True)
	actual = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": invoice.name,
		"voucher_type": "Sales Invoice", "is_cancelled": 0},
		fields=["item_code", "actual_qty", "stock_value_difference"])
	expected = sorted((row["sku"], -row["qty"], row["cost_total"]) for row in plan["items"])
	posted = sorted((row.item_code, row.actual_qty, _rounded(-_number(row.stock_value_difference))) for row in actual)
	if posted != expected or frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount", for_update=True):
		cashier._fail("reconcile", "Складская стоимость или остаток оплаты отличаются от предпросмотра.", 409)
	return invoice.name, payment.name


def _record(name, *, lock=False):
	row = frappe.db.get_value(DOCTYPE, cashier._text(name),
		["name", "company", "store", "state", "mode", "invoice", "payment_entry", "payload", "revision", "owner",
			"creation"], as_dict=True, for_update=lock)
	if not row or row.company not in _companies():
		cashier._fail("forbidden", "Операция недоступна.", 403)
	return row


@cashier._endpoint("GET")
def options(**fields):
	cashier._fields(fields)
	companies = _companies()
	return {"companies": companies, "configured": bool(history_archive.mode()), "today": str(getdate()),
		"stores": frappe.get_all(STORE, filters={"company": ["in", companies]},
			fields=["name", "store_name", "company", "active"], order_by="store_name, name")}


@cashier._endpoint("GET")
def products(**fields):
	cashier._fields(fields, ("company", "store", "query"))
	_, profile = _outlet(_company(fields["company"]), fields["store"])
	query = cashier._text(fields["query"])
	from retail_management.inventory_views import _products
	item_query, item = _products({"query": query})
	rows = item_query.select(item.name, item.item_name, item.disabled).orderby(item.item_name, item.name).limit(20).run(
		as_dict=True)
	return {"rows": rows, "payments": cashier._payments(profile)}


@cashier._endpoint("GET")
def payments(**fields):
	cashier._fields(fields, ("company", "store"))
	_, profile = _outlet(_company(fields["company"]), fields["store"])
	return cashier._payments(profile)


@cashier._endpoint("POST", retry=True)
def preview(**fields):
	cashier._fields(fields, INPUTS)
	plan, _ = _plan(fields)
	history_archive.verify_reference(plan["company"], plan["store"], plan["reference"])
	return {"plan": plan, "quote": cashier._hash(plan)}


@cashier._endpoint("POST", retry=True)
def save(**fields):
	cashier._fields(fields, (*INPUTS, "key", "quote", "confirmed"))
	company = _company(fields["company"])
	_outlet(company, fields["store"], lock=True)
	identity = purchases._id(company, fields["key"], "save", fields, namespace="history")
	if prior := purchases._previous(identity):
		return prior
	plan, doc = _plan(fields)
	if fields["confirmed"] is not True or cashier._hash(plan) != fields["quote"]:
		cashier._fail("quote", "Проверьте и подтвердите актуальный результат.", 409)
	name = "RH-" + cashier._hash([company, plan["store"], plan["reference"].casefold()])[:40]
	if (frappe.db.get_value(DOCTYPE, name, "name", for_update=True) or
		frappe.db.exists("Sales Invoice", {"company": company, "name": plan["reference"], "docstatus": 1})):
		cashier._fail("duplicate", "Операция с этим первичным документом уже зарегистрирована.", 409)
	history_archive.verify_reference(company, plan["store"], plan["reference"])
	with _native_period():
		invoice, payment = _paid(doc, plan) if doc else (None, None)
	record = frappe.get_doc({"doctype": DOCTYPE, "name": name, "company": company, "store": plan["store"],
		"posting_date": plan["date"], "external_ref": plan["reference"], "state": "Saved", "revision": 1,
		"mode": plan["mode"], "invoice": invoice, "payment_entry": payment,
		"payload": json.dumps(plan, ensure_ascii=False)})
	record.flags.name_set = True
	record.insert(ignore_permissions=True)
	history_archive.write(name, plan, "create")
	_event(name, "create", plan["reason"], new=plan)
	return purchases._remember(identity, {"name": name, "invoice": invoice, "payment_entry": payment})


@cashier._endpoint("GET")
def detail(**fields):
	cashier._fields(fields, ("name",))
	row = _record(fields["name"])
	events = frappe.get_all(EVENT, filters={"operation": row.name},
		fields=["owner", "creation", "action", "reason", "old_payload", "new_payload"],
		order_by="creation desc, name desc", limit=50)
	return {**row, "payload": json.loads(row.payload), "history": events}


@cashier._endpoint("GET")
def listing(**fields):
	cashier._fields(fields, ("company", "store", "start", "end", "query", "page"))
	company = _company(fields["company"])
	from retail_management.returns_views import _period

	start, end = _period(fields["start"], fields["end"])
	page = pos._page(fields["page"])
	op = frappe.qb.DocType(DOCTYPE)
	query = frappe.qb.from_(op).select(op.name, op.posting_date, op.external_ref, op.store, op.mode,
		op.state, op.payload, op.invoice).where((op.company == company) & op.posting_date[start:end])
	if fields["store"]:
		query = query.where(op.store == purchases._store(company, fields["store"]).name)
	if fields["query"]:
		search = cashier._text(fields["query"])
		mask = "%" + search.replace("%", "").replace("_", "").replace(chr(92), "") + "%"
		query = query.where(op.external_ref.like(mask) | op.name.like(mask) | op.invoice.like(mask) |
			op.payload.like("%" + (barcodes.registered_parent(search) or mask[1:-1]) + "%"))
	rows = query.orderby(op.posting_date, op.name, order=Order.desc).offset((page - 1) * 20).limit(21).run(as_dict=True)
	for row in rows:
		row.total = json.loads(row.pop("payload"))["total"]
	return {"rows": rows[:20], "next": len(rows) > 20}


@cashier._endpoint("POST", retry=True)
def amend(**fields):
	cashier._fields(fields, ("name", "action", "reason", "revision", "items", "key"))
	original = _record(fields["name"])
	store, profile = _outlet(original.company, original.store, lock=True)
	identity = purchases._id(original.company, fields["key"], "amend", fields, namespace="history")
	if prior := purchases._previous(identity):
		return prior
	row = _record(original.name, lock=True)
	action = fields["action"]
	reason = cashier._text(fields["reason"], 300)
	if row.state != "Saved" or row.revision != fields["revision"] or action not in ("correct", "cancel"):
		cashier._fail("revision", "Операция уже изменилась. Откройте её заново.", 409)
	old = json.loads(row.payload)
	new = None
	if action == "correct":
		if row.mode != "archive":
			cashier._fail("native", "Для учётной продажи отмените документы и оформите исправленную запись.", 409)
		fields_new = {**{key: old[key] for key in INPUTS}, "items": fields["items"], "reason": reason}
		new, _ = _plan(fields_new)
	elif row.mode == "ledger":
		_stock(profile, _past(old["date"], old["time"]), old["items"], invoice=row.invoice)
		try:
			frappe.flags.retail_history_cancel = {row.payment_entry, row.invoice}
			with _native_period(), cashier._posting_permissions():
				for doctype, name in (("Payment Entry", row.payment_entry), ("Sales Invoice", row.invoice)):
					doc = frappe.get_doc(doctype, name, for_update=True)
					doc.cancel()
		finally:
			frappe.flags.pop("retail_history_cancel", None)
	history_archive.write(row.name, new or old, action)
	doc = frappe.get_doc(DOCTYPE, row.name, for_update=True)
	doc.revision += 1
	if new:
		doc.payload = json.dumps(new, ensure_ascii=False)
	else:
		doc.state = "Cancelled"
	doc.save(ignore_permissions=True)
	_event(row.name, action, reason, old=old, new=new)
	return purchases._remember(identity, {"name": row.name, "revision": doc.revision, "state": doc.state})


def protect_cancellation(doc, method=None):
	"""Keep the two native cancellations and the audit event in one transaction."""
	if doc.name in (frappe.flags.retail_history_cancel or ()):
		return
	field = "invoice" if doc.doctype == "Sales Invoice" else "payment_entry"
	if frappe.db.table_exists(DOCTYPE) and frappe.db.exists(DOCTYPE, {field: doc.name, "state": "Saved"}):
		frappe.throw("Отмените связанную продажу в журнале исторических операций.")
