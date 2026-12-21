"""Owner analytics over the existing financial and inventory projections."""

import csv
import io
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import frappe
from frappe.query_builder import Order
from frappe.query_builder.functions import Max, Min, Sum

from retail_management import catalog, finance, inventory_views, returns_views, staff
from retail_management.cashier import _endpoint, _fail, _fields
from retail_management.catalog_schema import ALIASES
from retail_management.store_model import STORE

FILTERS = ("company", "from_date", "to_date", "store")
PRODUCT_FILTERS = ("category", "model", "sku", "size", "color", "query")
PAGE = 40

def _filters(fields):
	return (*FILTERS, *(("origin",) if "origin" in fields else ()))

METRICS = {
	"sales": "Продажи после скидок", "returns": "Возвраты покупателей", "net_revenue": "Чистая выручка",
	"net_cost": "Чистая себестоимость", "margin": "Валовая прибыль", "expenses": "Операционные расходы",
	"stock_losses": "Складские потери", "management_profit": "Управленческая прибыль",
	"after_tax": "Прибыль после внесённых налогов", "sales_count": "Продажи, документов",
	"average_check": "Средний чек", "margin_percent": "Валовая маржинальность, %", "sold_qty": "Продано",
	"returned_qty": "Возвращено", "net_qty": "Чистое количество", "share": "Доля выручки, %",
	"qty": "Текущий остаток", "cost_value": "Складская стоимость", "retail_value": "Розничная оценка",
	"label": "Наименование", "name": "Идентификатор", "size": "Размер", "color": "Цвет",
	"item_group": "Категория", "variant_of": "Модель", "price": "Розничная цена",
	"shift_count": "Завершённые смены", "discounts": "Скидки", "date": "Дата", "store": "Точка",
	"doctype": "Вид документа", "author": "Автор", "amount": "Сумма",
}


def stamp():
	return datetime.now(ZoneInfo("Europe/Moscow")).isoformat(timespec="seconds")


def scope(fields):
	company = finance.company(fields["company"])
	start, end = returns_views._period(fields["from_date"], fields["to_date"])
	store = fields["store"] or None
	points = inventory_views._stores(company, store)
	return company, start, end, store, points


@_endpoint("GET", sensitive=True)
def options(**fields):
	_fields(fields, ("company",))
	companies = finance.companies()
	company = finance.company(fields["company"]) if fields["company"] else companies[0]
	return {"companies": companies, "company": company, "today": finance.today(),
		"stores": frappe.get_all(STORE, filters={"company": company},
			fields=["name", "store_name", "active"], order_by="store_name"),
		"employee_report": company in _owner_companies()}


def _owner_companies():
	from retail_management.cashier import CashierError

	try:
		return staff._companies()
	except CashierError:
		return []


def interval(day, grain):
	if grain == "month":
		return day.replace(day=1)
	if grain == "week":
		return day - timedelta(days=day.weekday())
	return day


def trend(details, start, end, grain):
	groups = defaultdict(lambda: defaultdict(Decimal))
	day = start
	while day <= end:
		groups[interval(day, grain)]
		day += timedelta(days=1)
	for row in details:
		finance._add(groups[interval(row["date"], grain)], {
			key: row[key] for key in finance.PROFIT_KEYS if key in row
		})
	return [{"date": key, **finance.totals(values)} for key, values in sorted(groups.items())]


def comparison(current, previous):
	return {key: {"previous": previous[key],
		"change": finance.money(current[key] - previous[key]) if current[key] is not None and previous[key] is not None else None,
		"percent": finance.ratio(100 * (current[key] - previous[key]), previous[key])
		if current[key] is not None and previous[key] is not None and previous[key] > 0 else None}
		for key in current if key in METRICS}


def _page(rows, number):
	start = (number - 1) * PAGE
	return {"rows": rows[start:start + PAGE], "next": len(rows) > start + PAGE, "count": len(rows)}


def _aged_warehouse(company, points):
	names = {point.warehouse for point in points}
	quarantine = frappe.get_all("Warehouse", filters={"company": company,
		"retail_quarantine_store": ["in", [point.name for point in points]]}, fields=["name", "retail_quarantine_store"])
	return names, {row.name: row.retail_quarantine_store for row in quarantine}


