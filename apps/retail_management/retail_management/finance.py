"""Read-only financial projections of submitted ERPNext documents and ledgers."""

import csv
import io
import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import frappe
from frappe.query_builder.functions import Sum
from frappe.utils import getdate

from retail_management import purchase_access, returns_views
from retail_management.cashier import _endpoint, _fail, _fields
from retail_management.purchases import _store
from retail_management.store_model import STORE

ROLE = "Retail Finance Manager"
CATEGORY = "Retail Expense Category"
COMMON = "__common__"
UNASSIGNED = "__unassigned__"
CENT = Decimal("0.01")

SALES_KEYS = ("gross", "discounts", "sales", "returns", "cost", "restored", "sales_count",
	"sold_qty", "returned_qty", "unknown_cost")
PROFIT_KEYS = (*SALES_KEYS, "expenses", "stock_losses", "taxes", "other_income", "purchases")


def number(value):
	return Decimal(str(value or 0))


def money(value):
	return number(value).quantize(CENT)


def today():
	return datetime.now(ZoneInfo("Europe/Moscow")).date()


def companies():
	return purchase_access.companies(role=ROLE, denied="Финансы доступны владельцу и финансовому сотруднику.")


def company(value):
	return purchase_access.company(value, role=ROLE, denied="Финансы доступны владельцу и финансовому сотруднику.")


def sale_rows(company_names, start, end, origin="all"):
	from retail_management import history_archive

	origin = sales_origin(origin)
	history = {}
	if company_names:
		history = {row.invoice: row for row in frappe.get_all(history_archive.DOCTYPE,
			filters={"company": ["in", company_names], "mode": "ledger", "invoice": ["is", "set"]},
			fields=["invoice", "name", "payload"])}
	if not company_names:
		return []

	doc = frappe.qb.DocType("Sales Invoice")
	query = frappe.qb.from_(doc).where((doc.docstatus == 1) & doc.company.isin(company_names)
		& doc.posting_date[start:end])
	source = frappe.qb.DocType("Sales Invoice").as_("retail_source")
	def predicate(table):
		ordinary = returns_views._sale_predicate(table)
		if not history:
			return table.name == "" if origin == "historical" else ordinary
		historical = table.name.isin(list(history))
		if origin == "ordinary":
			return ordinary & table.name.notin(list(history))
		return historical if origin == "historical" else ordinary | historical

	sources = frappe.qb.from_(source).select(source.name).where(predicate(source) & source.company.isin(company_names))
	rows = (query.where(predicate(doc) | ((doc.is_return == 1) & doc.return_against.isin(sources)))
		.select(doc.name, doc.company, doc.currency, doc.is_return, doc.rounded_total, doc.grand_total,
			doc.base_grand_total, doc.base_rounded_total, doc.disable_rounded_total, doc.total_qty,
			doc.retail_manual_prices, doc.retail_discount_request, doc.posting_date, doc.return_against, doc.owner).run(as_dict=True))
	# Use the posted line dimensions. POS profiles and stores can change after posting.
	items = frappe.qb.DocType("Sales Invoice Item")
	names = [row.name for row in rows]
	centers = defaultdict(set)
	expense_accounts = defaultdict(set)
	if names:
		for parent, center, account in (frappe.qb.from_(items).select(items.parent, items.cost_center, items.expense_account)
			.where(items.parent.isin(names)).distinct().run()):
			centers[parent].add(center)
			if account:
				expense_accounts[parent].add(account)
	sle = frappe.qb.DocType("Stock Ledger Entry")
	costs = dict((frappe.qb.from_(sle).select(sle.voucher_no, Sum(sle.stock_value_difference))
		.where((sle.is_cancelled == 0) & (sle.voucher_type == "Sales Invoice") & sle.voucher_no.isin(names))
		.groupby(sle.voucher_no)).run()) if names else {}
	approvals = returns_views._discount_rows({row.retail_discount_request for row in rows if row.retail_discount_request})
	for row in rows:
		row.cost_center = next(iter(centers[row.name])) if len(centers[row.name]) == 1 else None
		row.expense_accounts = expense_accounts[row.name]
		amount = number(row.base_grand_total if row.disable_rounded_total else
			(row.base_rounded_total or row.base_grand_total))
		cost = number(costs.get(row.name))
		link = history.get(row.return_against or row.name)
		row.origin = "historical" if link else "ordinary"
		row.operation = link.name if link else None
		payload = json.loads(link.payload) if link else {}
		row.payment = payload.get("payment") if not row.is_return else None
		row.store = payload.get("store")
		if row.is_return:
			row.values = {"returns": -amount, "restored": cost, "returned_qty": -number(row.total_qty)}
		else:
			approval = approvals.get(row.retail_discount_request)
			original = number(json.loads(approval.snapshot)["total"]) if approval else amount + number(returns_views.manual_discount(row))
			if payload:
				original = sum(number(line["price"]) * line["qty"] for line in payload["items"])
			row.values = {"gross": original, "discounts": original - amount, "sales": amount,
				"cost": -cost, "sales_count": 1, "sold_qty": number(row.total_qty)}
	if origin != "ordinary":
		for name in company_names:
			for entry in history_archive.rows(name, start, end):
				lines = entry["items"]
				gross = sum(number(line["price"]) * line["qty"] for line in lines)
				sales = sum(number(line["amount"]) for line in lines)
				values = {"gross": gross, "discounts": gross - sales, "sales": sales, "sales_count": 1,
					"sold_qty": sum(line["qty"] for line in lines),
					"cost": sum(number(line["cost_total"]) for line in lines),
					"unknown_cost": int(any(line["cost_total"] is None for line in lines))}
				rows.append(frappe._dict(name=entry["name"], company=name, currency=entry["currency"],
					posting_date=getdate(entry["date"]), cost_center=entry["cost_center"], store=entry["store"],
					expense_accounts=set(), is_return=0, origin="historical", archive_lines=lines,
					operation=entry["name"], owner=entry["owner"], payment=entry["payment"], values=values))
	return rows


