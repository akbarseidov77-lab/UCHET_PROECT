"""Approval for a single checkout and dated retail Item Prices."""

import json
from datetime import timedelta

import frappe
from frappe.query_builder.functions import IfNull
from frappe.utils import flt, get_datetime, getdate, now_datetime

from retail_management import cashier, pos, staff
from retail_management.purchases import _save

REQUEST = "Retail Discount Request"
TTL = timedelta(minutes=15)


def _get(scope, *, lock=False):
	return frappe.db.get_value(REQUEST, {"scope_key": scope}, "*", as_dict=True, for_update=lock)


def _valid(row):
	return row.expires_at and get_datetime(row.expires_at) >= now_datetime()


def _projection(row):
	if not row:
		return None
	state = "Expired" if row.state == "Approved" and not _valid(row) else row.state
	return {"request": row.name, "state": state, "expires": row.expires_at, "decision": row.decision}


@cashier._endpoint("POST", retry=True)
def request(**fields):
	cashier._fields(fields, ("key", "payment", "items", "quote", "reason"))
	profile = cashier._scope(lock=True)
	key, payment, basket = cashier._canonical({k: fields[k] for k in ("key", "payment", "items")})
	scope = pos.sale_scope(profile, key)
	basket_hash = cashier._hash([payment, basket])
	shift, _, _, _, current = pos._checkout(profile, payment, basket, check_stock=True)
	reason = cashier._text(fields["reason"], 500)
	old = _get(scope, lock=True)
	if old:
		if old.basket_hash != basket_hash or old.shift != shift.name or old.basis != reason:
			cashier._fail("key_conflict", "Запрос относится к другой корзине или основанию.", 409)
		return _projection(old)
	if frappe.db.exists(cashier.REQUEST, scope):
		cashier._fail("sale_completed", "Продажа уже проведена.", 409)
	pos._check_quote(scope, shift, fields, basket_hash, current)
	doc = frappe.get_doc({"doctype": REQUEST, "scope_key": scope, "company": profile.company,
		"warehouse": profile.warehouse, "shift": shift.name, "profile": profile.name,
		"state": "Pending", "basis": reason, "basket_hash": basket_hash, "snapshot": json.dumps(current)})
	doc.insert(ignore_permissions=True)
	return _projection(doc)


@cashier._endpoint("GET")
def status(**fields):
	cashier._fields(fields, ("key",))
	profile = cashier._scope()
	key = cashier._text(fields["key"], 80)
	row = _get(pos.sale_scope(profile, key))
	shift = cashier._shift(profile, must_exist=False)
	if row and shift and row.shift == shift.name:
		return _projection(row)
	return None


def _terms(fields, snapshot):
	kind = fields["kind"]
	target = fields["sku"]
	if kind not in ("percent", "fixed") or not isinstance(target, str):
		cashier._fail("invalid_discount", "Выберите процент или сумму и область скидки.")
	items = snapshot["items"]
	affected = [item for item in items if not target or item["sku"] == target]
	if not affected:
		cashier._fail("invalid_discount", "Артикул отсутствует в исходной корзине.")
	base = pos._money(sum(item["amount"] for item in affected))
	value = cashier._money(fields["value"])
	if kind == "percent" and not 0 < value < 100:
		cashier._fail("invalid_discount", "Процент скидки должен быть больше 0 и меньше 100.")
	discount = pos._money(base * value / 100 if kind == "percent" else value)
	if not 0 < discount < base:
		cashier._fail("invalid_discount", "Сумма скидки должна быть меньше стоимости выбранных товаров.")
	if target:
		estimate = pos._money(snapshot["total"] - discount)
	else:
		estimate = pos._money(snapshot["total"] * (1 - discount / base))
	return {"kind": kind, "sku": target, "value": value, "discount": discount, "estimate": estimate}


@cashier._endpoint("POST", retry=True)
def decide(**fields):
	action = fields.get("action")
	basic = ("request", "action", "reason")
	cashier._fields(fields, (*basic, "kind", "sku", "value") if action == "approve" else basic)
	companies = staff._companies()
	name = cashier._text(fields["request"])
	reason = cashier._text(fields["reason"], 500)
	if action not in ("approve", "reject", "cancel"):
		cashier._fail("invalid_fields", "Выберите решение.")
	row = frappe.db.get_value(REQUEST, name, ["company", "warehouse"], as_dict=True)
	if not row or row.company not in companies:
		cashier._fail("forbidden", "Запрос недоступен.", 403)
	frappe.db.get_value("Warehouse", row.warehouse, "name", for_update=True)
	doc = frappe.get_doc(REQUEST, name, for_update=True)
	if doc.state == "Approved" and action == "approve":
		terms = _terms(fields, json.loads(doc.snapshot))
		if json.loads(doc.terms) == terms and doc.decision == reason:
			return _projection(doc)
	if doc.state not in (("Pending", "Approved") if action == "cancel" else ("Pending",)):
		cashier._fail("invalid_state", "Решение по запросу уже зарегистрировано.", 409)
	if action == "approve":
		if frappe.db.get_value(cashier.REQUEST, doc.scope_key, "name", for_update=True):
			cashier._fail("sale_completed", "Продажа уже проведена.", 409)
		shift = frappe.db.get_value("POS Opening Entry", doc.shift,
			["status", "period_start_date", "docstatus", "user"], as_dict=True, for_update=True)
		if (not shift or shift.status != "Open" or shift.docstatus != 1 or shift.user != doc.owner
			or getdate(shift.period_start_date) != getdate()
			or get_datetime(doc.creation) + pos.TTL < now_datetime()):
			cashier._fail("invalid_state", "Котировка или смена завершена. Нужен новый запрос.", 409)
		doc.terms = json.dumps(_terms(fields, json.loads(doc.snapshot)))
		doc.expires_at = now_datetime() + TTL
	doc.state = {"approve": "Approved", "reject": "Rejected", "cancel": "Cancelled"}[action]
	doc.decision = reason
	doc.decided_at = now_datetime()
	doc.decided_by = frappe.session.user
	doc.save(ignore_permissions=True)
	return _projection(doc)