def turnover(company, start, end, warehouses, cost):
	if not warehouses or cost is None:
		return {"value": None, "opening": None, "closing": None}
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = frappe.qb.from_(sle).where((sle.company == company) & (sle.is_cancelled == 0)
		& sle.warehouse.isin(list(warehouses)))
	before, opening = query.select(Sum(sle.actual_qty), Sum(sle.stock_value_difference)).where(
		sle.posting_date < start).run()[0]
	closing = query.select(Sum(sle.stock_value_difference)).where(sle.posting_date <= end).run()[0][0]
	average = (finance.number(opening) + finance.number(closing)) / 2
	return {"opening": opening, "closing": closing,
		"value": finance.ratio(cost, average) if before is not None and average > 0 and cost >= 0 else None}


def _debts(company, store):
	centers = _center_map(company)
	rows = finance.debt(company, store, lambda center: centers.get(center, finance.UNASSIGNED), finance.today())
	invoices = finance._docs("Purchase Invoice", {
		row.name for row in rows if row.doctype == "Purchase Invoice"
	}, ["retail_expense_kind"], company)
	for row in rows:
		if row.doctype == "Sales Invoice":
			row.kind = "К выплате покупателю" if row.amount < 0 else "Долг покупателя"
		elif row.amount < 0:
			row.kind = "К получению от поставщика"
		elif invoices.get(row.name) and invoices[row.name].retail_expense_kind in ("Operating", "Tax"):
			row.kind = "Неоплаченный расход"
		else:
			row.kind = "Долг поставщику"
	return rows


def _historical_debt_links():
	links = []
	for report, label in (("Accounts Payable", "История задолженности поставщикам"),
		("Accounts Receivable", "История задолженности покупателей")):
		if not frappe.db.exists("Report", report):
			continue
		doc = frappe.get_cached_doc("Report", report)
		if not doc.disabled and frappe.has_permission(doc.ref_doctype, "report") and doc.is_permitted():
			links.append({"report": report, "label": label})
	return links

def _period_data(company, start, end, store, origin="all"):
	result = finance.calculate(company, start, end, store, origin=origin)
	result["details"].sort(key=lambda row: (row["date"], row["name"]), reverse=True)
	return result


def _alert(label, count, route):
	return {"label": label, "count": count, "route": route}


def _alerts(company, points, financial, debts, quarantine):
	profiles = [row.name for row in frappe.get_all("POS Profile", filters={
		"company": company, "warehouse": ["in", [point.warehouse for point in points]]}, fields=["name"])]
	from retail_management.discounts import REQUEST

	pending = frappe.db.count(REQUEST, {"company": company, "warehouse": ["in", [p.warehouse for p in points]],
		"state": "Pending", "expires_at": [">=", frappe.utils.now_datetime()]})
	closing = frappe.qb.DocType("POS Closing Entry")
	payment = frappe.qb.DocType("POS Closing Entry Detail")
	differences = (frappe.qb.from_(closing).join(payment).on(payment.parent == closing.name)
		.select(closing.name).distinct().where((closing.company == company) & (closing.docstatus == 1)
			& closing.posting_date[financial["from_date"]:financial["to_date"]]
			& closing.pos_profile.isin(profiles) & (payment.difference != 0)).run()) if profiles else []
	opened = frappe.db.count("POS Opening Entry", {"company": company, "status": "Open",
		"docstatus": 1, "pos_profile": ["in", profiles]}) if profiles else 0
	return [item for item in (
		_alert("Ожидают согласования скидки", pending, "/retail-returns#return-discounts"),
		_alert("Открытые кассовые смены", opened, "/retail-staff"),
		_alert("Расхождения при закрытии смен", len(differences), "/retail-staff"),
		_alert("Просроченные обязательства поставщикам",
			sum(x.overdue and x.doctype == "Purchase Invoice" for x in debts), "#debts"),
		_alert("Неоплаченные счета поставщиков",
			sum(x.amount > 0 and x.doctype == "Purchase Invoice" for x in debts), "#debts"),
		_alert("Невыплаченные возвраты", sum(x.is_return and x.doctype == "Sales Invoice" for x in debts), "#debts"),
		_alert("Товары в карантине", quarantine["qty"], "#inventory"),
		_alert("Себестоимость пересчитывается", int(financial["repost_pending"]), "/retail-finance"),
		_alert("Расхождения складского и бухгалтерского регистров", len(financial["cogs_differences"]), "/retail-finance"),
	) if item["count"]]