def sales_origin(value):
	if value not in ("all", "ordinary", "historical"):
		_fail("origin", "Выберите все, обычные или исторические продажи.")
	return value


def totals(values):
	result = {key: money(values.get(key)) for key in PROFIT_KEYS}
	result["sales_count"] = int(result["sales_count"])
	result["net_revenue"] = result["sales"] - result["returns"]
	result["net_cost"] = result["cost"] - result["restored"]
	result["margin"] = result["net_revenue"] - result["net_cost"]
	result["management_profit"] = result["margin"] - result["expenses"] - result["stock_losses"]
	result["after_tax"] = result["management_profit"] - result["taxes"]
	result["margin_percent"] = ratio(100 * result["margin"], result["net_revenue"])
	result["average_check"] = ratio(result["sales"], result["sales_count"])
	if result["unknown_cost"]:
		for key in ("net_cost", "margin", "management_profit", "after_tax", "margin_percent"):
			result[key] = None
	return result


def ratio(numerator, denominator):
	return money(numerator / denominator) if denominator else None


def ledger(company_name, end, start=None):
	gl = frappe.qb.DocType("GL Entry")
	account = frappe.qb.DocType("Account")
	dimensions = ("voucher_type", "voucher_no", "posting_date", "account", "cost_center",
		"is_opening", "against", "party_type", "account_type", "root_type")
	query = (frappe.qb.from_(gl).join(account).on(account.name == gl.account)
		.select(*(gl[field] for field in dimensions[:-2]), account.account_type, account.root_type,
			(gl.debit - gl.credit).as_("amount"))
		.where((gl.company == company_name) & (gl.is_cancelled == 0) & (gl.posting_date <= end)))
	if start:
		query = query.where(gl.posting_date >= start)
	# A wide SQL GROUP BY on the voucher and against-account strings spills
	# to a temporary table on MariaDB. Group the same selected dimensions
	# in one linear pass without asking the database to sort these rows.
	groups = defaultdict(Decimal)
	for *key, amount in query.run():
		groups[tuple(key)] += number(amount)
	return [frappe._dict(zip(dimensions, key, strict=True), amount=amount) for key, amount in groups.items()]


def _docs(doctype, names, fields, company_name):
	if not names:
		return {}
	return {row.name: row for row in frappe.get_all(doctype, filters={"company": company_name,
		"docstatus": 1, "name": ["in", list(names)]}, fields=["name", *fields])}


def _add(values, delta):
	for key, amount in delta.items():
		values[key] += amount


