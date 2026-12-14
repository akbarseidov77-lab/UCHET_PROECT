"""HTTP acceptance for the full POS on disposable MariaDB demo sites."""

import json
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter

import frappe

from retail_management.acceptance import _error_rollback, accounts, approved, basket
from retail_management.checks import STORES, SUPPLIER, account_net, receive
from retail_management.demo import CASHIERS, COMPANY, MODES, OWNER, PRICE_LIST, ensure, require_demo
from retail_management.purchase_checks import _bin, _key, _parallel, _variants
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import STORE

ORIGIN = "http://127.0.0.1:8312"


def _raw(client, method, value, code=200):
	reply = client.post(ORIGIN + "/api/method/retail_management.cashier." + method, json=value, timeout=35)
	assert reply.status_code == code, (method, reply.status_code, reply.json().get("message"))
	assert not {"exception", "exc", "_server_messages"} & reply.json().keys()
	return reply.json()["message"]


def _sessions(stack, passwords):
	def login(user, route, title):
		client = stack.enter_context(_session())
		_cookie(client, ORIGIN, user, passwords[user], route, title)
		return client
	owner = login(OWNER, "retail-owner", "Управление магазином")
	left, right, peer = [login(user, "retail-cashier", "Рабочее место кассира")
		for user in (CASHIERS[0], CASHIERS[1], CASHIERS[0])]
	return owner, left, right, peer


def _base(items, payment=MODES[0]):
	return {"key": _key(), "payment": payment, "items": [{"sku": sku, "qty": qty} for sku, qty in items]}


def _price(owner, sku, amount):
	_rpc(owner, ORIGIN, "catalog.prices", {"company": COMPANY, "price_list": PRICE_LIST,
		"skus": [sku], "price": amount})


def _get(client, method, **query):
	return _rpc(client, ORIGIN, "cashier." + method, query=query or None)


def _provision(sku, qty, warehouse=STORES[0], rate=1500, time="06:00:00"):
	frappe.db.rollback()
	ensure("Supplier", {"supplier_name": SUPPLIER}, supplier_type="Company")
	receive(sku, warehouse, qty, rate, time)
	frappe.db.commit()


def _cleanup_shift(client):
	summary = _get(client, "context")
	if summary["shift"]:
		closing = _get(client, "closing_preview")
		_raw(client, "close_shift", {"shift": closing["shift"],
			"counted": {row["name"]: row["expected"] for row in closing["payments"]}})


