"""Stage 8 HTTP acceptance on a disposable retail_demo site."""

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

from retail_management import inventory
from retail_management.acceptance import accounts, basket
from retail_management.checks import STORES, account_net as ledger_net, movement as stock_movement, submit
from retail_management.demo import CASHIERS, COMPANY, OWNER, PRICE_LIST, require_demo
from retail_management.purchase_checks import _bin, _key, _parallel, _variants
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import MANAGER, STORE


def movement(voucher):
	frappe.db.rollback()
	return stock_movement(voucher)


def account_net(voucher, account):
	frappe.db.rollback()
	return ledger_net(voucher, account)


def run(port=8308, replay_path=None):
	require_demo()
	assert port == 8308 and (replay_path is None or str(replay_path).startswith("/tmp/stage08-"))
	origin = f"http://127.0.0.1:{port}"
	tag = _key()[:9]
	date = today()
	stores = [frappe.db.get_value(STORE, {"warehouse": warehouse}) for warehouse in STORES]

	with accounts() as passwords, ExitStack() as stack:
		owner, second, cashier = [stack.enter_context(_session()) for _ in range(3)]
		for client in (owner, second):
			_cookie(client, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, origin, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")

		def inv(method, payload, code=200):
			return _rpc(owner, origin, "inventory." + method, {"company": COMPANY, **payload}, code=code)

		def view(method, payload):
			return _rpc(owner, origin, "inventory_views." + method, query={"company": COMPANY, **payload})

		def initial(sku, layers, store=stores[0], day=date):
			return {"company": COMPANY, "store": store, "sku": sku, "date": day, "comment": f"Срез {tag}",
				"key": _key(), "layers": [
					{"qty": qty, "rate": rate, "original_date": original} for qty, rate, original in layers]}

		def count(skus, scope="selected", category=""):
			return inv("create_count", {"store": stores[0], "skus": skus, "scope": scope,
				"category": category, "key": _key()})["name"]

		def change(doc, rows=None, add="", scan="", revision=1, code=200):
			return inv("update_count", {"count": doc, "rows": rows or {}, "add": add,
				"scan": scan, "revision": revision}, code=code)

		def run_count(doc, revision=2, **opts):
			payload = {"company": COMPANY, "count": doc, "revision": revision, "key": _key()}
			return ["inventory.confirm", payload, inv("confirm", payload, **opts)]

		def row(qty, comment="", rate=None):
			return {"actual": qty, "rate": rate, "comment": comment}

		def sale(sku, qty=1):
			payload = basket(sku)
			payload["items"][0]["qty"] = qty
			return _rpc(cashier, origin, "cashier.sale", payload)["sale"]

		def writeoff(sku, rate=1500, reference=None):
			return {"company": COMPANY, "store": stores[0], "sku": sku, "qty": 1,
				"expected_value": rate, "reason": "damage", "reference": reference or _key(),
				"comment": "Повреждение при выкладке", "key": _key()}

		def purchase(sku, qty, rate, day=date):
			frappe.db.rollback()
			doc = submit("Purchase Receipt", company=COMPANY, supplier=supplier, currency="RUB",
				set_posting_time=1, posting_date=day, posting_time="06:00:00",
				items=[{"item_code": sku, "warehouse": STORES[0], "qty": qty, "rate": rate}])
			frappe.db.commit()
			return doc.name

		def transfer(sku, qty=1):
			return _rpc(owner, origin, "stores.transfer", {"source": stores[0], "target": stores[1],
				"items": [{"sku": sku, "qty": qty}], "key": _key()})["document"]

		def balances(sku, store="", availability="", page=1):
			return view("balances", {"store": store, "sku": sku, "query": "", "size": "", "color": "",
				"category": "", "model": "", "availability": availability, "page": page})

		def document_counts():
			return {kind: frappe.db.count(kind) for kind in ("Stock Entry", "Stock Ledger Entry", "GL Entry",
				"Purchase Invoice", "Payment Entry", "Sales Invoice")}

		owner_doc = frappe.get_doc("User", {"email": OWNER})
		owner_doc.add_roles(MANAGER)
		frappe.db.commit()
		try:
			third = _rpc(owner, origin, "stores.create", {"company": COMPANY, "store_name": "Учебная точка №3",
				"store_code": "INV-" + tag.upper(), "address": "Учебный адрес"})["store"]
		finally:
			owner_doc.reload().remove_roles(MANAGER)
			frappe.db.commit()
		supplier = _rpc(owner, origin, "suppliers.save", {"company": COMPANY, "supplier": "",
			"label": "Учебный поставщик склада " + tag, "supplier_type": "Company", "tax_id": "",
			"comment": "", "person": "", "phone": "", "email": "", "city": "", "address": ""})["supplier"]
		_, skus = _variants(owner, origin, "Инвентаризация " + tag, ("42", "44", "46", "48", "50", "52"))
		_, other = _variants(owner, origin, "Складская сверка " + tag, ("42", "44", "46", "48", "50", "52"), "Бордовый")
		_, fixtures = _variants(owner, origin, "Проверка проводок " + tag, ("42", "44", "46", "48"))
		native_sku, inbound, supplier_return, transfer_sku = fixtures
		start, layered, lack, extra, noop, stale = skus
		damage, race, old, zero, fault, missing = other
		_rpc(owner, origin, "catalog.prices", {"company": COMPANY, "price_list": PRICE_LIST,
			"skus": skus + other[:-1] + fixtures, "price": 3900})
		_rpc(cashier, origin, "cashier.open_shift", {"opening": 0})
		adjust = frappe.db.get_value("Company", COMPANY, "stock_adjustment_account")

		open_payload = initial(start, [(5, 1500, "")], day=add_days(date, -2))
		before = document_counts()
		opened = inv("opening", open_payload)
		assert opened["value"] == 7500 and _bin(start, STORES[0]) == (5, 7500)
		doc = frappe.get_doc("Stock Entry", opened["documents"][0])
		assert doc.is_opening == "Yes" and doc.owner == owner_doc.name and not doc.retail_original_receipt_date
		assert account_net(doc.name, doc.items[0].expense_account) == -7500
		assert all(document_counts()[kind] == before[kind] for kind in ("Purchase Invoice", "Payment Entry", "Sales Invoice"))
		assert inv("opening", open_payload) == opened
		inv("opening", {**open_payload, "comment": "Другое основание"}, code=409)
		inv("opening", {**open_payload, "key": _key()}, code=409)
		print("PASS 03 opening and GL", flush=True)

		inv("opening", initial(start, [(1, 1500, "")], stores[1]))
		inv("opening", initial(start, [(2, 1500, "")], third))
		result = balances(start)
		assert len(result["rows"]) == 3 and result["summary"]["business"] == {
			"qty": 8, "sku": 1, "cost": 12000, "retail": 31200, "unpriced": 0, "absent": 0, "low": 0}
		assert balances(start, third)["rows"][0]["actual_qty"] == 2 and not balances(start, page=2)["rows"]
		print("PASS 01 three outlets, valuation and pagination", flush=True)

		layered_open = inv("opening", initial(layered, [(2, 1500, add_days(date, -120)), (3, 1700, "")]))
		assert layered_open["value"] == 8100 and _bin(layered, STORES[0]) == (5, 8100)
		assert movement(sale(layered, 3)) == (-3, -4700) and _bin(layered, STORES[0]) == (2, 3400)
		print("PASS 04 opening layers", flush=True)

		purchase(noop, 5, 1500, add_days(date, -10))
		purchase(noop, 3, 1700, add_days(date, -5))
		doc = count([noop])
		change(doc, {noop: row(8)})
		frappe.db.rollback()
		before = document_counts()
		noop_result = run_count(doc)
		assert not noop_result[2]["documents"]
		frappe.db.rollback()
		assert document_counts() == before and _bin(noop, STORES[0]) == (8, 12600)
		print("PASS 05 unchanged count", flush=True)
		assert movement(sale(noop, 6)) == (-6, -9200) and _bin(noop, STORES[0]) == (2, 3400)
		purchase(fault, 5, 1500, add_days(date, -10))
		purchase(fault, 3, 1700, add_days(date, -5))
		doc = count([fault])
		change(doc, {fault: row(6, f"Многослойная недостача {tag}")})
		adjustment = run_count(doc)[2]["documents"][0]
		assert movement(adjustment) == (-2, -3000)
		queue = frappe.db.get_value("Stock Ledger Entry", {"voucher_no": adjustment}, "stock_queue")
		assert json.loads(queue) == [[3, 1500], [3, 1700]]
		assert movement(sale(fault, 4)) == (-4, -6200) and _bin(fault, STORES[0]) == (2, 3400)
		purchase(native_sku, 5, 1500, add_days(date, -10))
		purchase(native_sku, 3, 1700, add_days(date, -5))
		native = frappe.get_doc({"doctype": "Stock Reconciliation", "company": COMPANY,
			"purpose": "Stock Reconciliation", "posting_date": date, "expense_account": adjust,
			"cost_center": STORES[0], "items": [{"item_code": native_sku, "warehouse": STORES[0],
				"qty": 6, "valuation_rate": 1575}]}).insert()
		native.submit()
		frappe.db.commit()
		native_queue = frappe.db.get_value("Stock Ledger Entry", {"voucher_no": native.name}, "stock_queue")
		assert json.loads(native_queue) == [[6, 1575]], native_queue
		print("PASS 09 native FIFO after matching count and shortage", flush=True)

		inv("opening", initial(lack, [(10, 1500, "")]))
		inv("opening", initial(extra, [(5, 1500, "")]))
		doc = count([lack, extra, start])
		change(doc, {lack: row(8, f"Акт {tag}"), extra: row(7, "Найден товар")})
		inv("confirm", {"count": doc, "revision": 2, "key": _key()}, code=400)
		assert _bin(lack, STORES[0]) == (10, 15000)
		change(doc, {extra: row(7, "Найден товар", 1500)}, revision=2)
		review = inv("review", {"count": doc, "revision": 3})
		assert not review["stale"] and review["rows"][lack]["value"] == -3000 and review["rows"][extra]["value"] == 3000
		confirm_replay = run_count(doc, 3)
		assert _bin(lack, STORES[0]) == (8, 12000) and _bin(extra, STORES[0]) == (7, 10500)
		assert _bin(start, STORES[0]) == (5, 7500)
		tx = view("counts", {"store": stores[0], "page": 1})
		assert any(row["name"] == doc and row["differences"] == 2 and row["state"] == "completed" for row in tx["rows"])
		assert sorted(account_net(doc, adjust) for doc in confirm_replay[2]["documents"]) == [-3000, 3000]
		inv("writeoff", writeoff(lack, reference=f"Акт {tag}"), code=409)
		assert inv("confirm", confirm_replay[1]) == confirm_replay[2]
		doc = count([], "category", "Платья")
		change(doc, {start: row(5)})
		run_count(doc)
		assert _bin(extra, STORES[0]) == (7, 10500)
		doc = count([], "full")
		change(doc, {start: row(5)})
		run_count(doc)
		print("PASS 06, 07, 08 shortage, surplus, untouched rows and category/full", flush=True)

		inv("opening", initial(stale, [(5, 1500, "")]))
		doc = count([stale])
		change(doc, {stale: row(5)})
		customer_sale = sale(stale)
		run_count(doc, code=409)
		doc = count([stale])
		change(doc, {stale: row(4)})
		second_sale = sale(stale)
		frappe.db.rollback()
		returned = make_sales_return(second_sale)
		returned.insert().submit()
		frappe.db.commit()
		assert _bin(stale, STORES[0]) == (4, 6000)
		assert inv("review", {"count": doc, "revision": 2})["stale"] == [stale]
		run_count(doc, code=409)
		print("PASS 10 movement conflict including equal ending stock", flush=True)

		damage_entry = inv("opening", initial(damage, [(5, 1500, "")]))
		assert damage_entry["value"] == 7500
		damage_data = writeoff(damage)
		damage_result = inv("writeoff", damage_data)
		assert _bin(damage, STORES[0]) == (4, 6000) and damage_result["value"] == 1500
		assert account_net(damage_result["documents"][0], adjust) == 1500
		assert inv("writeoff", damage_data) == damage_result
		inv("writeoff", {**damage_data, "qty": 2}, code=409)
		print("PASS 11 write-off valuation and P&L", flush=True)

		purchase(race, 1, 1500)
		results = _parallel((owner, cashier), origin, (("inventory.writeoff", writeoff(race)), ("cashier.sale", basket(race))))
		assert sorted(status for status, _ in results) == [200, 409] and _bin(race, STORES[0]) == (0, 0)
		inbound_payload = {"company": COMPANY, "supplier": supplier, "store": stores[0], "receipt": "",
			"version": "", "date": date, "delivery_note": "", "action": "receive", "bill": None, "payment": None,
			"items": [{"sku": inbound, "qty": 2, "price": 1700}], "key": _key()}
		purchase(inbound, 1, 1500, add_days(date, -1))
		results = _parallel((owner, second), origin, (("inventory.writeoff", writeoff(inbound)),
			("purchases.save_receipt", inbound_payload)))
		assert [status for status, _ in results] == [200, 200] and _bin(inbound, STORES[0]) == (2, 3400)
		purchase(transfer_sku, 1, 1500, add_days(date, -1))
		move = {"source": stores[0], "target": stores[1],
			"items": [{"sku": transfer_sku, "qty": 1}], "key": _key()}
		results = _parallel((owner, second), origin, (("inventory.writeoff", writeoff(transfer_sku)),
			("stores.transfer", move)))
		assert sorted(status for status, _ in results) == [200, 409] and _bin(transfer_sku, STORES[0]) == (0, 0)
		receipt = purchase(supplier_return, 2, 1500, add_days(date, -1))
		original_row = frappe.db.get_value("Purchase Receipt Item", {"parent": receipt}, "name")
		return_payload = {"company": COMPANY, "receipt": receipt, "items": [{"row": original_row, "qty": 1}],
			"reason": "Учебный возврат", "date": date, "key": _key()}
		results = _parallel((owner, second), origin, (("inventory.writeoff", writeoff(supplier_return)),
			("purchases.return_goods", return_payload)))
		assert [status for status, _ in results] == [200, 200] and _bin(supplier_return, STORES[0]) == (0, 0), results
		print("PASS 12 simultaneous issue with sales, purchases, transfers and supplier returns", flush=True)

		purchase(old, 5, 1500, add_days(date, -110))
		purchase(old, 3, 1700, add_days(date, -20))
		sale(old, 2)
		report = view("ageing", {"store": stores[0], "query": old, "page": 1})["rows"][0]
		assert report["bands"]["91–180"] == {"qty": 3, "value": 4500}, report
		assert report["bands"]["0–30"] == {"qty": 3, "value": 5100}
		assert view("ageing", {"store": stores[0], "query": start, "page": 1})["rows"][0]["system_days"] == [0, 0]
		transfer(old, 1)
		moved = view("ageing", {"store": stores[1], "query": old, "page": 1})["rows"][0]
		assert moved["bands"]["unknown"] == {"qty": 1, "value": 1500} or moved["bands"]["91–180"]["qty"] == 1
		print("PASS 15 age bands, partial sale, unknown age and transfer", flush=True)

		for sku in (zero, start):
			_rpc(owner, origin, "inventory_views.set_minimum", {"company": COMPANY, "store": stores[1],
				"sku": sku, "minimum": 3})
		assert balances(zero, stores[1], "low")["rows"][0]["actual_qty"] == 0
		assert balances(start, stores[1], "low")["rows"][0]["minimum"] == 3
		assert not balances(start, stores[0], "low")["rows"]
		assert not balances(missing, stores[1], "low")["rows"]
		print("PASS 16 zero stock, threshold and unset threshold", flush=True)

		barcode = "000" + str(int(tag, 16))
		_rpc(owner, origin, "catalog.barcodes", {"sku": zero, "codes": [barcode]})
		doc = count([damage])
		change(doc, scan=barcode)
		change(doc, scan=barcode, revision=2)
		change(doc, scan="000unknown", revision=3, code=400)
		found = _rpc(owner, origin, "inventory.count_detail", query={"company": COMPANY, "count": doc})["rows"]
		assert found[zero]["actual"] == 2 and found[damage]["actual"] is None
		change(doc, {zero: row(0)}, revision=3)
		print("PASS 17 barcode leading zero, scan twice, unknown, manual zero", flush=True)

		transfer(start)
		history = view("movements", {"store": "", "query": start, "page": 1})["rows"]
		assert {"Начальный остаток", "Перемещение"} <= {row["kind"] for row in history}
		for sku, expected in ((stale, {"Продажа", "Возврат покупателя"}),
			(old, {"Поступление от поставщика", "Перемещение"}), (damage, {"Списание"}),
			(lack, {"Инвентаризация · недостача"}), (extra, {"Оприходование излишка"}),
			(supplier_return, {"Возврат поставщику"})):
			assert expected <= {row["kind"] for row in view("movements", {"store": "", "query": sku, "page": 1})["rows"]}
		print("PASS 02 native stock history", flush=True)

		for method, payload in (("opening", open_payload), ("confirm", confirm_replay[1]), ("writeoff", damage_data)):
			response = cashier.post(origin + "/api/method/retail_management.inventory." + method,
				json=payload, timeout=20)
			assert response.status_code == 403 and "Traceback" not in response.text
			assert not {"rows", "cost", "documents"} & response.json().keys()
		for target in ("/retail-inventory", "/api/resource/Stock%20Entry", "/api/resource/Retail%20Inventory%20Count",
			"/api/method/frappe.desk.query_report.run?report_name=Stock%20Ledger",
			"/api/method/frappe.desk.reportview.export_query?doctype=Bin",
			"/printview?doctype=Stock%20Entry&name=" + damage_result["documents"][0]):
			assert cashier.get(origin + target, timeout=20).status_code == 403
		_rpc(cashier, origin, "cashier.lookup", query={"query": damage, "store": stores[1]}, code=400)
		assert _rpc(cashier, origin, "cashier.lookup", query={"query": damage})["available"] == 4
		print("PASS 18 cashier API, REST, reports, export, print and safe stock", flush=True)

		if replay_path:
			replay = [["inventory.opening", open_payload, opened], confirm_replay,
				["inventory.writeoff", damage_data, damage_result]]
			Path(replay_path).write_text(json.dumps(replay), encoding="utf-8")
		print("PASS 13 replay before restart; run verify_restart separately", flush=True)
		_rollback(owner, origin, initial(missing, [(2, 1500, "")]), document_counts)
		print("PASS 14 post-ledger failure rollback", flush=True)


def _rollback(owner, origin, data, document_counts):
	frappe.db.rollback()
	prior = document_counts()
	frappe.set_user(frappe.db.get_value("User", {"email": OWNER}, "name"))
	frappe.local.form_dict = frappe._dict(data)
	try:
		with patch("retail_management.inventory._remember", side_effect=RuntimeError("synthetic ledger fault")):
			result = inventory.opening(**data)
			assert result["error"]["code"] == "operation_failed"
	finally:
		frappe.set_user("Administrator")
		frappe.local.form_dict = frappe._dict()
	assert document_counts() == prior and _bin(data["sku"], STORES[0]) == (0, 0)
	assert _rpc(owner, origin, "inventory.opening", data)["value"] == 3000


def verify_restart(replay_path):
	require_demo()
	assert str(replay_path).startswith("/tmp/stage08-")
	with accounts() as passwords, _session() as client:
		origin = "http://127.0.0.1:8308"
		_cookie(client, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		before = frappe.db.count("Stock Ledger Entry")
		for method, data, expected in json.loads(Path(replay_path).read_text(encoding="utf-8")):
			assert _rpc(client, origin, method, data) == expected
		frappe.db.rollback()
		assert frappe.db.count("Stock Ledger Entry") == before
		print("PASS 13 identical stock documents after server restart")