def _cash_kind(row, payments, journals, expenses):
	if row.voucher_type == "Journal Entry" and row.voucher_no in journals:
		return journals[row.voucher_no].retail_finance_operation or "other"
	if row.voucher_type == "Sales Invoice":
		return "customer"
	if row.voucher_type == "Payment Entry":
		payment = payments.get(row.voucher_no)
		if payment and payment.payment_type == "Internal Transfer":
			return "transfer"
		if row.voucher_no in expenses:
			return "expense"
		return {"Supplier": "supplier", "Customer": "customer"}.get(row.party_type, "other")
	return "supplier" if row.voucher_type == "Purchase Invoice" else "other"


def debt(company_name, store, outlet, end):
	rows = []
	for doctype, party in (("Purchase Invoice", "supplier"), ("Sales Invoice", "customer")):
		filters = {"company": company_name, "docstatus": 1, "outstanding_amount": ["!=", 0],
			"posting_date": ["<=", end]}
		for row in frappe.get_all(doctype, filters=filters, fields=["name", party, "currency", "due_date",
			"posting_date", "outstanding_amount", "cost_center", "is_return"], order_by="due_date, name"):
			if store and outlet(row.cost_center) != store:
				continue
			row.update(doctype=doctype, party=row[party], amount=money(row.outstanding_amount),
				overdue=bool(row.due_date and row.due_date < today() and row.outstanding_amount > 0),
				store=outlet(row.cost_center))
			rows.append(row)
	return rows