def _quarantine(company, points):
	warehouses, quarantine = _aged_warehouse(company, points)
	bin_doc = frappe.qb.DocType("Bin")
	qty, value = ((frappe.qb.from_(bin_doc).select(Sum(bin_doc.actual_qty), Sum(bin_doc.stock_value))
		.where(bin_doc.warehouse.isin(list(quarantine)))).run()[0]) if quarantine else (0, 0)
	return {"qty": finance.number(qty), "cost": finance.money(value)}, warehouses | set(quarantine)


def _tender(details):
	sales = [row for row in details if "sales" in row and row["doctype"] in ("Sales Invoice", "Retail Historical Sale")]
	modes = defaultdict(Decimal)
	for row in sales:
		if row["origin"] == "historical" and row.get("payment"):
			modes[row["payment"]] += row["sales"]
	names = [row["name"] for row in sales if row["origin"] != "historical" or not row.get("payment")]
	if names:
		payment = frappe.qb.DocType("Sales Invoice Payment")
		for mode, amount in (frappe.qb.from_(payment).select(payment.mode_of_payment, Sum(payment.base_amount))
			.where((payment.parenttype == "Sales Invoice") & payment.parent.isin(names))
			.groupby(payment.mode_of_payment).run()):
			if mode:
				modes[mode] += finance.number(amount)
	return [{"mode_of_payment": mode, "amount": amount} for mode, amount in sorted(modes.items())]

def _purchase(company, start, end, points):
	if not points:
		return {"receipts": 0, "qty": 0, "returns": 0, "suppliers": [], "documents": []}
	pr = frappe.qb.DocType("Purchase Receipt")
	item = frappe.qb.DocType("Purchase Receipt Item")
	rows = (frappe.qb.from_(item).join(pr).on(pr.name == item.parent)
		.select(pr.name, pr.supplier, pr.is_return, pr.owner, pr.posting_date,
			Sum(item.qty).as_("qty"), Sum(item.base_net_amount).as_("amount"),
			Min(item.warehouse).as_("first_warehouse"), Max(item.warehouse).as_("last_warehouse"))
		.where((pr.company == company) & (pr.docstatus == 1) & pr.posting_date[start:end]
			& item.warehouse.isin([p.warehouse for p in points]))
		.groupby(pr.name, pr.supplier, pr.is_return, pr.owner, pr.posting_date).run(as_dict=True))
	suppliers = defaultdict(Decimal)
	stores = {row.warehouse: row.name for row in points}
	for row in rows:
		suppliers[row.supplier] += finance.number(row.amount)
		row.store = stores.get(row.first_warehouse) if row.first_warehouse == row.last_warehouse else finance.UNASSIGNED
	return {"receipts": sum(not x.is_return for x in rows), "qty": sum(x.qty for x in rows if not x.is_return),
		"returns": sum(-finance.number(x.amount) for x in rows if x.is_return),
		"suppliers": [{"name": name, "amount": finance.money(value)} for name, value in
			sorted(suppliers.items(), key=lambda p: (-p[1], p[0]))[:10]], "documents": rows}


