"""Read projections over native purchase and payment documents."""

import re
from collections import defaultdict
from urllib.parse import quote

import frappe
from frappe.query_builder import Order
from frappe.query_builder.functions import IfNull, Lower, Max, Min, Sum
from frappe.utils import flt
from pypika.terms import Case

from retail_management import catalog, purchase_access, purchases
from retail_management.cashier import _endpoint, _fail, _fields, _text
from retail_management.catalog import _input
from retail_management.store_model import STORE

PAGE = 30


def _receipts(company, fields):
	doc = frappe.qb.DocType("Purchase Receipt")
	line = frappe.qb.DocType("Purchase Receipt Item")
	store = frappe.qb.DocType(STORE)
	warehouses = (frappe.qb.from_(line).select(line.parent, Min(line.warehouse).as_("warehouse"))
		.groupby(line.parent).having(Min(line.warehouse) == Max(line.warehouse))).as_("receipt_warehouse")
	query = (frappe.qb.from_(doc).join(warehouses).on(warehouses.parent == doc.name)
		.join(store).on((store.warehouse == warehouses.warehouse) & (store.company == doc.company))
		.where(doc.company == company))
	for name, column in (("supplier", doc.supplier), ("store", store.name)):
		if fields.get(name):
			value = _text(fields[name])
			if name == "store":
				purchases._store(company, value)
			query = query.where(column == value)
	start = purchases._date(fields["from_date"]) if fields.get("from_date") else None
	end = purchases._date(fields["to_date"]) if fields.get("to_date") else None
	if start and end and start > end:
		_fail("invalid_period", "Начало периода должно предшествовать окончанию.")
	if start:
		query = query.where(doc.posting_date >= start)
	if end:
		query = query.where(doc.posting_date <= end)
	return query, doc, store


def _payment_stats(company):
	invoice = frappe.qb.DocType("Purchase Invoice")
	line = frappe.qb.DocType("Purchase Invoice Item")
	payment = frappe.qb.DocType("Payment Entry")
	ref = frappe.qb.DocType("Payment Entry Reference")
	paid = (frappe.qb.from_(ref).join(payment).on(ref.parent == payment.name)
		.select(ref.reference_name, Sum(ref.allocated_amount).as_("paid"))
		.where((payment.docstatus == 1) & (payment.company == company) & (payment.payment_type == "Pay")
			& (ref.reference_doctype == "Purchase Invoice"))
		.groupby(ref.reference_name)).as_("payments")
	links = (frappe.qb.from_(line).select(line.purchase_receipt, line.parent)
		.where(line.purchase_receipt.isnotnull() & (line.purchase_receipt != "")).distinct()).as_("invoice_links")
	total = Case().when(invoice.rounded_total != 0, invoice.rounded_total).else_(invoice.grand_total)
	return (frappe.qb.from_(links).join(invoice).on(links.parent == invoice.name)
		.left_join(paid).on(paid.reference_name == invoice.name)
		.select(links.purchase_receipt, Sum(total).as_("billed"),
			Sum(invoice.outstanding_amount).as_("due"), Sum(IfNull(paid.paid, 0)).as_("paid"))
		.where((invoice.company == company) & (invoice.docstatus == 1) & (invoice.is_return == 0))
		.groupby(links.purchase_receipt)).as_("billing")


def _payment_status(billed, due, paid):
	if not billed:
		return "no_invoice"
	if flt(due, 2) <= 0:
		return "paid" if flt(paid, 2) >= flt(billed, 2) else "settled"
	return "partial" if flt(paid, 2) > 0 else "unpaid"


@_endpoint("GET")
def listing(**fields):
	_fields(fields, ("company", "supplier", "store", "from_date", "to_date", "number", "sku",
		"state", "payment_state", "page"))
	company = purchase_access.company(fields["company"])
	if not re.fullmatch(r"[1-9][0-9]{0,5}", str(fields["page"])):
		_fail("invalid_page", "Неверный номер страницы.")
	page = int(fields["page"])
	query, doc, store = _receipts(company, fields)
	billing = _payment_stats(company)
	query = query.left_join(billing).on(billing.purchase_receipt == doc.name)
	if fields["number"]:
		mask = "%" + _input(fields["number"], 140).lower().replace("%", "").replace("_", "") + "%"
		query = query.where(Lower(doc.name).like(mask) | Lower(doc.supplier_delivery_note).like(mask))
	if fields["sku"]:
		line = frappe.qb.DocType("Purchase Receipt Item")
		query = query.where(doc.name.isin(frappe.qb.from_(line).select(line.parent).where(line.item_code == _text(fields["sku"]))))
	state = fields["state"]
	states = {"draft": doc.docstatus == 0, "received": (doc.docstatus == 1) & (doc.is_return == 0),
		"returned": (doc.docstatus == 1) & (doc.is_return == 1), "cancelled": doc.docstatus == 2}
	if state:
		if state not in states:
			_fail("invalid_state", "Выберите допустимый статус поступления.")
		query = query.where(states[state])
	payment = fields["payment_state"]
	if payment:
		statuses = {"no_invoice": billing.billed.isnull(),
			"paid": billing.billed.notnull() & (billing.due <= 0) & (billing.paid >= billing.billed),
			"settled": billing.billed.notnull() & (billing.due <= 0) & (billing.paid < billing.billed),
			"partial": (billing.due > 0) & (billing.paid > 0),
			"unpaid": (billing.due > 0) & (billing.paid <= 0)}
		if payment not in statuses:
			_fail("invalid_state", "Выберите допустимый статус оплаты.")
		query = query.where(statuses[payment])
	rows = (query.select(doc.name, doc.posting_date, doc.supplier, doc.supplier_name,
		doc.supplier_delivery_note, doc.total_qty, doc.grand_total, doc.currency, doc.docstatus,
		doc.is_return, doc.owner, store.store_name, billing.billed, billing.due, billing.paid)
		.orderby(doc.posting_date, doc.posting_time, doc.name, order=Order.desc)
		.offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True))
	authors = {row.name: row.full_name for row in frappe.get_all("User",
		filters={"name": ["in", {row.owner for row in rows}]}, fields=["name", "full_name"])}
	for row in rows:
		row.payment_state = _payment_status(row.billed, row.due, row.paid)
		row.author = authors.get(row.owner, row.owner)
	return {"rows": rows[:PAGE], "page": page, "next": len(rows) > PAGE}


