"""Owner-approved customer credits, payouts, and exchanges on ERPNext ledgers."""

from collections import defaultdict

import frappe
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.general_ledger import get_round_off_account_and_cost_center
from frappe.query_builder.functions import Sum
from frappe.utils import flt, getdate, now_datetime

from retail_management import cashier, pos, staff
from retail_management.purchases import _id, _mode_account, _previous, _qty, _remember, _return_lines, _save
from retail_management.store_model import STORE

CONDITIONS = {"resell", "damaged", "defect", "review"}


def _sale(name, *, lock=False, profile=None):
	companies = [profile.company] if profile else staff._companies()
	name = cashier._text(name)
	values = frappe.db.get_value("Sales Invoice", name,
		["company", "pos_profile", "is_return", "is_created_using_pos", "retail_exchange_return"], as_dict=True)
	if (not values or values.company not in companies or values.is_return or not values.pos_profile
		or not (values.is_created_using_pos or values.retail_exchange_return)):
		cashier._fail("forbidden", "Продажа недоступна.", 403)
	warehouse = frappe.db.get_value("POS Profile", values.pos_profile, "warehouse")
	store = frappe.db.get_value(STORE, {"company": values.company, "warehouse": warehouse},
		["name", "warehouse", "active", "pos_template", "cost_center"], as_dict=True)
	if profile and profile.warehouse != warehouse:
		cashier._fail("forbidden", "Продажа другой торговой точки.", 403)
	if not store:
		cashier._fail("configuration", "У продажи нет зарегистрированной торговой точки.", 409)
	if lock:
		frappe.db.get_value("Warehouse", warehouse, "name", for_update=True)
		store = frappe.db.get_value(STORE, store.name,
			["name", "warehouse", "active", "pos_template", "cost_center"], as_dict=True, for_update=True)
	doc = frappe.get_doc("Sales Invoice", name, for_update=lock)
	if doc.docstatus != 1 or not doc.update_stock or any(row.warehouse != warehouse for row in doc.items):
		cashier._fail("invalid_sale", "Продажа недоступна для розничного возврата.", 409)
	return doc, store


def _mode(doc):
	if doc.retail_exchange_return and doc.retail_return_mode:
		return doc.retail_return_mode
	if len(doc.payments) != 1 or pos._money(doc.payments[0].amount) != _total(doc):
		cashier._fail("native_workflow", "Возврат продажи с несколькими расчётами оформляется в ERPNext.", 409)
	return doc.payments[0].mode_of_payment


def _total(doc):
	return pos._money(doc.rounded_total or doc.grand_total)


def _returned(name, *, lock=False):
	inv = frappe.qb.DocType("Sales Invoice")
	item = frappe.qb.DocType("Sales Invoice Item")
	query = (frappe.qb.from_(inv).join(item).on(item.parent == inv.name)
		.select(inv.name, item.sales_invoice_item, item.qty, item.net_amount)
		.where((inv.return_against == name) & (inv.is_return == 1) & (inv.docstatus == 1)))
	rows = (query.for_update() if lock else query).run(as_dict=True)
	totals = defaultdict(lambda: [0, 0])
	for row in rows:
		values = totals[row.sales_invoice_item]
		values[0] -= flt(row.qty)
		values[1] -= flt(row.net_amount)
	return totals


def ledger_amounts(names, *, details=False):
	if not names:
		return {}
	sle = frappe.qb.DocType("Stock Ledger Entry")
	key = sle.voucher_detail_no if details else sle.voucher_no
	query = (frappe.qb.from_(sle).select(key, Sum(sle.stock_value_difference))
		.where((sle.voucher_type == "Sales Invoice") & (sle.is_cancelled == 0)
			& sle.voucher_no.isin(names)).groupby(key))
	return {name: pos._money(value) for name, value in query.run()}