def _activities(company, start, end, points, data, purchases):
	latest = []
	financial = defaultdict(Decimal)
	operations = {}
	for row in data["details"]:
		if row["doctype"] == "Retail Historical Sale":
			latest.append({"doctype": row["doctype"], "name": row["name"], "date": row["date"],
				"store": row["store"], "author": row["author"], "amount": row["sales"], "operation": row["operation"]})
			continue
		if row.get("operation"):
			operations[row["name"]] = row["operation"]
		financial[row["doctype"], row["name"], row["date"], row["store"]] += finance.number(
			row.get("sales") or row.get("expenses") or row.get("taxes") or -row.get("returns", 0))
	by_kind = defaultdict(list)
	for doctype, name, date, store in financial:
		by_kind[doctype].append((name, date, store))
	for doctype, values in by_kind.items():
		names = {name for name, _, _ in values[:12]}
		meta = finance._docs(doctype, names, ["owner", "is_return"] if doctype == "Sales Invoice" else ["owner"], company)
		for name, date, point in values[:12]:
			if name in meta:
				latest.append({"doctype": doctype, "name": name, "date": date, "store": point,
					"author": meta[name].owner, "amount": finance.money(financial[doctype, name, date, point]),
					"is_return": meta[name].get("is_return"), "operation": operations.get(name)})
	for receipt in sorted(purchases["documents"], key=lambda r: (r.posting_date, r.name), reverse=True)[:12]:
		latest.append({"doctype": "Purchase Receipt", "name": receipt.name, "date": receipt.posting_date,
			"amount": receipt.amount, "author": receipt.owner, "is_return": receipt.is_return, "store": receipt.store})
	sle = frappe.qb.DocType("Stock Ledger Entry")
	entry = frappe.qb.DocType("Stock Entry")
	warehouse_points = {p.warehouse: p.name for p in points}
	moves = (frappe.qb.from_(sle).join(entry).on(entry.name == sle.voucher_no)
		.select(entry.name, entry.owner, entry.posting_date, sle.warehouse, entry.purpose).distinct()
		.where((sle.company == company) & (sle.is_cancelled == 0) & sle.posting_date[start:end]
			& sle.warehouse.isin(list(warehouse_points)) & (sle.voucher_type == "Stock Entry")
			& entry.purpose.isin(["Material Transfer", "Material Issue"]))
		.orderby(entry.posting_date, entry.name, order=Order.desc).limit(20).run(as_dict=True)) if warehouse_points else []
	for move in moves:
		latest.append({"doctype": "Stock Entry", "name": move.name, "date": move.posting_date,
			"store": warehouse_points[move.warehouse], "author": move.owner, "purpose": move.purpose})
	unique = {(row["doctype"], row["name"]): row for row in latest }
	return sorted(unique.values(), key=lambda row: (row["date"], row["name"]), reverse=True)[:20]


@_endpoint("GET", sensitive=True)
def overview(**fields):
	_fields(fields, (*_filters(fields), "grain"))
	company, start, end, store, points = scope(fields)
	grain = fields["grain"]
	if grain not in ("day", "week", "month"):
		_fail("invalid_interval", "Выберите дни, недели или месяцы.")
	origin = fields.get("origin", "all")
	data = _period_data(company, start, end, store, origin)
	days = (end - start).days + 1
	previous_start, previous_end = start - timedelta(days=days), start - timedelta(days=1)
	prev = finance.calculate(company, previous_start, previous_end, store, totals_only=True, origin=origin)
	debts = _debts(company, store)
	obligations = defaultdict(Decimal)
	for debt in debts:
		obligations[debt.kind, debt.currency, debt.overdue] += abs(debt.amount)
	purchases = _purchase(company, start, end, points)
	quarantine, warehouses = _quarantine(company, points)
	cash_kinds = defaultdict(Decimal)
	expenses = defaultdict(Decimal)
	for row in data["cash"]["rows"]:
		cash_kinds[row["mode"] or row["kind"], "in" if row["amount"] > 0 else "out"] += abs(row["amount"])
	for row in data["details"]:
		if "expenses" in row or "taxes" in row:
			expenses[row.get("category") or row.get("account") or "Прочее"] += row.get("expenses", row.get("taxes", 0))
	categories = {
		r.name: r.title for r in frappe.get_all(finance.CATEGORY,
			filters={"company": company, "name": ["in", list(expenses)]}, fields=["name", "title"])
	}
	return {"company": company, "currency": data["currency"], "from_date": start, "to_date": end,
		"as_of": stamp(), "totals": data["totals"], "stores": data["stores"], "common": data["common"],
		"unassigned": data["unassigned"], "trend": trend(data["details"], start, end, grain),
		"previous": {"from_date": previous_start, "to_date": previous_end,
			"comparison": comparison(data["totals"], prev["totals"])},
		"repost_pending": data["repost_pending"], "turnover": turnover(company, start, end, warehouses, data["totals"]["net_cost"]),
		"cash": {"totals": data["cash"]["totals"], "accounts": data["cash"]["accounts"],
			"tenders": _tender(data["details"]),
			"modes": [{"label": label, "direction": direction, "amount": finance.money(value)}
				for (label, direction), value in sorted(cash_kinds.items())]},
		"debts": _page(debts, 1), "debt_totals": [
			{"label": label, "currency": currency, "overdue": overdue, "amount": money}
			for (label, currency, overdue), money in sorted(obligations.items())],
		"historical_debts": _historical_debt_links(), "expenses": sorted(
			[{"label": categories.get(label, label), "amount": finance.money(value)} for label, value in expenses.items()],
			key=lambda row: (-row["amount"], row["label"])),
		"purchases": {**purchases, "documents": purchases["documents"][:PAGE],
			"payments": sum(abs(row["amount"]) for row in data["cash"]["rows"]
				if row["kind"] == "supplier" and row["amount"] < 0)},
		"alerts": _alerts(company, points, data, debts, quarantine), "quarantine": quarantine,
		"activity": _activities(company, start, end, points, data, purchases)}


