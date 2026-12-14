"""Owner projections of retail sales, adjustments and discount approvals."""

import json
from collections import defaultdict
from datetime import timedelta

import frappe
from frappe.query_builder import Order
from frappe.query_builder.functions import Coalesce, IfNull, Sum
from frappe.utils import getdate, now_datetime
from erpnext.stock.utils import _get_incoming_rate

from retail_management import cashier, discounts, pos, returns, staff
from retail_management.barcodes import registered_parent
from retail_management.catalog_schema import ALIASES
from retail_management.purchases import _date
from retail_management.store_model import STORE


@cashier._endpoint("GET")
def options(**fields):
	cashier._fields(fields)
	companies = staff._companies()
	stores = frappe.get_all(STORE, filters={"company": ["in", companies]},
		fields=["name", "company", "warehouse", "store_name"], order_by="store_name")
	profiles = frappe.get_all("POS Profile", filters={"company": ["in", companies]},
		fields=["name", "company", "warehouse", "selling_price_list"])
	shifts = frappe.get_all("POS Opening Entry",
		filters={"company": ["in", companies], "status": "Open", "docstatus": 1,
			"period_start_date": [">=", str(getdate())]},
		fields=["name", "pos_profile", "user"], limit=200)
	modes = frappe.get_all("Mode of Payment Account", filters={"company": ["in", companies],
		"parenttype": "Mode of Payment"}, fields=["parent as name", "company"])
	employees = frappe.get_all("Sales Invoice", filters={"company": ["in", companies], "is_created_using_pos": 1,
		"docstatus": 1}, distinct=True, pluck="owner")
	users = frappe.get_all("User", filters={"name": ["in", employees]}, fields=["name", "full_name"]) if employees else []
	return {"employees": users, "stores": stores, "profiles": profiles, "shifts": shifts, "modes": modes,
		"companies": companies, "today": getdate()}


def _period(start, end):
	start, end = _date(start), _date(end)
	if not start <= end <= start + timedelta(days=366):
		cashier._fail("invalid_date", "Укажите период не длиннее года.")
	return start, end


def _query(companies, store, start, end):
	doc = frappe.qb.DocType("Sales Invoice")
	profile = frappe.qb.DocType("POS Profile")
	source = frappe.qb.DocType("Sales Invoice").as_("original")
	outlet = frappe.qb.DocType(STORE)
	query = (frappe.qb.from_(doc).left_join(source).on(source.name == doc.return_against)
		.left_join(profile).on(profile.name == Coalesce(source.pos_profile, doc.pos_profile))
		.join(outlet).on((outlet.company == doc.company) & (outlet.warehouse == profile.warehouse))
		.where((doc.docstatus == 1) & doc.company.isin(companies) & doc.posting_date[start:end]))
	if store:
		query = query.where(outlet.name == cashier._text(store))
	return doc, outlet, query


def _sale_predicate(doc):
	return (doc.is_return == 0) & ((doc.is_created_using_pos == 1) | (IfNull(doc.retail_exchange_return, "") != ""))


def _discount_rows(names):
	if not names:
		return {}
	rows = frappe.get_all(discounts.REQUEST, filters={"name": ["in", list(names)]},
		fields=["name", "snapshot", "decision", "decided_by", "decided_at", "basis"])
	return {row.name: row for row in rows}