def _plan(doc, selected, *, lock=False):
	base = {item.name: item for item in doc.items}
	returned = _returned(doc.name, lock=lock)
	if not isinstance(selected, list) or len(selected) > 40:
		cashier._fail("invalid_items", "Выберите позиции возврата.")
	if not selected:
		selected = [{"row": name, "qty": int(item.qty - returned[name][0]), "condition": "resell"}
			for name, item in base.items() if item.qty > returned[name][0]]
	if not selected:
		cashier._fail("return_limit", "Все позиции уже возвращены.", 409)
	costs = ledger_amounts([doc.name], details=True)
	lines = {}
	for data in selected:
		if not isinstance(data, dict) or set(data) != {"row", "qty", "condition"}:
			cashier._fail("invalid_items", "Проверьте позиции возврата.")
		name = cashier._text(data["row"])
		condition = cashier._text(data["condition"])
		qty = _qty(data["qty"])
		if name not in base or name in lines or condition not in CONDITIONS:
			cashier._fail("invalid_items", "Проверьте строку и состояние возвращаемого товара.")
		row = base[name]
		before, credited = returned[name]
		if before + qty > row.qty:
			cashier._fail("return_limit", f"Для артикула {row.item_code} доступно к возврату {row.qty - before:g} шт.", 409)
		if row.qty != int(row.qty) or row.qty != row.stock_qty or name not in costs:
			cashier._fail("native_workflow", "Позиция требует штатного возврата в ERPNext.", 409)
		net = pos._money(row.net_amount * (before + qty) / row.qty - credited)
		lines[name] = {"row": name, "sku": row.item_code, "qty": qty, "condition": condition,
			"net": net, "prior_qty": before, "cost": pos._money(-costs[name] * qty / row.qty)}
	return lines


def _quarantine(doc, store, kind):
	name = frappe.db.get_value("Warehouse", {"company": doc.company, "retail_quarantine_store": store.name,
		"retail_quarantine_kind": kind, "disabled": 0, "is_group": 0}, "name", for_update=True)
	if name:
		return name
	parent = frappe.db.get_value("Warehouse", store.warehouse, "parent_warehouse")
	warehouse = frappe.new_doc("Warehouse")
	warehouse.update({"warehouse_name": "Карантин " + kind + " " + cashier._hash([store.name])[:10],
		"company": doc.company, "parent_warehouse": parent, "retail_quarantine_store": store.name,
		"retail_quarantine_kind": kind})
	return _save(warehouse).name


def _original_charge(doc, lines, amount):
	"""Allocate an original fixed charge to the current units, keeping the final cent."""
	if not amount or not doc.net_total:
		return 0
	accumulated = 0
	result = 0
	for row in doc.items:
		next_total = accumulated + row.net_amount
		part = pos._money(amount * next_total / doc.net_total) - pos._money(amount * accumulated / doc.net_total)
		accumulated = next_total
		if line := lines.get(row.name):
			before = line["prior_qty"]
			result += pos._money(part * (before + line["qty"]) / row.qty) - pos._money(part * before / row.qty)
	return pos._money(result)