def _details(company, start, end, store, report, origin="all"):
	data = _period_data(company, start, end, store, origin)
	if report == "debts":
		return _debts(company, store)
	if report == "cash":
		return data["cash"]["rows"]
	if report == "all":
		return data["details"]
	if report == "sales":
		return [row for row in data["details"] if row["doctype"] in ("Sales Invoice", "Retail Historical Sale")]
	if report in ("expenses", "stock_losses", "taxes"):
		return [row for row in data["details"] if report in row]
	_fail("invalid_report", "Выберите доступный отчёт.")


def _center_map(company):
	return {row.cost_center: row.name for row in frappe.get_all(STORE, filters={"company": company},
		fields=["cost_center", "name"])}


@_endpoint("GET", sensitive=True)
def details(**fields):
	_fields(fields, (*_filters(fields), "report", "page"))
	company, start, end, store, _ = scope(fields)
	return _page(_details(company, start, end, store, fields["report"], fields.get("origin", "all")), inventory_views._page(fields["page"]))


def _sales(company, start, end, store, origin="all"):
	centers = _center_map(company)
	return [row for row in finance.sale_rows([company], start, end, origin)
		if not store or (row.store or centers.get(row.cost_center)) == store]


def allocate(amount, weights):
	base = sum(weights)
	if not base:
		return [Decimal(0)] * len(weights)
	result = []
	reached = previous = Decimal(0)
	for weight in weights:
		reached += weight
		rounded = finance.money(amount * reached / base)
		result.append(rounded - previous)
		previous = rounded
	return result


def _product_facts(sales):
	item = frappe.qb.DocType("Sales Invoice Item")
	sle = frappe.qb.DocType("Stock Ledger Entry")
	groups = defaultdict(lambda: defaultdict(Decimal))
	names = [row.name for row in sales if not row.archive_lines]
	for sale in sales:
		for line in sale.archive_lines or ():
			entry = groups[line["sku"]]
			entry["sales"] += finance.number(line["amount"])
			entry["sold_qty"] += line["qty"]
			entry["net_cost"] += finance.number(line["cost_total"])
			entry["unknown_cost"] += int(line["cost_total"] is None)
	if not names:
		return groups
	lines = defaultdict(list)
	for row in (frappe.qb.from_(item).select(item.parent, item.name, item.item_code, item.qty, item.base_net_amount)
		.where(item.parent.isin(names)).orderby(item.parent, item.idx, item.name).run(as_dict=True)):
		lines[row.parent].append(row)
	costs = dict((frappe.qb.from_(sle).select(sle.voucher_detail_no, Sum(-sle.stock_value_difference))
		.where((sle.voucher_type == "Sales Invoice") & (sle.is_cancelled == 0) & sle.voucher_no.isin(names))
		.groupby(sle.voucher_detail_no)).run())
	for sale in sales:
		if sale.archive_lines:
			continue
		values = sale["values"]
		rows = lines[sale.name]
		metric = "returns" if sale.is_return else "sales"
		split = allocate(finance.number(values.get(metric)), [abs(finance.number(row.base_net_amount)) for row in rows])
		for row, amount in zip(rows, split, strict=True):
			entry = groups[row.item_code]
			entry[metric] += amount
			entry["returned_qty" if sale.is_return else "sold_qty"] += abs(finance.number(row.qty))
			entry["net_cost"] += finance.number(costs.get(row.name))
	return groups


