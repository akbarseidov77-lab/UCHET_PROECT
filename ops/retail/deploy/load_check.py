"""Measure live POS alongside an XLSX export, analytics and a real opening import."""

import base64
import os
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
from retail_management.demo import CASHIERS, COMPANY, OWNER, require_demo
from retail_management.purchase_checks import _variants
from retail_management.staff_checks import _cookie, _rpc, _session

ORIGIN = os.environ.get("RETAIL_ACCEPTANCE_ORIGIN", "https://" + os.environ["RETAIL_SITE"] + ":8443")
CA = os.environ.get("RETAIL_ACCEPTANCE_CA", "/run/retail/ca.pem")


def stats(samples):
	return {"count": len(samples), "mean": round(mean(samples), 3), "median": round(median(samples), 3),
		"p95": round(sorted(samples)[ceil(len(samples) * .95) - 1], 3), "max": round(max(samples), 3)}


def login(stack, passwords, email, route, title):
	client = stack.enter_context(_session())
	client.verify = CA
	_cookie(client, ORIGIN, email, passwords[email], route, title)
	return client


def run(new_sku=120):
	require_demo()
	assert frappe.local.site == "dashboard-load.localhost"
	items = frappe.db.count("Item", {"name": ["like", "LOAD-SKU-%"]})
	history = frappe.db.count("Sales Invoice", {"name": ["like", "LOAD-SALE-%"], "docstatus": 1})
	assert items >= 5000 and history >= 10000
	pos_checks.ORIGIN = ORIGIN
	tag = uuid4().hex[:8]
	end = finance.today()
	start = end - timedelta(days=190)
	params = {"company": COMPANY, "from_date": str(start), "to_date": str(end), "store": ""}
	with accounts() as passwords, ExitStack() as stack:
		owner, analytics, exporter = [login(stack, passwords, OWNER, "retail-owner", "Управление магазином")
			for _ in range(3)]
		registers = [login(stack, passwords, email, "retail-cashier", "Рабочее место кассира") for email in CASHIERS]
		skus = []
		for index, client in enumerate(registers):
			pos_checks._cleanup_shift(client)
			_, [sku] = _variants(owner, ORIGIN, "Нагрузка " + tag + str(index), ("42",))
			pos_checks._price(owner, sku, 3900)
			from retail_management.checks import STORES

			pos_checks._provision(sku, 12, warehouse=STORES[index], time="00:01:00")
			pos_checks._raw(client, "open_shift", {"opening": 0})
			skus.append(sku)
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

		def reports():
			times = []
			for _ in range(5):
				begin = perf_counter()
				value = _rpc(analytics, ORIGIN, "dashboard.overview", query={**params, "grain": "month"})
				assert value["totals"]["sales_count"] >= history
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

		def buy(client, sku):
			search, quotes, sales = [], [], []
			for _ in range(10):
				begin = perf_counter()
				assert pos_checks._get(client, "lookup", query=sku)["sku"] == sku
				search.append(perf_counter() - begin)
				begin = perf_counter()
				terms = approved(client, ORIGIN, pos_checks._base([(sku, 1)]))
				quotes.append(perf_counter() - begin)
				begin = perf_counter()
				doc = pos_checks._raw(client, "sale", terms)
				assert doc["total"] == 3900
				sales.append(perf_counter() - begin)
			return search, quotes, sales

		with ThreadPoolExecutor(max_workers=5) as pool:
			import_result = pool.submit(import_job)
			report_result = pool.submit(reports)
			export_result = pool.submit(export)
			clients = [pool.submit(buy, client, sku) for client, sku in zip(registers, skus, strict=True)]
			measurements = [future.result() for future in clients]
			print({"history": history, "existing_sku": items,
				"lookup_seconds": stats([value for search, _, _ in measurements for value in search]),
				"quote_seconds": stats([value for _, quotes, _ in measurements for value in quotes]),
				"sale_seconds": stats([value for _, _, sales in measurements for value in sales]), "owners_seconds": report_result.result(),
				"export": export_result.result(), "import": import_result.result(), "errors": 0}, flush=True)
		for client in registers:
			pos_checks._cleanup_shift(client)
		print("PASS release mixed load", flush=True)


if __name__ == "__main__":
	frappe.init(os.environ["RETAIL_SITE"])
	frappe.connect()
	try:
		run()
	finally:
		frappe.destroy()