def _prepare_credit(doc, store, lines, reason, *, preview=False):
	with cashier._posting_permissions():
		credit = make_sales_return(doc.name)
	credit.flags.retail_adjustment = True
	stamp = now_datetime()
	credit.update({"is_pos": 0, "is_created_using_pos": 0, "pos_profile": None, "pos_closing_entry": None,
		"update_outstanding_for_self": 1, "update_billed_amount_in_delivery_note": 0,
		"set_posting_time": 1, "posting_date": stamp.date(), "posting_time": stamp.time(),
		"discount_amount": 0, "additional_discount_percentage": 0, "payment_terms_template": None,
		"disable_rounded_total": 1,
		"retail_return_store": store.name, "retail_return_reason": reason,
		"retail_return_mode": _mode(doc), "retail_discount_request": None,
		"retail_exchange_return": None})
	for table in ("payments", "payment_schedule", "advances"):
		credit.set(table, [])
	_return_lines(credit, "sales_invoice_item", {row: line["qty"] for row, line in lines.items()})
	source_rows = {row.name: row for row in doc.items}
	quarantine = {}
	if not preview:
		kinds = {line["condition"] for line in lines.values()}
		for condition in kinds - {"resell"}:
			kind = "review" if condition == "review" else "issue"
			if kind not in quarantine:
				quarantine[kind] = _quarantine(doc, store, kind)
	for row in credit.items:
		line = lines[row.sales_invoice_item]
		source = source_rows[row.sales_invoice_item]
		row.warehouse = store.warehouse
		if not preview and line["condition"] != "resell":
			row.warehouse = quarantine["review" if line["condition"] == "review" else "issue"]
		row.cost_center = source.cost_center
		row.retail_return_condition = line["condition"]
		row.rate = row.price_list_rate = source.rate
		row.discount_percentage = row.discount_amount = row.mapped_additional_discount_amount = 0
	for original, tax in zip(doc.taxes, credit.taxes, strict=True):
		if tax.charge_type == "Actual":
			tax.tax_amount = -_original_charge(doc, lines, original.tax_amount)
	rounding = _original_charge(doc, lines, doc.rounding_adjustment)
	if rounding:
		account, center, _ = get_round_off_account_and_cost_center(doc.company, doc.doctype, doc.name)
		credit.append("taxes", {"charge_type": "Actual", "account_head": account, "cost_center": center,
			"description": "Доля округления исходной продажи", "tax_amount": -rounding})
	with cashier._posting_permissions():
		credit.calculate_taxes_and_totals()
		for row in credit.items:
			target = lines[row.sales_invoice_item]["net"]
			row.mapped_additional_discount_amount = (row.net_amount + target) / row.stock_qty
		credit.calculate_taxes_and_totals()
	if any(pos._money(-row.net_amount) != lines[row.sales_invoice_item]["net"] for row in credit.items):
		cashier._fail("configuration", "Невозможно распределить исходную сумму по строкам возврата.", 409)
	return credit


def _preview(doc, store, lines, credit):
	amount = -_total(credit)
	if not 0 < amount <= _total(doc):
		cashier._fail("invalid_amount", "Сумма возврата выходит за пределы оплаченной продажи.", 409)
	cost = pos._money(sum(line["cost"] for line in lines.values()))
	return {"sale": doc.name, "store": store.name, "warehouse": store.warehouse, "currency": doc.currency,
		"paid": _total(doc), "refund": amount, "mode": credit.retail_return_mode, "cost": cost,
		"reason": credit.retail_return_reason,
		"margin_change": pos._money(cost - amount), "lines": list(lines.values())}


def _post_credit(doc, store, selected, reason):
	lines = _plan(doc, selected, lock=True)
	credit = _prepare_credit(doc, store, lines, reason)
	summary = _preview(doc, store, lines, credit)
	prior = frappe.qb.DocType("Sales Invoice")
	prior_totals = (frappe.qb.from_(prior).select(prior.rounded_total, prior.grand_total)
		.where((prior.return_against == doc.name) & (prior.docstatus == 1) & (prior.is_return == 1))
		.for_update().run())
	if pos._money(summary["refund"] + sum(abs(rounded or total) for rounded, total in prior_totals)) > _total(doc):
		cashier._fail("return_limit", "Общая сумма возвратов превышает оплату продажи.", 409)
	_save(credit, submit=True)
	if -_total(credit) != summary["refund"] or pos._money(credit.outstanding_amount) != -summary["refund"]:
		cashier._fail("configuration", "Проведённый кредит отличается от рассчитанного обязательства.", 409)
	cost = ledger_amounts([credit.name]).get(credit.name, 0)
	return credit, {**summary, "credit": credit.name, "write_off": None, "cost": cost,
		"margin_change": pos._money(cost - summary["refund"]), "outstanding": summary["refund"]}


@cashier._endpoint("POST")
def preview(**fields):
	cashier._fields(fields, ("sale", "items", "reason"))
	doc, store = _sale(fields["sale"])
	reason = cashier._text(fields["reason"], 500)
	lines = _plan(doc, fields["items"])
	return _preview(doc, store, lines, _prepare_credit(doc, store, lines, reason, preview=True))


