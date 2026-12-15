"""Report load fixture for an empty, disposable synthetic dashboard-load site."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import timedelta
from time import perf_counter

import frappe
from frappe.utils import now_datetime, nowdate

from retail_management import finance
from retail_management.acceptance import accounts
from retail_management.checks import STORES, SUPPLIER, receive, sale_doc, submit
from retail_management.demo import CASHIERS, COMPANY, MODES, OWNER, ensure, require_demo
from retail_management.staff_checks import _cookie, _session
from retail_management.store_model import STORE

COUNT = 5000


def _template(warehouse, cashier, item):
	ensure("Supplier", {"supplier_name": SUPPLIER}, supplier_type="Company")
	template = warehouse.removesuffix(" - RT2")
	submit("POS Opening Entry", company=COMPANY, pos_profile=template,
		user=frappe.db.get_value("User", {"email": cashier}, "name"),
		posting_date=nowdate(), period_start_date=f"{nowdate()} 06:00:00",
		balance_details=[{"mode_of_payment": MODES[0], "opening_amount": 0}])
	incoming = receive(item, warehouse, 2, 1500, "07:00:00")
	outgoing = frappe.get_doc(sale_doc(item, 3900, warehouse, str(now_datetime().time()))).insert().submit()

	def rows(dt, **filters):
		return frappe.get_all(dt, filters=filters, fields=["*"], order_by="name")

	return {
		"Sales Invoice": rows("Sales Invoice", name=outgoing.name),
		"Sales Invoice Item": rows("Sales Invoice Item", parent=outgoing.name),
		"Sales Invoice Payment": rows("Sales Invoice Payment", parent=outgoing.name),
		"Stock Ledger Entry": rows("Stock Ledger Entry", voucher_no=["in", [incoming.name, outgoing.name]]),
		"GL Entry": rows("GL Entry", voucher_no=outgoing.name),
		"Bin": rows("Bin", warehouse=warehouse, item_code=item),
	}


def seed():
	require_demo()
	if frappe.local.site != "dashboard-load.localhost" or frappe.db.count("Sales Invoice"):
		frappe.throw("Требуется пустой синтетический сайт dashboard-load.localhost.")
	item = ensure("Item", {"item_code": "LOAD-REFERENCE"}, item_name="Нагрузочный образец",
		item_group=frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
		stock_uom="Nos", is_stock_item=1, valuation_method="FIFO").name
	source = frappe.db.get_value("Item", item, "*", as_dict=True)
	fields = list(source)
	skus = [f"LOAD-SKU-{i:05d}" for i in range(COUNT)]
	frappe.db.bulk_insert("Item", fields,
		(tuple({**source, "name": sku, "item_code": sku, "item_name": sku}[key] for key in fields)
			for sku in skus), chunk_size=400)
	for index, (warehouse, cashier) in enumerate(zip(STORES, CASHIERS, strict=True)):
		templates = _template(warehouse, cashier, item)
		# Replication is confined to this workload. The templates were created
		# through ERPNext; remapping keeps analytics, dimensions and costs aligned.
		issued = templates["Sales Invoice"][0].name
		item_row = templates["Sales Invoice Item"][0].name
		sale_day = finance.today()
		sales_owner = frappe.db.get_value("User", {"email": cashier}, "name")

		def transform(record, sku, i, line, dt):
			day = sale_day - timedelta(days=i % 180)
			invoice = f"LOAD-SALE-{index}-{i:05d}"
			line_name = f"LOAD-LINE-{index}-{i:05d}"
			record = dict(record)
			for key, value in (("item_code", sku), ("item_name", sku), ("posting_date", day),
				("owner", sales_owner), ("modified_by", sales_owner)):
				if key in record:
					record[key] = value
			if dt == "Sales Invoice":
				record["name"] = invoice
			elif dt == "Sales Invoice Item":
				record.update(name=line_name, parent=invoice)
			elif dt == "Sales Invoice Payment":
				record.update(name=f"LOAD-PAY-{index}-{i:05d}", parent=invoice)
			else:
				record["name"] = f"LOAD-{dt.replace(' ', '')}-{index}-{i:05d}-{line}"
			if "voucher_no" in record:
				record["voucher_no"] = invoice if record["voucher_no"] == issued else f"LOAD-IN-{index}-{i:05d}"
			if record.get("voucher_detail_no") == item_row:
				record["voucher_detail_no"] = line_name
			if record.get("against_voucher") == issued:
				record["against_voucher"] = invoice
			if record.get("posting_datetime"):
				record["posting_datetime"] = frappe.utils.get_datetime(f"{day} {record['posting_time']}")
			return record

		for dt, records in templates.items():
			fields = list(records[0])
			frappe.db.bulk_insert(dt, fields, (
				tuple(converted[key] for key in fields)
				for i, sku in enumerate(skus)
				for line, record in enumerate(records)
				for converted in [transform(record, sku, i, line, dt)]
			), chunk_size=350)
	frappe.db.commit()
	print({"items": frappe.db.count("Item"), "sales": frappe.db.count("Sales Invoice", {"docstatus": 1}),
		"ledger": frappe.db.count("GL Entry"), "stores": len(STORES)}, flush=True)


def benchmark(port=8317):
	require_demo()
	if frappe.local.site != "dashboard-load.localhost" or frappe.db.count("Sales Invoice") < 10000:
		frappe.throw("Сначала подготовьте нагрузочный сайт.")
	end = finance.today()
	point = frappe.db.get_value(STORE, {"company": COMPANY}, "name")
	cases = [("month", end.replace(day=1), ""), ("year", end.replace(month=1, day=1), ""),
		("store", end.replace(month=1, day=1), point), ("page-125", end.replace(month=1, day=1), "")]
	origin = f"http://127.0.0.1:{int(port)}"
	with accounts() as passwords, ExitStack() as stack:
		clients = [stack.enter_context(_session()) for _ in cases]
		for client in clients:
			_cookie(client, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")

		def call(client, case):
			label, start, store = case
			params = {"company": COMPANY, "from_date": str(start), "to_date": str(end), "store": store}
			method = "overview"
			if label == "page-125":
				method = "products"
				params.update(dict.fromkeys(("category", "model", "sku", "size", "color", "query"), ""))
				params.update({"group": "name", "sort": "net_revenue", "direction": "desc", "page": 125})
			else:
				params["grain"] = "month"
			begin = perf_counter()
			response = client.get(origin + "/api/method/retail_management.dashboard." + method,
				params=params, timeout=90)
			assert response.ok, (label, response.status_code, response.text[:250])
			result = response.json()["message"]
			if method == "products":
				assert len(result["rows"]) == 40 and result["next"] and result["reconciliation"] == {
					"net_revenue": 0, "net_cost": 0}
			else:
				assert result["totals"]["sales_count"] > 0
			return {"case": label, "seconds": round(perf_counter() - begin, 3), "bytes": len(response.content)}

		for client, case in zip(clients, cases, strict=True):
			print({"sequential": call(client, case)}, flush=True)
		with ThreadPoolExecutor(max_workers=len(cases)) as pool:
			for result in pool.map(call, clients, cases):
				print({"parallel": result}, flush=True)
