"""End-to-end timed verification on the disposable stage 13 load fixture."""

import base64
import io
from contextlib import ExitStack
from time import perf_counter, sleep
from uuid import uuid4

import frappe
import openpyxl

from retail_management import excel_checks, excel_files
from retail_management.acceptance import accounts
from retail_management.demo import CASHIERS, COMPANY, OWNER, require_demo
from retail_management.staff_checks import _cookie, _rpc, _session


def run(port=8319):
	require_demo()
	if frappe.local.site != "dashboard-load.localhost":
		frappe.throw("Используйте отдельный синтетический сайт dashboard-load.localhost.")
	origin = "http://127.0.0.1:" + str(int(port))
	fields = excel_files.SCHEMA["products"][1]
	items = frappe.get_all("Item", filters={"name": ["like", "LOAD-SKU-%"]}, pluck="name", order_by="name")
	assert len(items) == 5000, len(items)
	tag = uuid4().hex[:8]
	raw = excel_files.workbook([("Товары", list(fields.values()),
		((f"EXT-{tag}-{index:05d}", item, "", "", "", "", "", "", "", "", "", "")
			for index, item in enumerate(items)))])
	with accounts() as passwords, ExitStack() as stack:
		owner, cashier = [stack.enter_context(_session()) for _ in range(2)]
		_cookie(owner, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, origin, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		options = _rpc(owner, origin, "excel_import.options", query={"company": COMPANY})
		cfg = excel_checks.config("catalog", options, ("products",))

		def cashier_time():
			t0 = perf_counter()
			_rpc(cashier, origin, "cashier.context")
			return round(perf_counter() - t0, 3)

		baseline = [cashier_time() for _ in range(3)]
		begin = perf_counter()
		job = _rpc(owner, origin, "excel_import.upload", {"company": COMPANY, "filename": "synthetic-5000.xlsx",
			"content": base64.b64encode(raw).decode()})["job"]
		uploaded = round(perf_counter() - begin, 3)
		begin = perf_counter()
		p = _rpc(owner, origin, "excel_import.validate", {"job": job, "config": cfg})
		validated = round(perf_counter() - begin, 3)
		assert p["summary"]["sku"] == 5000 and p["errors"] == 0, p.get("issues")
		begin = perf_counter()
		ack = _rpc(owner, origin, "excel_import.confirm", {"job": job, "token": p["token"]})
		assert ack["status"] == "В очереди / выполняется", ack
		during = []
		while perf_counter() - begin < 240:
			during.append(cashier_time())
			progress = _rpc(owner, origin, "excel_import.progress", query={"job": job})
			if progress["status"] != ack["status"]:
				break
			sleep(.5)
		assert progress["status"] == "Завершён", progress
		elapsed = round(perf_counter() - begin, 3)
		result = progress["result"]
		assert result["summary"]["matched"] == 5000 and not result["items_created"] and not result["stock_entries"]
		from retail_management import dashboard

		fields = {"company": COMPANY, "from_date": options["today"], "to_date": options["today"],
			"store": options["stores"][0]["name"], **dict.fromkeys(dashboard.PRODUCT_FILTERS, ""),
			"group": "name", "sort": "net_revenue", "direction": "desc", "report": "inventory"}
		response = owner.get(origin + "/api/method/retail_management.excel_export.export", params=fields, timeout=60)
		assert response.ok
		with io.BytesIO(response.content) as raw_book:
			report = openpyxl.load_workbook(raw_book, read_only=True)
			rows = list(report["Текущие остатки"].values)
			assert len(rows) > 5000 and all(row[0] == fields["store"] for row in rows[1:])
			report.close()
		fields["sku"] = items[0]
		fields["category"] = frappe.db.get_value("Item", items[0], "item_group")
		response = owner.get(origin + "/api/method/retail_management.excel_export.export", params=fields, timeout=60)
		assert response.ok
		report = openpyxl.load_workbook(io.BytesIO(response.content), read_only=True)
		line, = list(report["Текущие остатки"].values)[1:]
		assert line[1] == fields["sku"] and line[3] == fields["category"]
		report.close()
		print("PASS 23 XLSX передал весь отфильтрованный склад, включая строки за пределами страницы", flush=True)
		print({"sku": len(items), "xlsx_bytes": len(raw), "upload_seconds": uploaded,
			"validation_seconds": validated, "elapsed_seconds": elapsed, "worker": result.get("execution"),
			"cashier_baseline_seconds": baseline, "cashier_during_seconds": during}, flush=True)
		print("PASS 26 нагрузка, атомарное проведение 5 000 соответствий и параллельная касса", flush=True)
