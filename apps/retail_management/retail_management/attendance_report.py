"""Read-only joins of store attendance and the established retail sales projection."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

import frappe
from frappe.utils import getdate

from retail_management import attendance, cashier, finance, returns_views
from retail_management.store_model import STORE


def _stores(company):
	return frappe.get_all(
		STORE,
		filters={"company": company},
		fields=["name", "store_name", "cost_center"],
		order_by="store_name, name",
	)


def _company(name):
	if cashier._text(name) not in attendance.owner_companies():
		cashier._fail("company", "Организация недоступна.", 403)
	return name


@cashier._endpoint("GET")
def options(**fields):
	cashier._fields(fields, ("company",))
	companies = attendance.owner_companies()
	company = _company(fields["company"]) if fields["company"] else companies[0]
	return {"companies": companies, "company": company, "today": str(getdate()), "stores": _stores(company)}


def _sum_known(rows, key):
	values = [row[key] for row in rows if row[key] is not None]
	return sum(values) if values else None


def summarize(rows):
	def ratio(numerator, denominator, multiplier=1):
		return finance.money(numerator * multiplier / denominator) if denominator else None

	def conversion(key):
		valid = [row for row in rows if row[key] is not None and row["visitors"] is not None]
		return ratio(sum(row[key] for row in valid), sum(row["visitors"] for row in valid), 100)

	with_visitors = [row for row in rows if row["visitors"] is not None]
	return {
		**{key: _sum_known(rows, key) for key in attendance.FIELDS},
		"fitting_rate": conversion("fittings"),
		"purchase_rate": conversion("buyers"),
		"revenue_per_visitor": ratio(
			sum(row["revenue"] for row in with_visitors), sum(row["visitors"] for row in with_visitors)
		),
		"average_check": ratio(sum(row["sales"] for row in rows), sum(row["checks"] for row in rows)),
		"sold_qty": sum(row["sold_qty"] for row in rows),
		"coverage": {key: sum(row[key] is not None for row in rows) for key in attendance.FIELDS},
		"store_days": len(rows),
	}


def _period(company, stores, start, end):
	days = [(start + timedelta(days=i)) for i in range((end - start).days + 1)]
	sales = defaultdict(
		lambda: {"sales": Decimal(0), "revenue": Decimal(0), "checks": 0, "sold_qty": Decimal(0)}
	)
	store_by_center = {store.cost_center: store.name for store in stores}
	if stores:
		for row in finance.sale_rows([company], start, end):
			store = store_by_center.get(row.cost_center)
			if not store:
				continue
			values = row["values"]
			bucket = sales[(store, getdate(row.posting_date))]
			bucket["sales"] += values.get("sales", 0)
			bucket["revenue"] += values.get("sales", 0) - values.get("returns", 0)
			bucket["checks"] += values.get("sales_count", 0)
			bucket["sold_qty"] += values.get("sold_qty", 0)
	names = [store.name for store in stores]
	entries = (
		frappe.get_all(
			attendance.DAY,
			filters={"store": ["in", names], "day": ["between", [start, end]]},
			fields=["store", "day", "counters"],
		)
		if names
		else []
	)
	recorded = {(row.store, getdate(row.day)): attendance.counts(row) for row in entries}
	by_date, by_weekday, by_store = defaultdict(list), defaultdict(list), defaultdict(list)
	records = []
	for store in stores:
		for day in days:
			row = {**recorded.get((store.name, day), attendance.EMPTY), **sales[(store.name, day)]}
			by_date[day].append(row)
			by_weekday[day.weekday()].append(row)
			by_store[store.name].append(row)
			records.append(row)
	return {
		"totals": summarize(records),
		"chart": [{"date": str(day), **summarize(by_date[day])} for day in days],
		"weekdays": [summarize(by_weekday[i]) for i in range(7)],
		"stores": [
			{"store": store.name, "label": store.store_name, **summarize(by_store[store.name])}
			for store in stores
		],
	}


@cashier._endpoint("GET")
def report(**fields):
	cashier._fields(fields, ("company", "store", "start", "end", "previous_start", "previous_end"))
	company = _company(fields["company"])
	stores = _stores(company)
	if fields["store"]:
		stores = [store for store in stores if store.name == fields["store"]]
		if not stores:
			cashier._fail("store", "Торговая точка недоступна.", 403)
	start, end = returns_views._period(fields["start"], fields["end"])
	if fields["previous_start"] or fields["previous_end"]:
		previous_start, previous_end = returns_views._period(fields["previous_start"], fields["previous_end"])
	else:
		previous_end = start - timedelta(days=1)
		previous_start = previous_end - (end - start)
	return {
		"currency": frappe.db.get_value("Company", company, "default_currency"),
		"current": _period(company, stores, start, end),
		"previous": _period(company, stores, previous_start, previous_end),
		"previous_range": [str(previous_start), str(previous_end)],
	}