def _product_report(company, start, end, store, points, fields):
	sales = _sales(company, start, end, store, fields.get("origin", "all"))
	facts = _product_facts(sales)
	stock = inventory_views._stock({**fields, "availability": ""}, points).run(as_dict=True) if points else []
	currency = frappe.get_cached_value("Company", company, "default_currency")
	by_item = defaultdict(list)
	for i in range(0, len(stock), 500):
		inventory_views._prices(stock[i:i + 500], points, currency)
	for row in stock:
		by_item[row.name].append(row)
	keys = set(facts) | set(by_item)
	query, item = inventory_views._products(fields)
	items = query.select(*(item[key] for key in catalog.ITEM_FIELDS)).where(item.name.isin(list(keys))).run(as_dict=True) if keys else []
	attributes = defaultdict(dict)
	for row in frappe.get_all("Item Variant Attribute", filters={"parenttype": "Item",
		"parent": ["in", [r.name for r in items]]}, fields=["parent", "attribute", "attribute_value"]):
		attributes[row.parent][row.attribute] = row.attribute_value
	totals = defaultdict(Decimal)
	for invoice in sales:
		finance._add(totals, invoice["values"])
	period_total = finance.totals(totals)
	rows = []
	no_price = not_sold = 0
	for row in items:
		cells = by_item[row.name]
		values = facts.get(row.name, {})
		(size_scheme, size), (_, color) = (
			next(((key, attributes[row.name][key]) for key in aliases if key in attributes[row.name]), (None, None))
			for aliases in ALIASES
		)
		rates = {cell.selling_rate for cell in cells if cell.selling_rate is not None}
		qty = sum(cell.actual_qty for cell in cells)
		no_price += bool(qty > 0 and any(cell.actual_qty > 0 and cell.selling_rate is None for cell in cells))
		not_sold += bool(qty > 0 and not values.get("sold_qty"))
		rows.append({"name": row.name, "label": row.item_name, "item_group": row.item_group,
			"variant_of": row.variant_of or row.name, "size": size, "size_scheme": size_scheme,
			"color": color, "image": row.get("image"),
			"qty": qty, "available": sum(max(0, cell.actual_qty - cell.reserved_stock) for cell in cells),
			"price": next(iter(rates)) if len(rates) == 1 else None,
			"cost_value": sum(finance.number(cell.stock_value) for cell in cells),
			"retail_value": sum(finance.number(cell.selling_value) for cell in cells), **values})
	reconciliation = None
	if not any(fields.get(key) for key in PRODUCT_FILTERS):
		reconciliation = {metric: None if period_total[metric] is None else finance.money(period_total[metric] -
			sum(row.get("sales", 0) - row.get("returns", 0) if metric == "net_revenue" else row.get(metric, 0)
				for row in rows)) for metric in ("net_revenue", "net_cost")}
	return rows, period_total, reconciliation, _stock_summary(stock, rows, no_price, not_sold)


def _stock_summary(stock, rows, no_price, not_sold):
	by_store = defaultdict(lambda: defaultdict(Decimal))
	for cell in stock:
		totals = by_store[cell.store]
		totals["qty"] += finance.number(cell.actual_qty)
		totals["cost_value"] += finance.number(cell.stock_value)
		totals["retail_value"] += finance.number(cell.selling_value)
		totals["low"] += cell.minimum is not None and cell.actual_qty < cell.minimum
		totals["zero"] += cell.actual_qty == 0
	barcodes = frappe.get_all("Item Barcode", filters={"parenttype": "Item",
		"parent": ["in", [row["name"] for row in rows]]}, distinct=True, pluck="parent")
	return {"stores": by_store, "qty": sum(r["qty"] for r in rows), "sku": sum(r["qty"] > 0 for r in rows),
		"unpriced": no_price, "not_sold": not_sold, "cost_value": sum(r["cost_value"] for r in rows),
		"retail_value": sum(r["retail_value"] for r in rows),
		"low": sum(x["low"] for x in by_store.values()), "zero": sum(x["zero"] for x in by_store.values()),
		"no_barcode": len(rows) - len(set(barcodes))}