@cashier._endpoint("GET")
def sales(**fields):
	cashier._fields(fields, ("from_date", "to_date", "store", "employee", "item", "number", "status", "page"))
	companies = staff._companies()
	start, end = _period(fields["from_date"], fields["to_date"])
	doc, outlet, query = _query(companies, fields["store"], start, end)
	item = frappe.qb.DocType("Sales Invoice Item")
	credit = frappe.qb.DocType("Sales Invoice").as_("credit")
	returned = (frappe.qb.from_(credit).select(credit.return_against, Sum(-credit.total_qty).as_("qty"))
		.where((credit.is_return == 1) & (credit.docstatus == 1) & credit.company.isin(companies))
		.groupby(credit.return_against)).as_("returned")
	query = (query.left_join(returned).on(returned.return_against == doc.name)
		.select(doc.name, doc.posting_date, doc.posting_time, doc.owner, doc.total_qty, doc.currency,
			doc.rounded_total, doc.grand_total, doc.retail_discount_request, doc.retail_return_mode,
			outlet.name.as_("store"), IfNull(returned.qty, 0).as_("returned_qty")).where(_sale_predicate(doc)))
	if fields["employee"]:
		query = query.where(doc.owner == cashier._text(fields["employee"]))
	if fields["number"]:
		query = query.where(doc.name == cashier._text(fields["number"]))
	if fields["item"]:
		text = cashier._text(fields["item"])
		code = registered_parent(text) or text
		query = query.where(doc.name.isin(frappe.qb.from_(item).select(item.parent).where(item.item_code == code)))
	status = fields["status"]
	if status:
		predicates = {"none": IfNull(returned.qty, 0) == 0, "partial": (returned.qty > 0) & (returned.qty < doc.total_qty),
			"full": returned.qty >= doc.total_qty}
		if status not in predicates:
			cashier._fail("invalid_status", "Выберите статус возврата.")
		query = query.where(predicates[status])
	page = pos._page(fields["page"])
	rows = query.orderby(doc.posting_date, doc.posting_time, doc.name, order=Order.desc).offset(
		(page - 1) * pos.PAGE).limit(pos.PAGE + 1).run(as_dict=True)
	if not rows:
		return {"rows": [], "next": False}
	rows, more = rows[:pos.PAGE], len(rows) > pos.PAGE
	names = [row.name for row in rows]
	payments = {row.parent: row.mode_of_payment for row in frappe.get_all("Sales Invoice Payment",
		filters={"parenttype": "Sales Invoice", "parent": ["in", names]}, fields=["parent", "mode_of_payment"])}
	by_sale = defaultdict(float)
	for row in frappe.get_all("Sales Invoice", filters={"return_against": ["in", names], "docstatus": 1, "is_return": 1},
		fields=["return_against", "rounded_total", "grand_total"]):
		by_sale[row.return_against] -= row.rounded_total or row.grand_total
	approvals = _discount_rows({row.retail_discount_request for row in rows if row.retail_discount_request})
	for row in rows:
		row.total = returns._total(row)
		approval = approvals.get(row.retail_discount_request)
		row.before_discount = json.loads(approval.snapshot)["total"] if approval else row.total
		row.discount = pos._money(row.before_discount - row.total)
		row.mode = payments.get(row.name, row.retail_return_mode)
		row.refunded = pos._money(by_sale[row.name])
		row.status = "none" if not row.returned_qty else "partial" if row.returned_qty < row.total_qty else "full"
	return {"rows": rows, "next": more}


@cashier._endpoint("GET")
def sale(**fields):
	cashier._fields(fields, ("sale",))
	doc, store = returns._sale(fields["sale"])
	returned = returns._returned(doc.name)
	costs = returns.ledger_amounts([doc.name], details=True)
	approval = _discount_rows({doc.retail_discount_request}).get(doc.retail_discount_request) if doc.retail_discount_request else None
	prices = {row["sku"]: row for row in json.loads(approval.snapshot)["items"]} if approval else {}
	attrs = defaultdict(dict)
	for row in frappe.get_all("Item Variant Attribute", filters={"parent": ["in", [x.item_code for x in doc.items]],
		"parenttype": "Item"}, fields=["parent", "attribute", "attribute_value"]):
		attrs[row.parent][row.attribute] = row.attribute_value
	lines = []
	for row in doc.items:
		qty, _ = returned[row.name]
		size, color = (next((attrs[row.item_code][key] for key in group if key in attrs[row.item_code]), None)
			for group in ALIASES)
		original = prices.get(row.item_code, {})
		lines.append({"row": row.name, "sku": row.item_code, "name": row.item_name, "size": size, "color": color,
			"qty": row.qty, "returned": qty, "available": row.qty - qty, "rate": original.get("price", row.rate),
			"paid": row.net_amount, "discount": pos._money(original.get("amount", row.net_amount) - row.net_amount),
			"cost": -costs.get(row.name, 0)})
	credits = frappe.get_all("Sales Invoice", filters={"return_against": doc.name, "docstatus": 1, "is_return": 1},
		fields=["name", "posting_date", "creation", "owner", "rounded_total", "grand_total", "outstanding_amount",
			"retail_return_reason", "retail_return_store", "retail_return_mode"], order_by="creation desc")
	related = [row.name for row in credits]
	links = defaultdict(lambda: defaultdict(list))
	for doctype, field, key in (("Stock Entry", "retail_customer_return", "writeoffs"),
		("Journal Entry", "retail_customer_return", "offsets"), ("Payment Entry", "retail_return_invoice", "payments"),
		("Sales Invoice", "retail_exchange_return", "replacements")):
		if related:
			extra = ["mode_of_payment", "paid_amount", "payment_type", "retail_payment_basis", "retail_settlement_shift",
				"reference_no"] if doctype == "Payment Entry" else []
			for row in frappe.get_all(doctype, filters={field: ["in", related], "docstatus": 1},
				fields=["name", field, "creation", "owner", *extra]):
				links[row[field]][key].append(row)
	conditions = defaultdict(list)
	if related:
		for row in frappe.get_all("Sales Invoice Item", filters={"parent": ["in", related], "docstatus": 1},
			fields=["parent", "item_code", "qty", "retail_return_condition", "warehouse"]):
			conditions[row.parent].append(row)
	for row in credits:
		row.amount = -returns._total(row)
		row.remaining = -pos._money(row.outstanding_amount)
		row.links = links[row.name]
		row.conditions = conditions[row.name]
	return {"sale": doc.name, "store": store.name, "warehouse": store.warehouse, "currency": doc.currency,
		"owner": doc.owner, "date": doc.posting_date, "time": str(doc.posting_time), "mode": returns._mode(doc),
		"total": returns._total(doc), "lines": lines, "credits": credits, "approval": approval,
		"origin": doc.retail_exchange_return}