def run(output=None):
	require_demo()
	with accounts() as passwords, ExitStack() as stack:
		owner, left, right, peer = _sessions(stack, passwords)
		for client in (left, right):
			_cleanup_shift(client)
		right_user = frappe.db.get_value("User", {"email": CASHIERS[1]}, "name")
		second_profile = frappe.db.get_value(STORE, {"warehouse": STORES[1]}, "pos_template")
		if _get(right, "context")["outlet"] != second_profile:
			_rpc(owner, ORIGIN, "staff.move", {"user": right_user, "outlet": second_profile})
			_cookie(right, ORIGIN, CASHIERS[1], passwords[CASHIERS[1]], "retail-cashier", "Рабочее место кассира")
		tag = _key()[:7]
		_, skus = _variants(owner, ORIGIN, "Учебный POS " + tag, ("42", "44", "46", "48", "50", "52"))
		_, extras = _variants(owner, ORIGIN, "Учебная касса " + tag, ("42", "44", "46", "48", "50", "52"), "Бордовый")
		dress, trousers, blouse, race, fifo, settle = skus
		fault, commit_race, perf, _, _, _ = extras
		for sku, price in zip(skus, (3900, 2800, 1900, 3900, 3900, 3900), strict=True):
			_price(owner, sku, price)
		for sku in extras:
			_price(owner, sku, 3900)
		for sku, qty in ((dress, 9), (trousers, 8), (blouse, 8), (race, 1), (settle, 10),
			(fault, 2), (commit_race, 1), (perf, 4)):
			_provision(sku, qty)
		_provision(fifo, 1, rate=1500, time="06:00:00")
		_provision(fifo, 1, rate=1700, time="06:01:00")
		_provision(dress, 3, STORES[1])
		code = "000" + tag
		_rpc(owner, ORIGIN, "catalog.barcodes", {"sku": dress, "codes": [code]})

		_raw(left, "quote", basket(dress), 409)
		start = _raw(left, "open_shift", {"opening": 2000})
		assert _raw(left, "open_shift", {"opening": 2000}) == start
		assert _get(left, "context")["shift"] == start["shift"]
		assert _get(left, "shift_totals")["total"] == 0
		_raw(right, "open_shift", {"opening": 0})
		print("PASS 01 shift, no duplicate, no checkout without shift", flush=True)

		for text in (code, dress):
			assert _get(left, "lookup", query=text)["sku"] == dress
		title = _get(left, "lookup", query=dress)["name"]
		assert dress in {row["sku"] for row in _get(left, "search", query=title, page=1)["rows"]}
		assert dress in {row["sku"] for row in _get(left, "search", query=tag, page=1)["rows"]}
		print("PASS 03 barcode, exact SKU, name and partial name", flush=True)

		multi = _base([(dress, 1), (trousers, 1), (blouse, 1)], MODES[1])
		quote = _raw(left, "quote", multi)
		assert quote["total"] == 8600 and _bin(dress, STORES[0])[0] == 9
		multi = {**multi, "quote": quote["quote"], "received": None}
		sold = _raw(left, "sale", multi)
		assert sold["total"] == 8600 and len(sold["items"]) == 3
		frappe.db.rollback()
		assert frappe.db.count("Stock Ledger Entry", {"voucher_type": "Sales Invoice", "voucher_no": sold["sale"]}) == 3
		assert _bin(dress, STORES[1])[0] == 3
		print("PASS 07 8600 in one invoice; 18 separate warehouses", flush=True)
		# Cash receipt shows the actual tender and change while ERPNext receives only the sale amount.
		payment = approved(left, ORIGIN, basket(dress))
		_raw(left, "sale", {**payment, "received": 3899}, 409)
		cash = _raw(left, "sale", {**payment, "received": 5000})
		assert cash["change"] == 1100 and cash["total"] == 3900
		frappe.db.rollback()
		invoice = frappe.get_doc("Sales Invoice", cash["sale"])
		assert invoice.payments[0].amount == 3900 and -account_net(invoice.name, invoice.items[0].income_account) == 3900
		sbp = _raw(left, "sale", approved(left, ORIGIN, _base([(trousers, 1)], MODES[2])))
		for result in (sold, sbp):
			frappe.db.rollback()
			invoice = frappe.get_doc("Sales Invoice", result["sale"])
			assert account_net(invoice.name, invoice.payments[0].account) == result["total"]
		amounts = {row["name"]: row["sales"] for row in _get(left, "shift_totals")["payments"]}
		assert amounts == dict(zip(MODES, (3900, 8600, 2800), strict=True)), amounts
		print("PASS 08 cash and change; 09 card and SBP ledger", flush=True)

		price_payload = approved(left, ORIGIN, basket(dress))
		_price(owner, dress, 4500)
		error = _raw(left, "sale", price_payload, 409)["error"]
		assert (error["code"], error["previous"]["total"], error["current"]["total"]) == ("price_changed", 3900, 4500)
		raw = {key: price_payload[key] for key in ("key", "items", "payment")}
		assert _raw(left, "sale", raw, 409)["error"]["code"] == "quote_required"
		updated = approved(left, ORIGIN, raw)
		_price(owner, dress, 4600)
		assert _raw(left, "sale", updated, 409)["error"]["current"]["total"] == 4600
		_price(owner, dress, 4500)
		updated = approved(left, ORIGIN, raw)
		with left.post(ORIGIN + "/api/method/retail_management.cashier.sale", json=updated,
			timeout=35, stream=True) as dropped:
			assert dropped.status_code == 200, dropped.text
		_price(owner, dress, 4600)
		result = _raw(left, "status", {"key": updated["key"]})["result"]
		assert result["total"] == 4500 and _raw(left, "sale", updated) == result
		assert _raw(left, "sale", {**updated, "received": 5000}, 409)["error"]["code"] == "key_conflict"
		frappe.db.rollback()
		assert frappe.db.count("Retail Sale Request", {"invoice": result["sale"]}) == 1
		together = approved(left, ORIGIN, basket(dress))
		price_update = {"company": COMPANY, "price_list": PRICE_LIST, "skus": [dress], "price": 4750}
		outcome = _parallel((owner, left), ORIGIN, (("catalog.prices", price_update), ("cashier.sale", together)))
		assert outcome[0][0] == 200 and (outcome[1][0] == 200 and outcome[1][1]["total"] == 4600
			or outcome[1][0] == 409 and outcome[1][1]["error"]["code"] == "price_changed"), outcome
		print("PASS 10 repricing and concurrent price update; 13 replay; 14 dropped HTTP result after repricing", flush=True)

		too_many = _base([(dress, 999), (blouse, 1)])
		assert _raw(left, "quote", too_many, 409)["error"]["code"] == "insufficient_stock"
		assert _bin(blouse, STORES[0])[0] == 7

		# Give another employee a distinct personal profile on the same warehouse.
		frappe.db.rollback()
		primary_profile = frappe.db.get_value(STORE, {"warehouse": STORES[0]}, "pos_template")
		_cleanup_shift(right)
		_rpc(owner, ORIGIN, "staff.move", {"user": right_user, "outlet": primary_profile})
		_cookie(right, ORIGIN, CASHIERS[1], passwords[CASHIERS[1]], "retail-cashier", "Рабочее место кассира")
		right_shift = _raw(right, "open_shift", {"opening": 0})
		assert right_shift != start
		a, b = [approved(client, ORIGIN, basket(race)) for client in (left, right)]
		parallel = _parallel((left, right), ORIGIN, (("cashier.sale", a), ("cashier.sale", b)))
		assert sorted(status for status, _ in parallel) == [200, 409], parallel
		assert _bin(race, STORES[0])[0] == 0
		tampered = _get(right, "history", shift=right_shift["shift"], page=1)["rows"]
		assert all(row["sale"] != result["sale"] for row in tampered)
		print("PASS 11 insufficiency; 12 and 17 separate cashiers competing on last unit", flush=True)

		case = approved(left, ORIGIN, basket(fault))
		_error_rollback(case)
		assert _raw(left, "status", {"key": case["key"]})["state"] == "unknown"
		assert _raw(left, "sale", case)["total"] == 3900
		print("PASS 15 rollback after both native ledgers", flush=True)

		first = _raw(left, "sale", approved(left, ORIGIN, basket(fifo)))
		_price(owner, fifo, 3500)
		second = _raw(left, "sale", approved(left, ORIGIN, basket(fifo)))
		frappe.db.rollback()
		assert first["total"] + second["total"] == 7400
		assert sum(account_net(doc.name, doc.items[0].expense_account)
			for doc in (frappe.get_doc("Sales Invoice", item["sale"]) for item in (first, second))) == 3200
		assert _bin(fifo, STORES[0]) == (0, 0)
		print("PASS 16 FIFO 7400/3200/4200", flush=True)

		history = _get(left, "history", shift=start["shift"], page=1)
		assert any(row["sale"] == result["sale"] for row in history["rows"])
		receipt = _get(left, "receipt", sale=result["sale"])
		assert all("valuation_rate" not in item and "cost" not in item for item in receipt["items"])
		_rpc(right, ORIGIN, "cashier.receipt", query={"sale": result["sale"]}, code=403)
		for path in ("/printview?doctype=Sales%20Invoice&name=" + result["sale"], "/api/resource/GL%20Entry",
			"/api/resource/Supplier", "/retail-inventory"):
			assert left.get(ORIGIN + path, timeout=20).status_code == 403
		for field in ("rate", "warehouse", "company", "user", "cost_center"):
			_raw(left, "sale", {**updated, field: 1}, 400)
		assert owner.get(ORIGIN + "/api/resource/Sales%20Invoice/" + result["sale"], timeout=20).ok
		print("PASS 21 and 22 own receipt, tampering, print and restricted API; 24 owner sees live invoice", flush=True)

		_cleanup_shift(right)
		special = _raw(right, "open_shift", {"opening": 2000})
		_price(owner, settle, 1500)
		sale = _raw(right, "sale", approved(right, ORIGIN, _base([(settle, 10)])))
		assert sale["total"] == 15000
		preview = _get(right, "closing_preview")
		assert preview["payments"] == [{"name": MODES[0], "expected": 17000, "opening": 2000,
			"sales": 15000, "refunds": 0, "exchange_receipts": 0, "net": 15000, "cash": True}], preview
		close = {"shift": special["shift"], "counted": {MODES[0]: 16800}}
		assert _raw(right, "close_shift", close) == _raw(right, "close_shift", close)
		frappe.db.rollback()
		closing = frappe.db.get_value("POS Opening Entry", special["shift"], "pos_closing_entry")
		doc = frappe.get_doc("POS Closing Entry", closing)
		assert doc.grand_total == 15000 and doc.payment_reconciliation[0].difference == -200
		assert _get(right, "history", shift=special["shift"], page=1)["rows"][0]["sale"] == sale["sale"]
		print("PASS 19 cash expected 17000, counted 16800 and reconciliation -200", flush=True)

		pending = approved(left, ORIGIN, basket(commit_race))
		before = _get(left, "closing_preview")
		modes = {row["name"]: row["expected"] for row in before["payments"]}
		outcomes = _parallel((left, peer), ORIGIN, (("cashier.sale", pending),
			("cashier.close_shift", {"shift": before["shift"], "counted": modes})))
		assert outcomes[1][0] == 200 and outcomes[0][0] in (200, 409), outcomes
		frappe.db.rollback()
		if outcomes[0][0] == 200:
			assert frappe.db.get_value("Sales Invoice", outcomes[0][1]["sale"], "pos_closing_entry")
		else:
			assert _bin(commit_race, STORES[0]) == (1, 1500)
		print("PASS 20 sale and close serialized", flush=True)
		# Leave a shift open so the independent process restart can verify both shift and sale.
		resume = _raw(left, "open_shift", {"opening": 0})
		if output:
			path = Path(output)
			assert str(path.resolve()).startswith("/tmp/stage10-")
			path.write_text(json.dumps({"payload": updated, "result": result, "shift": resume["shift"]}),
				encoding="utf-8")


