"""Measure live POS alongside an XLSX export, analytics and a real opening import."""

import argparse
import base64
import os
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
from math import ceil
from statistics import mean, median
from time import perf_counter, sleep
from uuid import uuid4

import frappe
from retail_management import dashboard, excel_checks, finance, pos_checks
from retail_management.acceptance import accounts, approved
from retail_management.checks import STORES
from retail_management.demo import CASHIERS, COMPANY, OWNER, require_demo
from retail_management.purchase_checks import _variants
from retail_management.staff_checks import _cookie, _rpc, _session

ORIGIN = os.environ.get("RETAIL_ACCEPTANCE_ORIGIN", "https://" + os.environ["RETAIL_SITE"] + ":8443")
CA = os.environ.get("RETAIL_ACCEPTANCE_CA", "/run/retail/ca.pem")
WORKLOADS = {
	"solo": (1, (), False, False),
	"two-outlets": (2, (), False, False),
	"month": (1, ("month",), False, False),
	"year": (1, ("year",), False, False),
	"analytics": (1, ("month", "year", "mixed"), False, False),
	"import": (1, (), True, False),
	"export": (1, (), False, True),
	"mixed": (2, ("mixed",), True, True),
}


def stats(samples):
	return {"count": len(samples), "mean": round(mean(samples), 3), "median": round(median(samples), 3),
		"p95": round(sorted(samples)[ceil(len(samples) * .95) - 1], 3), "max": round(max(samples), 3)}


def login(stack, passwords, email, route, title):
	client = stack.enter_context(_session())
	client.verify = CA
	_cookie(client, ORIGIN, email, passwords[email], route, title)
	return client


def reconcile(sales):
	assert len(sales) == len(set(sales))
	frappe.db.rollback()
	for doctype, fields, expected in (
		("Sales Invoice", ["name", "docstatus", "is_pos", "paid_amount", "outstanding_amount"], [(1, 1, 3900, 0)]),
		("Sales Invoice Payment", ["parent", "amount"], [(3900,)]),
		("Stock Ledger Entry", ["voucher_no", "actual_qty", "stock_value_difference", "is_cancelled"],
			[(-1, -1500, 0)]),
		("Payment Ledger Entry", ["voucher_no", "amount", "delinked"], [(-3900, 0), (3900, 0)]),
	):
		grouped = defaultdict(list)
		for name, *values in frappe.get_all(doctype, fields=fields, filters={fields[0]: ["in", sales]}, as_list=True):
			grouped[name].append(tuple(values))
		assert set(grouped) == set(sales), doctype
		assert all(sorted(rows) == expected for rows in grouped.values()), doctype
	account = frappe.qb.DocType("Account")
	gl = frappe.qb.DocType("GL Entry")
	entries = (frappe.qb.from_(gl).join(account).on(gl.account == account.name)
		.select(gl.voucher_no, account.root_type, account.account_type, gl.debit, gl.credit)
		.where(gl.voucher_no.isin(sales) & (gl.voucher_type == "Sales Invoice") & (gl.is_cancelled == 0)).run())
	balances = defaultdict(lambda: defaultdict(int))
	for name, root, kind, debit, credit in entries:
		balances[name]["Income" if root == "Income" else kind] += debit - credit
	assert set(balances) == set(sales)
	assert all(sum(amounts.values()) == 0 and amounts["Cost of Goods Sold"] == 1500
		and amounts["Stock"] == -1500 and amounts["Income"] == -3900 for amounts in balances.values())
	return len(sales)