def apply(profile, scope, shift, basket_hash, doc, current):
	row = _get(scope, lock=True)
	if not row or row.state != "Approved":
		return current, None
	base = json.loads(row.snapshot)
	if (not _valid(row) or row.shift != shift.name or row.owner != frappe.session.user
		or row.profile != profile.name or row.basket_hash != basket_hash
		or pos.payable(base) != pos.payable(current)):
		cashier._fail("discount_changed", "Согласование истекло или условия изменились. Создайте новый запрос.", 409)
	terms = json.loads(row.terms)
	doc.disable_rounded_total = 1
	if terms["sku"]:
		item = next(item for item in doc.items if item.item_code == terms["sku"])
		# ERPNext applies this discount at the line amount precision and keeps the catalog unit rate.
		item.mapped_additional_discount_amount = terms["discount"] / item.stock_qty
	else:
		doc.apply_discount_on = "Net Total"
		doc.discount_amount = terms["discount"]
	with cashier._posting_permissions():
		doc.calculate_taxes_and_totals()
	doc.retail_discount_request = row.name
	result = summary(doc, current)
	if (not 0 < result["total"] < current["total"]
		or any(line["amount"] <= 0 for line in result["items"])
		or pos._money(doc.discount_amount) != terms["discount"]):
		cashier._fail("invalid_discount", "Не удалось применить скидку с точностью кассы.", 409)
	return result, row


def summary(doc, base):
	result = pos._invoice_values(doc)
	result["approval"] = doc.retail_discount_request
	result["before_discount"] = base["total"]
	result["discount"] = pos._money(base["total"] - result["total"])
	for item, source, row in zip(result["items"], base["items"], doc.items, strict=True):
		item["before_discount"] = source["amount"]
		item["amount"] = pos._money(row.net_amount)
		item["discount"] = pos._money(source["amount"] - item["amount"])
	return result


def use(row, sale):
	if row:
		frappe.db.set_value(REQUEST, row.name, {"state": "Used", "sale": sale})


@cashier._endpoint("POST", retry=True)
def seasonal(**fields):
	cashier._fields(fields, ("company", "price_list", "sku", "price", "start", "end", "reason"))
	company, name, sku = (cashier._text(fields[k]) for k in ("company", "price_list", "sku"))
	companies = staff._companies()
	if company not in companies:
		cashier._fail("forbidden", "Организация недоступна.", 403)
	try:
		start, end = (getdate(cashier._text(fields[k], 10)) for k in ("start", "end"))
	except (ValueError, frappe.ValidationError):
		cashier._fail("invalid_date", "Укажите даты в формате ГГГГ-ММ-ДД.")
	if not all(str(value) == fields[k] for k, value in (("start", start), ("end", end))) or not getdate() <= start <= end:
		cashier._fail("invalid_date", "Укажите будущий или текущий период действия цены.")
	price = cashier._money(fields["price"])
	reason = cashier._text(fields["reason"], 500)
	uom = frappe.db.get_value("Item", {"name": sku, "disabled": 0, "is_sales_item": 1, "has_variants": 0},
		"stock_uom", for_update=True)
	profiles = frappe.get_all("POS Profile", filters={"selling_price_list": name}, fields=["company", "customer"])
	if not uom or not profiles or {row.company for row in profiles} != {company}:
		cashier._fail("forbidden", "Выберите розничный прайс и артикул этой организации.", 403)
	ip = frappe.qb.DocType("Item Price")
	normal = (frappe.qb.from_(ip).select(ip.price_list_rate, ip.packing_unit)
		.where((ip.item_code == sku) & (ip.price_list == name) & ip.valid_upto.isnull()
			& (IfNull(ip.customer, "") == "") & (IfNull(ip.packing_unit, 0) <= 1)
			& (IfNull(ip.valid_from, "2000-01-01") <= start)
			& IfNull(ip.uom, "").isin(("", uom)))
		.orderby(ip.valid_from, order=frappe.qb.desc).limit(1).for_update().run(as_dict=True))
	if not normal or not 0 < price < normal[0].price_list_rate:
		cashier._fail("invalid_price", "Акционная цена должна быть меньше бессрочной розничной цены.")
	overlap = (frappe.qb.from_(ip).select(ip.name)
		.where((ip.item_code == sku) & (ip.price_list == name) & (IfNull(ip.valid_from, "2000-01-01") <= end)
			& (IfNull(ip.valid_upto, "2500-12-31") >= start)
			& (ip.valid_upto.isnotnull() | (IfNull(ip.customer, "") != "")
				| (ip.packing_unit > 1) | (ip.valid_from > start)))
		.limit(1).for_update().run())
	if overlap:
		cashier._fail("overlapping_price", "В этом периоде уже действует специальная или новая цена.", 409)
	row = frappe.new_doc("Item Price")
	row.update({"item_code": sku, "price_list": name, "price_list_rate": price, "uom": uom,
		"valid_from": start, "valid_upto": end, "packing_unit": 0 if normal[0].packing_unit == 1 else 1,
		"retail_seasonal_basis": reason,
		"retail_seasonal_company": company})
	return {"price": _save(row).name}