def supplier_summary(company, supplier, fields):
	query, doc, _ = _receipts(company, {**fields, "supplier": supplier})
	query = query.where(doc.docstatus == 1)
	incoming = doc.is_return == 0
	summary = query.select(Sum(Case().when(incoming, 1).else_(0)).as_("count"),
		Sum(Case().when(incoming, doc.base_grand_total).else_(0)).as_("received"),
		Sum(Case().when(doc.is_return == 1, -doc.base_grand_total).else_(0)).as_("returned"),
		Sum(Case().when(incoming, doc.total_qty).else_(0)).as_("qty"),
		Max(Case().when(incoming, doc.posting_date)).as_("last_date")).run(as_dict=True)[0]
	line = frappe.qb.DocType("Purchase Receipt Item")
	ids = query.where(incoming).select(doc.name)
	summary.products = (frappe.qb.from_(line).select(line.item_code, Max(line.item_name).as_("item_name"),
		Sum(line.stock_qty).as_("qty")).where(line.parent.isin(ids)).groupby(line.item_code)
		.orderby(line.item_code).limit(100).run(as_dict=True))
	return summary


def _link(doctype, name):
	if name and frappe.has_permission(doctype, "read", doc=name):
		return f"/desk/{frappe.scrub(doctype).replace('_', '-')}/{quote(name, safe='')}"
	return None


@_endpoint("GET")
def detail(**fields):
	_fields(fields, ("company", "receipt"))
	company = purchase_access.company(fields["company"])
	doc = purchases._receipt(company, fields["receipt"])
	store = purchases._receipt_store(doc)
	if not frappe.db.exists("Supplier", doc.supplier):
		_fail("not_found", "Поставщик не найден.", 404)
	invoice_names = purchases._invoice_names(doc)
	original = doc.return_against
	returns = frappe.get_all("Purchase Receipt", filters={"return_against": doc.name, "company": company},
		fields=["name", "posting_date", "docstatus", "grand_total", "remarks"], order_by="posting_date desc")
	credits = frappe.get_all("Purchase Invoice", filters={"return_against": ["in", invoice_names], "company": company},
		fields=["name", "posting_date", "docstatus", "grand_total", "outstanding_amount"], order_by="posting_date desc")
	references = frappe.qb.DocType("Payment Entry Reference")
	payment = frappe.qb.DocType("Payment Entry")
	payments = (frappe.qb.from_(references).join(payment).on(references.parent == payment.name)
		.select(payment.name, payment.posting_date, payment.mode_of_payment, payment.reference_no,
			payment.docstatus, references.allocated_amount, references.reference_name.as_("invoice"))
		.where((payment.company == company) & (references.reference_doctype == "Purchase Invoice")
			& references.reference_name.isin(invoice_names)).orderby(payment.posting_date, payment.name).run(as_dict=True)
		) if invoice_names else []
	activity = defaultdict(float)
	for row in payments:
		if row.docstatus == 1:
			activity[row.invoice] += row.allocated_amount
	invoices = frappe.get_all("Purchase Invoice", filters={"name": ["in", invoice_names]},
		fields=["name", "posting_date", "bill_no", "docstatus", "grand_total", "rounded_total", "outstanding_amount"])
	for row in invoices:
		row.paid = activity[row.name]
		row.payment_state = _payment_status(row.rounded_total or row.grand_total, row.outstanding_amount, row.paid)
	for doctype, rows in (("Purchase Receipt", returns), ("Purchase Invoice", [*invoices, *credits]),
		("Payment Entry", payments)):
		for row in rows:
			row.url = _link(doctype, row.name)
	prior = purchases._previous_returns(doc)
	orders = sorted({row.purchase_order for row in doc.items if row.purchase_order})
	lines = [{"row": row.name, "sku": row.item_code, "name": row.item_name, "qty": row.qty,
		"price": row.rate, "amount": row.net_amount, "returned": prior.get(row.name, 0)} for row in doc.items]
	return {"receipt": {"name": doc.name, "date": doc.posting_date, "supplier": doc.supplier,
		"supplier_name": doc.supplier_name, "delivery_note": doc.supplier_delivery_note, "status": doc.docstatus,
		"is_return": doc.is_return, "editable": purchases._editable(doc), "total": doc.grand_total, "qty": doc.total_qty, "version": str(doc.modified),
		"currency": doc.currency, "store": store.name, "source": original, "reason": doc.remarks,
		"url": _link("Purchase Receipt", doc.name)},
		"items": lines, "invoices": invoices, "payments": payments, "returns": returns, "credits": credits,
		"orders": [{"name": name, "url": _link("Purchase Order", name)} for name in orders]}


@_endpoint("GET")
def products(**fields):
	_fields(fields, ("company", "query", "category", "model", "size", "color", "page"))
	company = purchase_access.company(fields["company"])
	if not any(fields[key] for key in ("query", "category", "model", "size", "color")):
		return {"rows": [], "next": False}
	price_list = next(iter(catalog._lists(company)), None)
	return catalog._listing({**fields, "mode": "variants", "availability": "", "status": "active",
		"sort": "name"}, [], price_list)