def calculate(company_name, start, end, store=None, *, totals_only=False, origin="all"):
	"""Internal projection. Public callers authorize the company before entering here.

	Period comparisons can skip money balances and document projections while preserving
	the same profit calculation.
	"""
	stores = frappe.get_all(STORE, filters={"company": company_name},
		fields=["name", "store_name", "cost_center", "warehouse", "active"], order_by="store_name")
	if store:
		_store(company_name, store)
	by_center = {row.cost_center: row.name for row in stores if row.cost_center}
	company_doc = frappe.get_cached_doc("Company", company_name)

	def outlet(center):
		return by_center.get(center, UNASSIGNED)

	def selected(group):
		return not store or group == store

	sales = sale_rows([company_name], start, end, origin)
	groups = defaultdict(lambda: defaultdict(Decimal))
	details = []
	cogs = {}
	sale_accounts = {}
	for row in sales:
		group = row.store or outlet(row.cost_center)
		_add(groups[group], row["values"])
		if not row.archive_lines:
			cogs[row.name] = row["values"].get("cost", 0) - row["values"].get("restored", 0)
			sale_accounts[row.name] = row.expense_accounts
		if selected(group):
			details.append({"doctype": "Retail Historical Sale" if row.archive_lines else "Sales Invoice",
				"name": row.name, "date": row.posting_date, "store": group, "origin": row.origin,
				"payment": row.payment, "operation": row.operation, "author": row.owner, **row["values"]})

	entries = ledger(company_name, end, start if totals_only else None)
	vouchers = defaultdict(set)
	for row in entries:
		if start <= row.posting_date or row.account_type in ("Cash", "Bank"):
			vouchers[row.voucher_type].add(row.voucher_no)
	expenses = _docs("Purchase Invoice", vouchers["Purchase Invoice"],
		["retail_expense_kind", "retail_finance_common", "retail_expense_category", "return_against"], company_name)
	original_expenses = _docs("Purchase Invoice", {row.return_against for row in expenses.values() if row.return_against},
		["retail_expense_kind", "retail_finance_common", "retail_expense_category"], company_name)
	payments = _docs("Payment Entry", set() if totals_only else vouchers["Payment Entry"],
		["payment_type", "party_type", "mode_of_payment", "cost_center"], company_name)
	journals = _docs("Journal Entry", set() if totals_only else vouchers["Journal Entry"], ["retail_finance_operation"], company_name)
	receipts = frappe.qb.DocType("Purchase Receipt")
	receipt_item = frappe.qb.DocType("Purchase Receipt Item")
	receipt_rows = (frappe.qb.from_(receipt_item).join(receipts).on(receipt_item.parent == receipts.name)
		.select(receipt_item.cost_center, Sum(receipt_item.base_net_amount))
		.where((receipts.docstatus == 1) & (receipts.company == company_name) & receipts.posting_date[start:end])
		.groupby(receipt_item.cost_center)).run()
	sale_modes = {}
	if vouchers["Sales Invoice"] and not totals_only:
		for payment in frappe.get_all("Sales Invoice Payment",
			filters={"parent": ["in", list(vouchers["Sales Invoice"])], "parenttype": "Sales Invoice"},
			fields=["parent", "account", "mode_of_payment"]):
			key = payment.parent, payment.account
			if key in sale_modes:
				sale_modes[key] = None
			else:
				sale_modes[key] = payment.mode_of_payment

	cash_accounts = defaultdict(lambda: defaultdict(Decimal))
	cash_details = []
	payment_expenses = set()
	payment_sources = defaultdict(list)
	payment_groups = defaultdict(set)
	if payments:
		references = frappe.get_all("Payment Entry Reference",
			filters={"parent": ["in", list(payments)], "reference_doctype": "Purchase Invoice"},
			fields=["parent", "reference_name"])
		source_invoices = _docs("Purchase Invoice", {row.reference_name for row in references},
			["retail_expense_kind", "retail_finance_common", "cost_center"], company_name)
		for row in references:
			source = source_invoices.get(row.reference_name)
			if source:
				payment_sources[row.parent].append(source)
				if source.retail_expense_kind:
					payment_expenses.add(row.parent)
	# Party and cost center may only be stored on the counter-entry.
	cash_context = defaultdict(set)
	for row in entries:
		if row.cost_center:
			payment_groups[row.voucher_type, row.voucher_no].add(outlet(row.cost_center))
		if row.party_type:
			cash_context[row.voucher_type, row.voucher_no].add(row.party_type)

	gl_cogs = defaultdict(Decimal)
	for row in entries:
		key = row.voucher_type, row.voucher_no
		context = payment_groups[key]
		group = outlet(row.cost_center) if row.cost_center else next(iter(context)) if len(context) == 1 else UNASSIGNED
		value = number(row.amount)
		expense = expenses.get(row.voucher_no) if row.voucher_type == "Purchase Invoice" else None
		if expense and expense.return_against:
			expense = original_expenses.get(expense.return_against, expense)
		if expense and expense.retail_finance_common:
			group = COMMON
		if row.voucher_type == "Payment Entry" and payment_sources[row.voucher_no]:
			sources = payment_sources[row.voucher_no]
			source_groups = {COMMON if doc.retail_finance_common else outlet(doc.cost_center) for doc in sources}
			if len(source_groups) == 1 and all(doc.retail_expense_kind for doc in sources):
				group = next(iter(source_groups))
		if not totals_only and row.account_type in ("Cash", "Bank") and selected(group):
			category = "opening" if row.posting_date < start or row.is_opening == "Yes" else "inflow" if value >= 0 else "outflow"
			cash_accounts[row.account][category] += abs(value) if category == "outflow" else value
			if category != "opening" and value:
				if len(cash_context[key]) == 1 and not row.party_type:
					row.party_type = next(iter(cash_context[key]))
				cash_details.append({"doctype": row.voucher_type, "name": row.voucher_no, "date": row.posting_date,
					"account": row.account, "amount": money(value), "store": group,
					"mode": payments[row.voucher_no].mode_of_payment if row.voucher_no in payments else
						sale_modes.get((row.voucher_no, row.account)),
					"kind": _cash_kind(row, payments, journals, payment_expenses)})
		if row.posting_date < start or row.is_opening == "Yes":
			continue
		metric = None
		if row.voucher_type == "Sales Invoice" and row.voucher_no in cogs and (
			row.account in sale_accounts[row.voucher_no] or row.account_type == "Cost of Goods Sold"
		):
			gl_cogs[row.voucher_no] += value
		elif row.root_type == "Expense":
			if origin != "all" and row.voucher_type == "Sales Invoice" and row.voucher_no not in cogs:
				continue
			if row.voucher_type in ("Stock Entry", "Stock Reconciliation") and (
				row.account == company_doc.stock_adjustment_account or row.account_type == "Stock Adjustment"
			):
				metric = "stock_losses"
			elif row.account_type != "Cost of Goods Sold":
				metric = "taxes" if expense and expense.retail_expense_kind == "Tax" else "expenses"
		elif row.root_type == "Income" and row.voucher_type != "Sales Invoice":
			metric, value = "other_income", -value
		if metric:
			groups[group][metric] += value
			if selected(group):
				details.append({"doctype": row.voucher_type, "name": row.voucher_no, "date": row.posting_date,
					"store": group, "account": row.account, "category": expense.retail_expense_category if expense else None,
					metric: money(value)})
	for center, amount in receipt_rows:
		groups[outlet(center)]["purchases"] += number(amount)
	total = defaultdict(Decimal)
	for group, values in groups.items():
		if selected(group):
			_add(total, values)

	if totals_only:
		return {"totals": totals(total)}

	balances = []
	for account, values in sorted(cash_accounts.items()):
		net = values["inflow"] - values["outflow"]
		balances.append({"account": account, **{key: money(values[key]) for key in ("opening", "inflow", "outflow")},
			"change": money(net), "closing": money(values["opening"] + net)})
	cash_total = {key: sum((row[key] for row in balances), Decimal("0.00"))
		for key in ("opening", "inflow", "outflow", "change", "closing")}
	# Internal transfers have two cash legs. Keep them in account detail and exclude paired
	# same-scope legs from the consolidated inflow and outflow totals.
	transfers = defaultdict(lambda: [Decimal(0), Decimal(0)])
	for row in cash_details:
		if row["kind"] == "transfer":
			transfers[row["name"]][row["amount"] < 0] += abs(row["amount"])
	paired = sum((min(amounts) for amounts in transfers.values()), Decimal(0))
	cash_total["inflow"] -= paired
	cash_total["outflow"] -= paired

	sle = frappe.qb.DocType("Stock Ledger Entry")
	stock_query = (frappe.qb.from_(sle).select(sle.warehouse, Sum(sle.stock_value_difference).as_("value"))
		.where((sle.company == company_name) & (sle.is_cancelled == 0) & (sle.posting_date <= end))
		.groupby(sle.warehouse))
	if store:
		warehouses = [row.warehouse for row in stores if row.name == store]
		warehouses += frappe.get_all("Warehouse", filters={"company": company_name,
			"retail_quarantine_store": store}, pluck="name")
		stock_query = stock_query.where(sle.warehouse.isin(warehouses))
	stock_balance = [{"warehouse": name, "value": money(value)} for name, value in stock_query.run()]
	return {"company": company_name, "currency": company_doc.default_currency,
		"from_date": start, "to_date": end, "store": store, "totals": totals(total),
		"stores": [{"name": row.name, "label": row.store_name, "active": row.active, **totals(groups[row.name])}
			for row in stores if selected(row.name)],
		"common": totals(groups[COMMON]) if not store else None,
		"unassigned": totals(groups[UNASSIGNED]) if not store else None,
		"cash": {"totals": cash_total, "accounts": balances, "rows": cash_details},
		"debts": debt(company_name, store, outlet, end),
		"stock": stock_balance, "details": details,
		"repost_pending": bool(frappe.db.exists("Repost Item Valuation", {
			"company": company_name, "docstatus": 1, "status": ["not in", ["Completed", "Skipped"]]})),
		"cogs_differences": [{"name": row.name, "difference": money(cogs[row.name] - gl_cogs[row.name])}
			for row in sales if not row.archive_lines and selected(outlet(row.cost_center)) and money(cogs[row.name] - gl_cogs[row.name])],
	}


def _report(fields):
	_fields(fields, ("company", "from_date", "to_date", "store", *(("origin",) if "origin" in fields else ())))
	name = company(fields["company"])
	start, end = returns_views._period(fields["from_date"], fields["to_date"])
	return calculate(name, start, end, fields["store"] or None, origin=fields.get("origin", "all"))


@_endpoint("GET", sensitive=True)
def report(**fields):
	return _report(fields)


@_endpoint("GET", sensitive=True)
def export(**fields):
	result = _report(fields)
	output = io.StringIO()
	writer = csv.writer(output, delimiter=";")
	writer.writerow(["Организация", "Валюта", "Начало", "Конец", "Показатель", "Сумма"])
	name = result["company"]
	if name.lstrip().startswith(("=", "+", "-", "@")) or name.startswith(("\t", "\r", "\n")):
		name = "'" + name
	for key, value in result["totals"].items():
		writer.writerow([name, result["currency"], result["from_date"], result["to_date"], key, value])
	frappe.local.response.update(type="download", filename="finance.csv", filecontent="\ufeff" + output.getvalue())