@cashier._endpoint("GET")
def financial(**fields):
	cashier._fields(fields, ("from_date", "to_date", "store"))
	companies = staff._companies()
	start, end = _period(fields["from_date"], fields["to_date"])
	doc, outlet, query = _query(companies, fields["store"], start, end)
	native_sources = frappe.qb.DocType("Sales Invoice").as_("source")
	sources = frappe.qb.from_(native_sources).select(native_sources.name).where(_sale_predicate(native_sources))
	rows = (query.select(doc.name, doc.company, doc.currency, doc.is_return, doc.rounded_total,
		doc.grand_total, doc.retail_discount_request, outlet.name.as_("store"))
		.where(_sale_predicate(doc) | ((doc.is_return == 1) & doc.return_against.isin(sources))).run(as_dict=True))
	costs = returns.ledger_amounts([row.name for row in rows])
	approvals = _discount_rows({row.retail_discount_request for row in rows if row.retail_discount_request})
	groups = defaultdict(lambda: defaultdict(float))
	for row in rows:
		values = groups[row.company, row.currency, row.store]
		amount, cost = returns._total(row), costs.get(row.name, 0)
		if row.is_return:
			values["returns"] -= amount
			values["restored"] += cost
		else:
			approval = approvals.get(row.retail_discount_request)
			before = json.loads(approval.snapshot)["total"] if approval else amount
			values["gross"] += before
			values["discounts"] += before - amount
			values["sales"] += amount
			values["cost"] -= cost
	result = []
	for (company, currency, store), v in sorted(groups.items()):
		v["net_revenue"] = v["sales"] - v["returns"]
		v["net_cost"] = v["cost"] - v["restored"]
		v["margin"] = v["net_revenue"] - v["net_cost"]
		result.append({"company": company, "currency": currency, "store": store,
			**{key: pos._money(v[key]) for key in ("gross", "discounts", "sales", "returns", "net_revenue",
				"cost", "restored", "net_cost", "margin")}})
	return result


def _estimated_cost(row, snapshot):
	stamp = now_datetime()
	return pos._money(sum(item["qty"] * _get_incoming_rate({"item_code": item["sku"],
		"warehouse": row.warehouse, "qty": -item["qty"], "company": row.company,
		"posting_date": stamp.date(), "posting_time": stamp.time(), "voucher_type": "Sales Invoice"},
		raise_error_if_no_rate=False) for item in snapshot["items"]))


@cashier._endpoint("GET")
def requests(**fields):
	cashier._fields(fields, ("page",))
	companies = staff._companies()
	page = pos._page(fields["page"])
	rows = frappe.get_all(discounts.REQUEST, filters={"company": ["in", companies]},
		fields=["name", "company", "warehouse", "shift", "owner", "creation", "state", "basis", "decided_by",
			"decided_at", "decision", "expires_at", "snapshot", "terms", "sale"],
		order_by="creation desc, name desc", start=(page - 1) * pos.PAGE, limit=pos.PAGE + 1)
	for row in rows[:pos.PAGE]:
		snapshot = json.loads(row.snapshot)
		row.state = discounts._projection(row)["state"]
		row.snapshot = snapshot
		row.terms = json.loads(row.terms) if row.terms else None
	return {"rows": rows[:pos.PAGE], "next": len(rows) > pos.PAGE}


@cashier._endpoint("POST")
def discount_preview(**fields):
	cashier._fields(fields, ("request", "kind", "sku", "value"))
	companies = staff._companies()
	row = frappe.db.get_value(discounts.REQUEST, cashier._text(fields["request"]),
		["company", "warehouse", "snapshot"], as_dict=True)
	if not row or row.company not in companies:
		cashier._fail("forbidden", "Запрос недоступен.", 403)
	snapshot = json.loads(row.snapshot)
	terms = discounts._terms(fields, snapshot)
	cost = _estimated_cost(row, snapshot)
	return {**terms, "cost": cost, "total": snapshot["total"],
		"before_margin": pos._money(snapshot["total"] - cost), "margin": pos._money(terms["estimate"] - cost)}
