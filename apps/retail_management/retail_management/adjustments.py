"""Store-scoped projections and atomic cashier settlement using the stage 11 engine."""
import frappe
from frappe.query_builder import Order
from frappe.utils import getdate

from retail_management import cashier, pos, returns
from retail_management.barcodes import registered_parent
from retail_management.purchases import _id, _previous, _remember
from retail_management.returns_views import _sale_predicate


@cashier._endpoint("GET")
def find(**fields):
	cashier._fields(fields, ("text", "date", "page"))
	profile = cashier._scope()
	cashier._shift(profile)
	page = pos._page(fields["page"])
	doc = frappe.qb.DocType("Sales Invoice")
	p = frappe.qb.DocType("POS Profile")
	query = (frappe.qb.from_(doc).join(p).on(doc.pos_profile == p.name)
		.select(doc.name, doc.posting_date, doc.posting_time, doc.rounded_total, doc.grand_total)
		.where((p.warehouse == profile.warehouse) & (doc.company == profile.company)
			& (doc.docstatus == 1) & (doc.update_stock == 1) & (doc.outstanding_amount == 0)
			& _sale_predicate(doc)))
	if fields["date"]:
		date = cashier._text(fields["date"], 10)
		try:
			if str(getdate(date)) != date:
				raise ValueError
		except (ValueError, frappe.ValidationError):
			cashier._fail("date", "Проверьте дату чека.")
		query = query.where(doc.posting_date == date)
	if fields["text"]:
		text = cashier._text(fields["text"])
		mask = "%" + text.replace("%", "").replace("_", "").replace(chr(92), "") + "%"
		item = frappe.qb.DocType("Sales Invoice Item")
		matches = frappe.qb.from_(item).select(item.parent).where(
			(item.item_code == (registered_parent(text) or text)) | item.item_code.like(mask)
			| item.item_name.like(mask))
		query = query.where(doc.name.like(mask) | doc.name.isin(matches))
	rows = query.orderby(doc.posting_date, doc.posting_time, doc.name, order=Order.desc).offset(
		(page - 1) * 20).limit(21).run(as_dict=True)
	return {"rows": rows[:20], "next": len(rows) > 20}


def _source(profile, fields, lock=False):
	doc, store = returns._sale(fields["sale"], profile=profile, lock=lock)
	if doc.outstanding_amount or not store.active:
		cashier._fail("sale", "Для возврата нужен оплаченный чек действующей точки.")
	return doc, store


@cashier._endpoint("GET")
def lines(**fields):
	cashier._fields(fields, ("sale",))
	profile = cashier._scope()
	cashier._shift(profile)
	doc, _ = _source(profile, fields)
	prior = returns._returned(doc.name)
	return {"mode": returns._mode(doc), "rows": [
		{"row": row.name, "sku": row.item_code, "name": row.item_name,
			"price": pos._money(row.net_amount / row.qty), "remaining": row.qty - prior[row.name][0]}
		for row in doc.items if row.qty > prior[row.name][0]]}


BASE = ("sale", "items", "reason", "replacement", "shift")


def _validate(profile, fields):
	shift = cashier._shift(profile, lock=True)
	if shift.name != fields["shift"] or getdate(shift.period_start_date) != getdate():
		cashier._fail("shift", "Откройте свою смену за сегодня.", 409)
	if not fields["items"] or not isinstance(fields["replacement"], list):
		cashier._fail("items", "Выберите позиции возврата.")
	cashier._text(fields["reason"], 500)
	return _source(profile, fields, lock=True)


@cashier._endpoint("POST", retry=True)
def preview(**fields):
	cashier._fields(fields, BASE)
	doc, store = _validate(cashier._scope(lock=True), fields)
	selected = returns._plan(doc, fields["items"], lock=True)
	credit = returns._prepare_credit(doc, store, selected, fields["reason"], preview=True)
	refund = returns._preview(doc, store, selected, credit)["refund"]
	total = 0
	if fields["replacement"]:
		_, snapshot = returns._replacement(doc, store, cashier._basket(fields["replacement"]))
		total = snapshot["total"]
	return {"refund": refund, "total": total, "delta": pos._money(total - refund)}


@cashier._endpoint("POST", retry=True)
def submit(**fields):
	cashier._fields(fields, (*BASE, "confirmed_delta", "mode", "reference", "payment_reason", "key"))
	profile = cashier._scope(lock=True)
	identity = _id(profile.company, fields["key"], "settle", fields, namespace="register:" + profile.name)
	if prior := _previous(identity):
		return prior
	doc, store = _validate(profile, fields)
	if fields["replacement"]:
		return returns._exchange(doc, store, fields, identity, register=True)
	credit, summary = returns._post_credit(doc, store, fields["items"], fields["reason"])
	delta = fields["confirmed_delta"]
	if type(delta) not in (float, int) or delta != -summary["refund"]:
		cashier._fail("price_changed", "Сумма изменилась. Повторите расчёт.", 409)
	payment = returns._payment(credit, credit, store, *returns._payment_arguments(fields))
	return _remember(identity, {"sale": doc.name, "credit": credit.name, "delta": delta, "payment": payment})