def _group_products(rows, group, revenue):
	keys = ("sold_qty", "returned_qty", "sales", "returns", "net_cost", "unknown_cost", "qty", "available", "cost_value", "retail_value")
	groups = {}
	for row in rows:
		key = row.get(group) if group != "name" else row["name"]
		label = key or "Без значения"
		if group == "size" and row.get("size_scheme"):
			label = f"{label} · {row['size_scheme']}"
		if label not in groups:
			groups[label] = ({**row} if group == "name" else {"name": label, "label": label, "filter_value": key or ""})
			groups[label].update(dict.fromkeys(keys, Decimal(0)))
		for field in keys:
			groups[label][field] += finance.number(row.get(field))
	for row in groups.values():
		row["net_qty"] = row["sold_qty"] - row["returned_qty"]
		row["net_revenue"] = finance.money(row["sales"] - row["returns"])
		row["net_cost"] = finance.money(row["net_cost"])
		row["margin"] = row["net_revenue"] - row["net_cost"]
		row["margin_percent"] = finance.ratio(100 * row["margin"], row["net_revenue"])
		if row["unknown_cost"]:
			row["net_cost"] = row["margin"] = row["margin_percent"] = None
		row["share"] = finance.ratio(100 * row["net_revenue"], revenue)
	return list(groups.values())


def _product_payload(company, start, end, store, points, fields):
	group, sort = fields["group"], fields["sort"]
	if group not in ("name", "item_group", "variant_of", "size", "color") or sort not in METRICS:
		_fail("invalid_report", "Выберите группировку или показатель сортировки.")
	if fields["direction"] not in ("asc", "desc"):
		_fail("invalid_report", "Выберите порядок сортировки.")
	rows, total, reconciliation, stock = _product_report(company, start, end, store, points, fields)
	def sort_key(row):
		value = row.get(sort)
		if value is not None:
			return value
		return "" if sort in ("label", "name", "size", "color", "item_group", "variant_of", "store", "date",
			"doctype", "author") else 0
	groups = sorted(_group_products(rows, group, total["net_revenue"]), key=lambda row: row["name"])
	groups.sort(key=sort_key, reverse=fields["direction"] == "desc")
	return groups, reconciliation, stock


@_endpoint("GET", sensitive=True)
def products(**fields):
	_fields(fields, (*_filters(fields), *PRODUCT_FILTERS, "group", "sort", "direction", "page"))
	rows, reconciliation, stock = _product_payload(*scope(fields), fields)
	return {**_page(rows, inventory_views._page(fields["page"])), "reconciliation": reconciliation,
		"stock": stock, "as_of": stamp()}


@_endpoint("GET", sensitive=True)
def ageing(**fields):
	_fields(fields, (*_filters(fields), *PRODUCT_FILTERS, "page"))
	company, _, _, _, points = scope(fields)
	page = inventory_views._page(fields["page"])
	if not points:
		return {"rows": [], "next": False}
	rows, summary = age_rows(company, points, fields)
	return {**_page(rows, page), "summary": summary, "as_of": stamp()}


def age_rows(company, points, fields):
	item = frappe.qb.DocType("Item")
	query = inventory_views._stock({**fields, "availability": "in"}, points).select(item.has_batch_no)
	rows = query.run(as_dict=True)
	by_code = defaultdict(list)
	labels = {point.name: point.store_name for point in points}
	for row in rows:
		row.store_name = labels[row.store]
		by_code[row.name].append(row)
	codes = list(by_code)
	for offset in range(0, len(codes), 250):
		batch = codes[offset:offset + 250]
		inventory_views._bands([row for code in batch for row in by_code[code]],
			inventory_views._age_slots(company, batch))
	summary = {band: {"qty": sum(row.bands[band]["qty"] for row in rows),
		"value": finance.money(sum(finance.number(row.bands[band]["value"]) for row in rows))}
		for band in inventory_views.BANDS}
	rows.sort(key=lambda row: (-(row.oldest_days if row.oldest_days is not None else -1), row.name, row.store))
	return rows, summary



