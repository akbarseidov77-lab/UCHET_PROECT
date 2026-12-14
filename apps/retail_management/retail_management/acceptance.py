"""Run with bench execute on the synthetic site. Tests use real HTTP cashier identities."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from secrets import token_urlsafe
from threading import Barrier
from unittest.mock import patch
from urllib.parse import quote

import frappe
import requests
from frappe.utils.password import set_encrypted_password, update_password

from retail_management import cashier
from retail_management.checks import STORES, account_net, balance, movement, receive, run as fifo
from retail_management.demo import ADMIN, CASHIERS, MODES, OWNER, PRICE_LIST, ensure, require_demo
from retail_management.http_checks import ORIGIN, clear_probe_keys, open_session

API = "/api/method/retail_management.cashier."


@contextmanager
def accounts():
	require_demo()
	passwords = {email: token_urlsafe(26) for email in (*CASHIERS, OWNER, ADMIN)}
	frappe.local.retail_probe_secrets = {}
	try:
		for email, password in passwords.items():
			user = frappe.db.get_value("User", {"email": email}, "name")
			update_password(user, password)
			frappe.db.set_value("User", user, "api_key", token_urlsafe(18))
			secret = token_urlsafe(32)
			set_encrypted_password("User", user, secret, "api_secret")
			frappe.local.retail_probe_secrets[email] = secret
		frappe.db.commit()
		yield passwords
	finally:
		frappe.db.rollback()
		clear_probe_keys()


def api(session, method, *, data=None, query=None, status=200):
	url = ORIGIN + API + method
	if data is not None:
		result = session.post(url, json=data, timeout=35)
	else:
		result = session.get(url, params=query, timeout=35)
	assert result.status_code == status, (method, result.status_code, result.json().get("message"))
	body = result.json()
	assert not {"exception", "exc", "_server_messages"} & body.keys(), (method, body.keys())
	return body["message"]


def basket(sku):
	return {"key": token_urlsafe(24), "items": [{"sku": sku, "qty": 1}], "payment": MODES[0]}


def approved(session, origin, payload):
	reply = session.post(origin + API + "quote", json=payload, timeout=35)
	assert reply.ok, (reply.status_code, reply.json().get("message"))
	quote = reply.json()["message"]
	return {**payload, "quote": quote["quote"], "received": quote["total"] if quote["cash"] else None}


def parallel(sessions, requests_):
	prepared = [data if "quote" in data else approved(session, ORIGIN, data)
		for session, data in zip(sessions, requests_, strict=True)]
	barrier = Barrier(len(sessions))

	def submit(session, data):
		barrier.wait(timeout=10)
		response = session.post(ORIGIN + API + "sale", json=data, timeout=35)
		return response.status_code, response.json()["message"]

	with ThreadPoolExecutor(max_workers=len(sessions)) as pool:
		return list(pool.map(submit, sessions, prepared))


def ledger(invoice, sku, qty=-1, total=3900):
	frappe.db.rollback()
	doc = frappe.get_doc("Sales Invoice", invoice)
	rows = frappe.get_all("Stock Ledger Entry", filters={"voucher_no": invoice, "is_cancelled": 0},
		fields=["item_code", "actual_qty"])
	assert [(row.item_code, row.actual_qty) for row in rows] == [(sku, qty)]
	assert doc.docstatus == 1 and -account_net(invoice, doc.items[0].income_account) == total
	assert account_net(invoice, doc.items[0].expense_account) == 1000
	assert frappe.db.count("Retail Sale Request", {"invoice": invoice}) == 1
	return doc


def _prepare():
	result = fifo()
	model = result["item"].rsplit("-", 2)[0].rsplit("-", 1)[0]
	skus = dict(zip(
		("repeat", "last", "same", "many", "two", "fault", "lost"),
		(model + ending for ending in ("-1-S-R", "-1-M-R", "-1-S-B", "-2-S-R", "-2-M-R", "-2-S-B", "-0-M-R")),
		strict=True,
	))
	for index, (key, sku) in enumerate(skus.items(), 1):
		assert frappe.db.exists("Item", sku), sku
		ensure("Item Price", {"item_code": sku, "price_list": PRICE_LIST}, price_list_rate=3900)
		qty = {"repeat": 5, "many": 4, "two": 1}.get(key, 2)
		if key in ("last", "lost"):
			qty = 1
		if not balance(sku, STORES[0]):
			receive(sku, STORES[0], qty, 1000, f"11:01:{index:02d}")
		if key == "two":
			receive(sku, STORES[1], 1, 1000, "11:01:00")
	privacy = frappe.get_doc({"doctype": "File", "file_name": f"{model}-private.txt", "is_private": 1,
		"content": f"Stage 2.1 isolated file {model}"}).insert()
	frappe.db.commit()
	return result, skus, privacy.file_url


def _confidentiality(left, right, owner, admin, result, private_file):
	item = quote(result["item"])
	sale = quote(result["first_sale"])
	pos = "erpnext.selling.page.point_of_sale.point_of_sale"
	targets = (
		(f"/app/item/{item}", None), (f"/api/resource/Item/{item}", None),
		("/api/v2/document/Item", None), ("/api/resource/Item%20Price", None),
		("/api/resource/Supplier", None), ("/api/resource/Purchase%20Receipt", None),
		("/api/resource/GL%20Entry", None), ("/api/resource/Stock%20Ledger%20Entry", None),
		(f"/api/resource/Sales%20Invoice/{sale}", None),
		("/api/method/frappe.client.get", {"doctype": "Item", "name": result["item"]}),
		("/api/method/frappe.client.get_list", {"doctype": "Item"}),
		("/api/method/frappe.desk.search.search_link", {"doctype": "Item", "txt": "RT2"}),
		("/api/method/frappe.desk.query_report.run", {"report_name": "Gross Profit"}),
		("/api/method/frappe.core.doctype.data_import.data_import.download_template", {"doctype": "Supplier"}),
		("/api/method/frappe.utils.print_format.download_pdf", {"doctype": "Sales Invoice", "name": result["first_sale"]}),
		("/printview", {"doctype": "Sales Invoice", "name": result["first_sale"]}), (private_file, None),
		("/api/resource/System%20Settings/System%20Settings", None),
		(f"/api/method/{pos}.get_items", {"pos_profile": "Магазин №2"}),
		("/api/method/erpnext.accounts.doctype.pos_invoice.pos_invoice.get_stock_availability",
			{"item_code": result["item"], "warehouse": STORES[1]}),
	)
	for client in (left, right):
		for path, params in targets:
			response = client.get(ORIGIN + path, params=params, timeout=20, allow_redirects=False)
			assert response.status_code == 403, (path, response.status_code)
			assert "last_purchase_rate" not in response.text and "traceback" not in response.text.lower(), path
		for path in ("/api/method/upload_file", "/api/method/frappe.client.delete",
			"/api/method/frappe.client.cancel", "/api/method/frappe.desk.form.save.savedocs",
			"/api/method/erpnext.accounts.doctype.sales_invoice.mapper.make_sales_return"):
			assert client.post(ORIGIN + path, json={"name": result["first_sale"]}, timeout=20).status_code == 403, path
	assert owner.get(f"{ORIGIN}/api/resource/Item/{item}", timeout=20).ok
	assert owner.get(f"{ORIGIN}/api/resource/Sales%20Invoice/{sale}", timeout=20).ok
	assert all(owner.get(f"{ORIGIN}/api/resource/Warehouse/{quote(store)}", timeout=20).ok for store in STORES)
	assert admin.get(f"{ORIGIN}/api/resource/System%20Settings/System%20Settings", timeout=20).ok
	public = requests.get(ORIGIN + quote(result["photo"]), headers={"Host": frappe.local.site}, timeout=20)
	assert public.ok and public.content.startswith(b"\x89PNG")
	assert set(api(left, "lookup", query={"query": result["item"]})) == {
		"sku", "name", "photo", "size", "color", "price", "currency", "available",
	}


def _error_rollback(payload):
	"""Inject an exception at audit insert, after ERPNext has posted stock and accounting."""
	frappe.db.rollback()
	invoice_names = []
	get_doc = frappe.get_doc

	def fail_on_record(*args, **kwargs):
		if args and isinstance(args[0], dict) and args[0].get("doctype") == cashier.REQUEST:
			name = args[0]["invoice"]
			assert movement(name) and frappe.db.exists("GL Entry", {"voucher_no": name})
			invoice_names.append(name)
			raise RuntimeError("Stage 2.1 synthetic rollback probe")
		return get_doc(*args, **kwargs)

	frappe.set_user(frappe.db.get_value("User", {"email": CASHIERS[0]}, "name"))
	try:
		with patch.object(frappe, "get_doc", side_effect=fail_on_record):
			response = cashier.sale(**payload)
	finally:
		frappe.set_user("Administrator")
	assert response == {"error": {"code": "operation_failed",
		"message": "Операция не выполнена. Обратитесь к администратору."}}, response
	assert len(invoice_names) == 1
	name = invoice_names[0]
	assert not frappe.db.exists("Sales Invoice", name)
	assert not frappe.db.exists("Stock Ledger Entry", {"voucher_no": name})
	assert not frappe.db.exists("GL Entry", {"voucher_no": name})
	assert not frappe.db.exists(cashier.REQUEST, {"invoice": name})
	assert balance(payload["items"][0]["sku"], STORES[0]) == 2


def run():
	result, sku, private_file = _prepare()
	with accounts() as passwords:
		clients = [open_session(email, passwords) for email in (CASHIERS[0], CASHIERS[1], OWNER, ADMIN, CASHIERS[0], CASHIERS[0])]
		try:
			return _exercise(result, sku, private_file, clients)
		finally:
			for client in clients:
				client.close()


def _exercise(result, sku, private_file, clients):
	left, right, owner, admin, peer, third = clients
	_confidentiality(left, right, owner, admin, result, private_file)
	for client in (left, right):
		assert api(client, "open_shift", data={"opening": 0})["shift"]
	baseline = [sum(row["total"] for row in api(client, "sales")) for client in (left, right)]
	payload = basket(sku["repeat"])
	view = api(left, "lookup", query={"query": sku["repeat"]})
	assert view["available"] == 5 and view["price"] == 3900 and view["size"] and view["color"]
	assert api(left, "lookup", query={"query": frappe.db.get_value("Item Barcode", {"parent": sku["repeat"]}, "barcode")}) == view
	for field in ("company", "warehouse", "pos_profile", "cost_center", "rate", "discount_amount",
		"owner", "account", "is_return"):
		assert api(left, "sale", data={**payload, field: "tampered"}, status=400)["error"]["code"] == "invalid_fields"
	assert api(left, "sale", data={**payload, "items": [{"sku": sku["repeat"], "qty": 1, "rate": 1}]},
		status=400)["error"]["code"] == "invalid_items"
	assert api(left, "quote", data={**payload, "payment": "Разрешение отсутствует"}, status=400)["error"]["code"] == "invalid_payment"
	assert api(left, "lookup", query={"query": sku["repeat"]})["available"] == 5
	assert api(left, "sale", data=payload, status=409)["error"]["code"] == "quote_required"
	payload = approved(left, ORIGIN, payload)
	first = api(left, "sale", data=payload)
	assert api(left, "sale", data=payload) == first
	assert api(left, "sale", data={**payload, "items": [{"sku": sku["repeat"], "qty": 2}]},
		status=409)["error"]["code"] == "key_conflict"
	assert api(right, "sale", data=payload, status=409)["error"]["code"] in ("quote_required", "insufficient_stock")
	invoice = ledger(first["sale"], sku["repeat"])
	assert balance(sku["repeat"], STORES[0]) == 4
	assert frappe.db.count("Sales Invoice Item", {"item_code": sku["repeat"], "docstatus": 1}) == 1
	assert invoice.owner == frappe.db.get_value("User", {"email": CASHIERS[0]}, "name")
	assert invoice.items[0].warehouse == invoice.cost_center == STORES[0]
	assert api(left, "lookup", query={"query": sku["repeat"]})["available"] == 4

	last = parallel((left, peer), [basket(sku["last"]), basket(sku["last"])])
	assert sorted(status for status, _ in last) == [200, 409], last
	assert next(body for status, body in last if status == 409)["error"]["code"] == "insufficient_stock"
	ledger(next(body["sale"] for status, body in last if status == 200), sku["last"])
	assert balance(sku["last"], STORES[0]) == 0

	same_request = approved(left, ORIGIN, basket(sku["same"]))
	same = parallel((left, peer), [same_request, same_request])
	assert same[0] == same[1] and same[0][0] == 200, same
	ledger(same[0][1]["sale"], sku["same"])
	assert balance(sku["same"], STORES[0]) == 1
	assert frappe.db.count("Sales Invoice Item", {"item_code": sku["same"], "docstatus": 1}) == 1

	many = parallel((left, peer, third), [basket(sku["many"]) for _ in range(3)])
	assert all(status == 200 for status, _ in many) and len({body["sale"] for _, body in many}) == 3, many
	for _, body in many:
		ledger(body["sale"], sku["many"])
	assert balance(sku["many"], STORES[0]) == 1

	# The same client key in a different outlet belongs to a different operation.
	two_request = basket(sku["two"])
	two = parallel((left, right), [two_request, two_request])
	assert all(status == 200 for status, _ in two) and two[0][1]["sale"] != two[1][1]["sale"], two
	for index, (_, body) in enumerate(two):
		assert ledger(body["sale"], sku["two"]).items[0].warehouse == STORES[index]
		assert balance(sku["two"], STORES[index]) == 0

	lost = approved(left, ORIGIN, basket(sku["lost"]))
	with left.post(ORIGIN + API + "sale", json=lost, timeout=35, stream=True) as discarded:
		assert discarded.status_code == 200
	lost_replay = api(left, "sale", data=lost)
	ledger(lost_replay["sale"], sku["lost"])
	assert balance(sku["lost"], STORES[0]) == 0

	fault = approved(left, ORIGIN, basket(sku["fault"]))
	_error_rollback(fault)
	ledger(api(left, "sale", data=fault)["sale"], sku["fault"])
	assert balance(sku["fault"], STORES[0]) == 1

	for index, (client, amount) in enumerate(((left, 9 * 3900), (right, 3900))):
		sales = api(client, "sales")
		assert sum(row["total"] for row in sales) - baseline[index] == amount, sales
		assert api(client, "close_shift", data={"counted": {MODES[0]: sum(row["total"] for row in sales)}})["closed"]
		assert api(client, "context")["shift"] is None
	assert first["sale"] not in {row["sale"] for row in sales}
	return {"fifo": result, "restart_request": payload, "restart_sale": first,
		"passed": ["repeat", "last_item", "parallel_repeat", "input_tampering", "confidentiality",
			"cashier_cycle", "FIFO", "two_outlets", "rollback", "enough_stock", "discarded_response"]}


def verify_restart(previous):
	with accounts() as passwords, open_session(CASHIERS[0], passwords) as session:
		request = previous["restart_request"]
		assert api(session, "sale", data=request) == previous["restart_sale"]
		ledger(previous["restart_sale"]["sale"], request["items"][0]["sku"])
		assert balance(request["items"][0]["sku"], STORES[0]) == 4
	return "restart PASS"