@cashier._endpoint("POST", retry=True)
def create(**fields):
	cashier._fields(fields, ("sale", "items", "reason", "key"))
	doc, store = _sale(fields["sale"], lock=True)
	reason = cashier._text(fields["reason"], 500)
	identity = _id(doc.company, fields["key"], "credit", fields, namespace="customer_returns")
	prior = _previous(identity)
	if prior:
		return prior
	_, result = _post_credit(doc, store, fields["items"], reason)
	return _remember(identity, result)


def _shift(store, company, name, mode):
	if name is None or name == "":
		return None
	shift = frappe.db.get_value("POS Opening Entry", cashier._text(name),
		["name", "pos_profile", "status", "docstatus", "company", "period_start_date"], as_dict=True, for_update=True)
	if (not shift or shift.company != company or shift.docstatus != 1 or shift.status != "Open"
		or getdate(shift.period_start_date) != getdate()):
		cashier._fail("shift", "Выберите открытую смену текущего дня исходной торговой точки.", 409)
	profile = frappe.get_doc("POS Profile", shift.pos_profile)
	if profile.warehouse != store.warehouse or profile.company != company or profile.disabled or not store.active:
		cashier._fail("shift", "Смена не относится к активной исходной точке.", 409)
	if mode:
		pos._mode(profile, mode)
	return shift.name


def settlement_totals(shift, *, lock=False):
	doc = frappe.qb.DocType("Payment Entry")
	query = (frappe.qb.from_(doc).select(doc.mode_of_payment, doc.payment_type, doc.paid_amount)
		.where((doc.retail_settlement_shift == shift) & (doc.docstatus == 1)))
	rows = (query.for_update() if lock else query).run()
	totals = defaultdict(lambda: {"refunds": 0, "receipts": 0})
	for mode, kind, amount in rows:
		totals[mode]["refunds" if kind == "Pay" else "receipts"] += flt(amount)
	return totals