def _employee_rows(company, start, end, store, points, origin="all"):
	if company not in _owner_companies():
		_fail("forbidden", "Отчёт по сотрудникам доступен владельцу.", 403)
	sales = _sales(company, start, end, store, origin)
	ids = {r.name for r in sales} | {r.return_against for r in sales if r.return_against}
	documents = finance._docs("Sales Invoice", ids, ["owner"], company)
	summary = defaultdict(lambda: defaultdict(Decimal))
	refunds = []
	for sale in sales:
		actor = sale.owner
		seller = documents[sale.return_against].owner if sale.return_against in documents else actor
		finance._add(summary[seller], sale["values"])
		if sale.is_return:
			refunds.append({"name": sale.name, "seller": seller, "actor": actor, "amount": sale["values"]["returns"]})
	profiles = frappe.get_all("POS Profile", filters={"company": company,
		"warehouse": ["in", [p.warehouse for p in points]]}, pluck="name")
	for row in frappe.get_all("POS Closing Entry", filters={"company": company, "docstatus": 1,
		"posting_date": ["between", [start, end]], "pos_profile": ["in", profiles]}, fields=["user"]):
		summary[row.user]["shift_count"] += 1
	names = {x.name: x.full_name for x in frappe.get_all("User", filters={"name": ["in", list(summary)]},
		fields=["name", "full_name"])}
	return [{"name": name, "label": names.get(name, name), "shift_count": int(values["shift_count"]),
		**finance.totals(values)} for name, values in sorted(summary.items())], refunds


@_endpoint("GET", sensitive=True)
def employees(**fields):
	_fields(fields, (*_filters(fields), "page"))
	rows, refunds = _employee_rows(*scope(fields), fields.get("origin", "all"))
	page = inventory_views._page(fields["page"])
	return {**_page(rows, page), "refunds": _page(refunds, page)}


def safe_text(value):
	if isinstance(value, str) and (value.lstrip().startswith(("=", "+", "-", "@")) or
		value.startswith(("\t", "\r", "\n")) or (value.startswith("0") and value.isdigit())):
		return "'" + value
	return value


@_endpoint("GET", sensitive=True)
def export(**fields):
	_fields(fields, (*_filters(fields), *PRODUCT_FILTERS, "report", "group", "sort", "direction"))
	rows, keys = export_rows(*scope(fields), fields)
	output = io.StringIO()
	writer = csv.writer(output, delimiter=";")
	writer.writerow([METRICS.get(key, {"cost": "Себестоимость", "restored": "Восстановлено"}.get(key, key)) for key in keys])
	writer.writerows([safe_text(row.get(key)) for key in keys] for row in rows)
	frappe.local.response.update(type="download", filename=f"{fields['report']}.csv", filecontent="\ufeff" + output.getvalue())


def export_rows(company, start, end, store, points, fields):
	report = fields["report"]
	if report in ("products", "inventory"):
		rows, _, _ = _product_payload(company, start, end, store, points, fields)
		keys = ["name", "label", "item_group", "variant_of", "size", "color", "qty", "cost_value", "retail_value", "price"]
		if report == "products":
			keys += ["sold_qty", "returned_qty", "net_revenue", "net_cost", "margin", "margin_percent"]
	elif report == "employees":
		rows, _ = _employee_rows(company, start, end, store, points, fields.get("origin", "all"))
		keys = ["label", "sales_count", "sold_qty", "sales", "average_check", "discounts", "returns", "shift_count"]
	elif report == "sales":
		rows = _details(company, start, end, store, report, fields.get("origin", "all"))
		keys = ["date", "store", "name", "sales", "returns", "cost", "restored"]
	elif report in ("finance", "stores"):
		data = _period_data(company, start, end, store, fields.get("origin", "all"))
		rows = data["stores"] if report == "stores" else [{"label": "Итого", **data["totals"]}]
		if report == "stores" and not store:
			rows += [{"label": "Общие расходы", **data["common"]}, {"label": "Без распределения", **data["unassigned"]}]
		keys = ["label", "sales", "returns", "net_revenue", "net_cost", "margin", "expenses",
			"stock_losses", "management_profit", "after_tax", "sales_count", "average_check", "margin_percent"]
	else:
		_fail("invalid_report", "Этот отчёт нельзя выгрузить.")
	return rows, keys



@_endpoint("GET", sensitive=True)
def stock_alerts(**fields):
	_fields(fields, _filters(fields))
	company, start, end, store, points = scope(fields)
	_, _, _, stock = _product_report(company, start, end, store, points, {})
	return {"stores": stock["stores"], "as_of": stamp(), "rows": [
		{"label": label, "count": stock[key]} for key, label in (
			("zero", "Нулевой остаток"), ("low", "Запас ниже минимума"), ("unpriced", "Запасы без цены"),
			("no_barcode", "Артикулы без штрихкода"), ("not_sold", "Запасы без продаж за период"),
		) if stock[key]]}