def run(new_sku=120, *, workload="mixed", sales=100):
	require_demo()
	assert frappe.local.site == "dashboard-load.localhost"
	cashiers, periods, import_enabled, export_enabled = WORKLOADS[workload]
	assert sales >= cashiers
	items = frappe.db.count("Item", {"name": ["like", "LOAD-SKU-%"]})
	history = frappe.db.count("Sales Invoice", {"name": ["like", "LOAD-SALE-%"], "docstatus": 1})
	assert items >= 5000 and history >= 10000
	pos_checks.ORIGIN = ORIGIN
	tag = uuid4().hex[:8]
	end = finance.today()
	starts = {"mixed": end - timedelta(days=190), "year": end - timedelta(days=364), "month": end.replace(day=1)}
	params = {"company": COMPANY, "from_date": str(starts["mixed"]), "to_date": str(end), "store": ""}
	with accounts() as passwords, ExitStack() as stack:
		owner = login(stack, passwords, OWNER, "retail-owner", "Управление магазином")
		analytics = [login(stack, passwords, OWNER, "retail-owner", "Управление магазином") for _ in periods]
		exporter = login(stack, passwords, OWNER, "retail-owner", "Управление магазином") if export_enabled else None
		registers = [login(stack, passwords, email, "retail-cashier", "Рабочее место кассира")
			for email in CASHIERS[:cashiers]]
		counts = [sales // cashiers + (index < sales % cashiers) for index in range(cashiers)]
		skus = []
		for index, client in enumerate(registers):
			pos_checks._cleanup_shift(client)
			_, [sku] = _variants(owner, ORIGIN, "Нагрузка " + tag + str(index), ("42",))
			pos_checks._price(owner, sku, 3900)
			pos_checks._provision(sku, counts[index] + 2, warehouse=STORES[index], time="00:01:00")
			pos_checks._raw(client, "open_shift", {"opening": 0})
			skus.append(sku)
		if import_enabled:
			options = _rpc(owner, ORIGIN, "excel_import.options", query={"company": COMPANY})
			records = excel_checks.records(new_sku, tag)
			job = _rpc(owner, ORIGIN, "excel_import.upload", {"company": COMPANY, "filename": "load-opening.xlsx",
				"content": base64.b64encode(excel_checks.book(records)).decode()})["job"]
			settings = excel_checks.config("opening", options, records)
			check = _rpc(owner, ORIGIN, "excel_import.validate", {"job": job, "config": settings})
			assert check["errors"] == 0 and check["summary"]["sku"] == new_sku, check["issues"]

		def import_job():
			begin = perf_counter()
			accepted = _rpc(owner, ORIGIN, "excel_import.confirm", {"job": job, "token": check["token"]})
			assert accepted["status"] == "В очереди / выполняется"
			while perf_counter() - begin < 900:
				current = _rpc(owner, ORIGIN, "excel_import.progress", query={"job": job})
				if current["status"] != accepted["status"]:
					break
				sleep(.6)
			result = current["result"]
			assert current["status"] == "Завершён", current
			assert len(result["items_created"]) == new_sku and result["stock_entries"]
			assert result["reconciliation"]["qty"] == new_sku + 5
			return {"elapsed_seconds": round(perf_counter() - begin, 3), "worker": result.get("execution", {}),
				"documents": len(result["stock_entries"]), "new_sku": len(result["items_created"])}

		def reports(client, period):
			times = []
			for _ in range(5):
				begin = perf_counter()
				value = _rpc(client, ORIGIN, "dashboard.overview",
					query={**params, "from_date": str(starts[period]), "grain": "month"})
				assert value["totals"]["sales_count"] >= (history if period != "month" else 1)
				times.append(perf_counter() - begin)
			return stats(times)

		def export():
			fields = {**params, **dict.fromkeys(dashboard.PRODUCT_FILTERS, ""), "report": "inventory",
				"group": "name", "sort": "net_revenue", "direction": "desc"}
			begin = perf_counter()
			response = exporter.get(ORIGIN + "/api/method/retail_management.excel_export.export",
				params=fields, timeout=120)
			assert response.ok and response.content.startswith(b"PK")
			return {"seconds": round(perf_counter() - begin, 3), "bytes": len(response.content)}

		def buy(client, sku, count):
			search, quotes, times, documents = [], [], [], []
			for _ in range(count):
				begin = perf_counter()
				assert pos_checks._get(client, "lookup", query=sku)["sku"] == sku
				search.append(perf_counter() - begin)
				begin = perf_counter()
				terms = approved(client, ORIGIN, pos_checks._base([(sku, 1)]))
				quotes.append(perf_counter() - begin)
				begin = perf_counter()
				doc = pos_checks._raw(client, "sale", terms)
				assert doc["total"] == 3900
				times.append(perf_counter() - begin)
				documents.append(doc["sale"])
			return search, quotes, times, documents

		with ThreadPoolExecutor(max_workers=cashiers + len(periods) + import_enabled + export_enabled) as pool:
			import_result = pool.submit(import_job) if import_enabled else None
			report_results = {period: pool.submit(reports, client, period)
				for period, client in zip(periods, analytics, strict=True)}
			export_result = pool.submit(export) if export_enabled else None
			clients = [pool.submit(buy, client, sku, count)
				for client, sku, count in zip(registers, skus, counts, strict=True)]
			measurements = [future.result() for future in clients]
			checked = reconcile([name for _, _, _, docs in measurements for name in docs])
			print({"workload": workload, "history": history, "existing_sku": items, "cashiers": cashiers,
				"lookup_seconds": stats([value for search, _, _, _ in measurements for value in search]),
				"quote_seconds": stats([value for _, quotes, _, _ in measurements for value in quotes]),
				"sale_seconds": stats([value for _, _, times, _ in measurements for value in times]),
				"reports": {period: future.result() for period, future in report_results.items()},
				"export": export_result.result() if export_result else None,
				"import": import_result.result() if import_result else None,
				"reconciled_sales": checked, "errors": 0}, flush=True)
		for client in registers:
			pos_checks._cleanup_shift(client)
	print(f"PASS release {workload} load", flush=True)


if __name__ == "__main__":
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument("--workload", choices=WORKLOADS, default="mixed")
	parser.add_argument("--sales", type=int, default=100)
	args = parser.parse_args()
	frappe.init(os.environ["RETAIL_SITE"])
	frappe.connect()
	try:
		run(workload=args.workload, sales=args.sales)
	finally:
		frappe.destroy()