def _payment(doc, related_credit, store, mode, shift, reference, reason):
	amount = pos._money(doc.outstanding_amount)
	if not amount:
		cashier._fail("settled", "Задолженность уже погашена.", 409)
	mode = cashier._text(mode) if mode else related_credit.retail_return_mode
	if mode != related_credit.retail_return_mode and not reason:
		cashier._fail("payment_reason", "Укажите основание смены способа оплаты.")
	shift = _shift(store, doc.company, shift, mode)
	account, kind, account_type = _mode_account(mode, doc.company, doc.currency)
	if (kind == "Bank" or account_type == "Bank") and not reference:
		cashier._fail("invalid_reference", "Для карты, СБП или банка укажите номер фактического платежа.")
	if doc.currency != doc.party_account_currency or doc.conversion_rate != 1:
		cashier._fail("native_workflow", "Валютный документ требует расчёта в ERPNext.", 409)
	direction = "Pay" if amount < 0 else "Receive"
	with cashier._posting_permissions():
		payment = get_payment_entry("Sales Invoice", doc.name, bank_account=account, payment_type=direction)
	if len(payment.references) != 1 or payment.deductions:
		cashier._fail("native_workflow", "Проверьте график платежей и авансы счёта в ERPNext.", 409)
	if (payment.paid_from, payment.paid_to) != ((account, doc.debit_to) if amount < 0 else (doc.debit_to, account)):
		cashier._fail("configuration", "Проверьте платёжный счёт и счёт расчётов.", 409)
	payment.update({"paid_amount": abs(amount), "received_amount": abs(amount), "mode_of_payment": mode,
		"reference_no": reference or None, "reference_date": getdate(), "retail_return_invoice": related_credit.name,
		"retail_payment_basis": reason, "retail_settlement_shift": shift})
	payment.references[0].allocated_amount = amount
	payment.flags.retail_adjustment = True
	_save(payment, submit=True)
	if pos._money(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount", for_update=True)):
		cashier._fail("unsettled", "Платёж не погасил задолженность. Проверьте настройки расчётов.", 409)
	return {"payment": payment.name, "amount": abs(amount), "kind": direction, "mode": mode,
		"shift": shift, "credit": related_credit.name, "outstanding": 0}


def _payment_arguments(fields):
	return (fields["mode"], fields["shift"], cashier._text(fields["reference"]) if fields["reference"] else "",
		cashier._text(fields["payment_reason"], 500) if fields["payment_reason"] else "")


@cashier._endpoint("POST", retry=True)
def pay(**fields):
	cashier._fields(fields, ("credit", "mode", "shift", "reference", "payment_reason", "key"))
	name = cashier._text(fields["credit"])
	source = frappe.db.get_value("Sales Invoice", name, "return_against")
	if not source:
		cashier._fail("forbidden", "Возврат недоступен.", 403)
	doc, store = _sale(source, lock=True)
	identity = _id(doc.company, fields["key"], "payout", fields, namespace="customer_returns")
	prior = _previous(identity)
	if prior:
		return prior
	credit = frappe.get_doc("Sales Invoice", name, for_update=True)
	if credit.docstatus != 1 or not credit.is_return or credit.retail_return_store != store.name:
		cashier._fail("forbidden", "Возврат недоступен.", 403)
	result = _payment(credit, credit, store, *_payment_arguments(fields))
	return _remember(identity, result)


def _offset(credit, exchange, value):
	if credit.debit_to != exchange.debit_to:
		cashier._fail("configuration", "Для обмена требуется один счёт расчётов с покупателем.", 409)
	entry = frappe.new_doc("Journal Entry")
	entry.update({"voucher_type": "Journal Entry", "company": credit.company, "posting_date": getdate(),
		"retail_customer_return": credit.name, "user_remark": credit.retail_return_reason})
	entry.flags.retail_adjustment = True
	for invoice, side in ((credit, "debit"), (exchange, "credit")):
		entry.append("accounts", {"account": invoice.debit_to, "party_type": "Customer", "party": invoice.customer,
			"reference_type": "Sales Invoice", "reference_name": invoice.name, "cost_center": invoice.cost_center,
			side + "_in_account_currency": value, "exchange_rate": 1})
	return _save(entry, submit=True).name


def _replacement(doc, store, basket, credit=None):
	if not store.active:
		cashier._fail("inactive_store", "Для обмена нужна активная торговая точка.", 409)
	profile = frappe.get_doc("POS Profile", store.pos_template)
	profile.customer = doc.customer
	invoice, _, snapshot = pos.prepare(profile, basket, check_stock=bool(credit))
	invoice.update({"is_pos": 0, "is_created_using_pos": 0, "retail_exchange_return": credit.name if credit else None,
		"retail_return_mode": _mode(doc), "debit_to": doc.debit_to, "customer": doc.customer})
	invoice.set("payments", [])
	invoice.flags.retail_adjustment = True
	return invoice, snapshot


@cashier._endpoint("POST", retry=True)
def exchange(**fields):
	cashier._fields(fields, ("sale", "items", "reason", "replacement", "mode", "shift", "reference",
		"payment_reason", "confirmed_delta", "key"))
	doc, store = _sale(fields["sale"], lock=True)
	identity = _id(doc.company, fields["key"], "exchange", fields, namespace="customer_returns")
	prior = _previous(identity)
	if prior:
		return prior
	return _exchange(doc, store, fields, identity)


def _exchange(doc, store, fields, identity, *, register=False):
	basket = cashier._basket(fields["replacement"])
	reason = cashier._text(fields["reason"], 500)
	delta = fields["confirmed_delta"]
	if type(delta) not in (int, float):
		cashier._fail("invalid_amount", "Подтвердите рассчитанную разницу обмена.")
	cashier._money(abs(delta))
	# Lock the selected shift before Items, matching ordinary POS checkout.
	_shift(store, doc.company, fields["shift"], None)
	for sku in sorted({item.item_code for item in doc.items} | {sku for sku, _ in basket}):
		frappe.db.get_value("Item", sku, "name", for_update=True)
	credit, result = _post_credit(doc, store, fields["items"], reason)
	replacement, snapshot = _replacement(doc, store, basket, credit)
	if delta != pos._money(snapshot["total"] - result["refund"]):
		cashier._fail("price_changed", "Разница обмена изменилась. Обновите предварительный расчёт.", 409)
	_save(replacement, submit=True)
	if _total(replacement) != snapshot["total"] or replacement.currency != doc.currency:
		cashier._fail("price_changed", "Итог новой продажи изменился.", 409)
	offset = _offset(credit, replacement, min(result["refund"], snapshot["total"]))
	credit.reload()
	replacement.reload()
	if (pos._money(credit.outstanding_amount), pos._money(replacement.outstanding_amount)) != (min(0, delta), max(0, delta)):
		cashier._fail("unsettled", "Зачёт стоимости обмена не выполнился.", 409)
	payment = None
	if delta:
		payment = _payment(credit if delta < 0 else replacement, credit, store, *_payment_arguments(fields))
	return _remember(identity, {**({"credit": credit.name, "sale": doc.name} if register else result), "outstanding": 0, "replacement": replacement.name, "offset": offset,
		"delta": delta, "payment": payment})


@cashier._endpoint("POST")
def exchange_preview(**fields):
	cashier._fields(fields, ("sale", "items", "reason", "replacement"))
	doc, store = _sale(fields["sale"], lock=True)
	reason = cashier._text(fields["reason"], 500)
	lines = _plan(doc, fields["items"])
	result = _preview(doc, store, lines, _prepare_credit(doc, store, lines, reason, preview=True))
	_, snapshot = _replacement(doc, store, cashier._basket(fields["replacement"]))
	return {**result, "replacement": snapshot, "delta": pos._money(snapshot["total"] - result["refund"])}


@cashier._endpoint("POST", retry=True)
def disposition(**fields):
	"""One explicit owner decision per quarantined credit line, including legacy issue protection."""
	cashier._fields(fields, ("sale", "credit", "row", "action", "key"))
	doc, store = _sale(fields["sale"], lock=True)
	identity = _id(doc.company, fields["key"], "disposition", fields, namespace="customer_returns")
	if prior := _previous(identity):
		return prior
	action = cashier._text(fields["action"])
	name = cashier._text(fields["credit"])
	if action not in ("release", "issue") or not frappe.db.get_value("Sales Invoice",
		{"name": name, "docstatus": 1, "return_against": doc.name, "is_return": 1,
			"retail_return_store": store.name}, "name", for_update=True):
		cashier._fail("credit", "Проверьте исходный возврат.")
	row = frappe.db.get_value("Sales Invoice Item", {"name": cashier._text(fields["row"]), "parent": name},
		["name", "item_code", "qty", "stock_qty", "stock_uom", "warehouse", "cost_center",
			"retail_return_condition"], as_dict=True, for_update=True)
	if (not row or row.stock_qty >= 0 or row.qty != row.stock_qty
		or row.retail_return_condition not in ("damaged", "defect", "review")
		or not frappe.db.get_value("Warehouse", {"name": row.warehouse, "company": doc.company,
			"retail_quarantine_store": store.name, "disabled": 0}, "name", for_update=True)):
		cashier._fail("quarantine", "Выберите товар из карантина.")
	entry = frappe.qb.DocType("Stock Entry")
	previous = (frappe.qb.from_(entry).select(entry.retail_credit_line)
		.where((entry.retail_customer_return == name) & (entry.docstatus == 1)).for_update().run())
	if any(not key or key == row.name for key, in previous):
		cashier._fail("resolved", "По возврату уже есть складское решение.", 409)
	purpose = "Material Transfer" if action == "release" else "Material Issue"
	movement = frappe.new_doc("Stock Entry")
	movement.update({"company": doc.company, "stock_entry_type": purpose, "purpose": purpose,
		"retail_customer_return": name, "retail_credit_line": row.name, "remarks": "Карантин · " + name})
	movement.flags.retail_adjustment = True
	movement.append("items", {"item_code": row.item_code, "qty": -row.qty, "uom": row.stock_uom,
		"stock_uom": row.stock_uom, "conversion_factor": 1, "s_warehouse": row.warehouse,
		"t_warehouse": store.warehouse if action == "release" else None, "cost_center": row.cost_center,
		"expense_account": frappe.db.get_value("Company", doc.company, "stock_adjustment_account")})
	return _remember(identity, {"movement": _save(movement, submit=True).name})