def restart(path):
	require_demo()
	assert str(Path(path).resolve()).startswith("/tmp/stage10-")
	data = json.loads(Path(path).read_text(encoding="utf-8"))
	with accounts() as passwords, _session() as client:
		_cookie(client, ORIGIN, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		assert _get(client, "context")["shift"] == data["shift"]
		assert _raw(client, "sale", data["payload"]) == data["result"]
		print("PASS 02 and 13 recovered shift and identical sale after restart")


def performance(count=5000):
	require_demo()
	assert count == 5000
	tag = "POS-PERF-" + _key()[:7]
	with accounts() as passwords, ExitStack() as stack:
		owner, left, right, peer = _sessions(stack, passwords)
		template, skus = _variants(owner, ORIGIN, "Стенд замеров " + tag, ("42", "44", "46"))
		fields = ["name", "item_code", "item_name", "item_group", "stock_uom", "variant_of",
			"is_sales_item", "is_stock_item", "disabled", "has_variants", "docstatus"]
		uom = frappe.db.get_value("Item", skus[0], "stock_uom")
		names = [f"{tag}-{i:05}" for i in range(count)]
		frappe.db.bulk_insert("Item", fields,
			((name, name, f"Учебный товар {tag} {i:05}", "Платья", uom, template, 1, 1, 0, 0, 0)
				for i, name in enumerate(names)), chunk_size=500)
		frappe.db.bulk_insert("Item Price", ["name", "item_code", "price_list", "price_list_rate", "uom",
			"currency", "selling", "docstatus"], ((name, name, PRICE_LIST, 1900, uom, "RUB", 1, 0) for name in names),
			chunk_size=500)
		frappe.db.commit()
		for sku in skus:
			_price(owner, sku, 3900)
			_provision(sku, 3)
			_provision(sku, 2, STORES[1])
		for client in (left, right, peer):
			_raw(client, "open_shift", {"opening": 0})
		start = perf_counter()
		for page in (1, 2, 3, 4, 5):
			assert len(_get(left, "search", query=tag, page=page)["rows"]) == 20
		search_ms = (perf_counter() - start) * 200
		start = perf_counter()
		for sku in skus:
			_get(left, "lookup", query=sku)
		lookup_ms = (perf_counter() - start) * 1000 / len(skus)
		a, b, c = [approved(client, ORIGIN, basket(sku))
			for client, sku in zip((left, right, peer), skus, strict=True)]
		start = perf_counter()
		_raw(left, "sale", a)
		sale_ms = (perf_counter() - start) * 1000
		start = perf_counter()
		result = _parallel((left, right, peer), ORIGIN, (("cashier.sale", approved(left, ORIGIN, basket(skus[0]))),
			("cashier.sale", b), ("cashier.sale", c)))
		parallel_ms = (perf_counter() - start) * 1000
		assert all(code == 200 for code, _ in result), result
		print("PASS 28", {"catalog": count, "search_mean_ms": round(search_ms), "lookup_mean_ms": round(lookup_ms),
			"single_checkout_ms": round(sale_ms), "three_checkouts_wall_ms": round(parallel_ms)})
