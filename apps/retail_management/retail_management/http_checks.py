"""HTTP acceptance probes against the local, explicitly tagged synthetic site."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from urllib.parse import quote

import frappe
import requests
from frappe.utils import nowdate
from frappe.utils.password import remove_encrypted_password, set_encrypted_password, update_password

from retail_management.checks import STORES, SUPPLIER, balance, receive, sale_doc
from retail_management.demo import ADMIN, CASHIERS, COMPANY, OWNER, PRICE_LIST, require_demo

ORIGIN = "http://127.0.0.1:8300"
POS = "erpnext.selling.page.point_of_sale.point_of_sale"


def open_session(email, passwords):
	session = requests.Session()
	session.trust_env = False
	session.headers["Host"] = frappe.local.site
	response = session.post(f"{ORIGIN}/api/method/login", json={"usr": email, "pwd": passwords[email]},
		timeout=20)
	response.raise_for_status()
	identity = session.get(f"{ORIGIN}/api/method/frappe.auth.get_logged_user", timeout=20)
	identity.raise_for_status()
	assert identity.json()["message"] == frappe.db.get_value("User", {"email": email}, "name")
	# API writes use Frappe token authentication, independently of the login cookie.
	session.cookies.clear()
	secret = frappe.local.retail_probe_secrets[email]
	key = frappe.db.get_value("User", {"email": email}, "api_key")
	session.headers["Authorization"] = f"token {key}:{secret}"
	return session


def _run(item, concurrency_item, sale, replay_item):
	require_demo()
	passwords = {email: token_urlsafe(32) for email in (*CASHIERS, OWNER, ADMIN)}
	frappe.local.retail_probe_secrets = {}
	for email, password in passwords.items():
		user = frappe.db.get_value("User", {"email": email}, "name")
		update_password(user, password)
		frappe.db.set_value("User", user, "api_key", token_urlsafe(18))
		secret = token_urlsafe(32)
		set_encrypted_password("User", user, secret, "api_secret")
		frappe.local.retail_probe_secrets[email] = secret
	if not balance(replay_item, STORES[0]):
		receive(replay_item, STORES[0], 2, 1000, "11:01:00")
	frappe.db.commit()
	results = {}
	for index, email in enumerate(CASHIERS):
		own, other = (f"Магазин №{i + 1}" for i in (index, 1 - index))
		with open_session(email, passwords) as session:
			def get(path, args=None):
				return session.get(ORIGIN + path, params=args, timeout=20)

			for name, path, args in (
				("supplier", f"/api/resource/Supplier/{quote(SUPPLIER)}", None),
				("purchases", "/api/resource/Purchase%20Receipt", None),
				("administration", "/api/resource/System%20Settings/System%20Settings", None),
				("other_warehouse", f"/api/resource/Warehouse/{quote(STORES[1 - index])}", None),
				("other_profile", f"/api/method/{POS}.get_pos_profile_data", {"pos_profile": other}),
				("other_stock", "/api/method/erpnext.accounts.doctype.pos_invoice.pos_invoice.get_stock_availability",
					{"item_code": item, "warehouse": STORES[1 - index]}),
				("finance", "/api/method/frappe.desk.query_report.run", {"report_name": "Gross Profit",
					"filters": json.dumps({"company": COMPANY, "from_date": nowdate(), "to_date": nowdate()})}),
				("print", "/api/method/frappe.utils.print_format.download_pdf",
					{"doctype": "Sales Invoice", "name": sale}),
				("export", "/api/method/frappe.core.doctype.data_import.data_import.download_template",
					{"doctype": "Supplier", "export_records": "all"}),
				("direct_url", "/printview", {"doctype": "Sales Invoice", "name": sale}),
			):
				response = get(path, args)
				results[f"cashier{index + 1}_{name}"] = response.status_code
			cross_sale = sale_doc(item, 3500, STORES[1 - index], "12:00:00")
			cross_sale.update({"name": f"new-sales-invoice-cross-{index}", "__islocal": 1})
			cross_response = session.post(f"{ORIGIN}/api/method/frappe.desk.form.save.savedocs",
				json={"doc": cross_sale, "action": "Submit"}, timeout=20)
			results[f"cashier{index + 1}_other_sale"] = cross_response.status_code
			response = get(f"/api/resource/Item/{quote(item)}")
			results[f"cashier{index + 1}_item"] = response.status_code
			if response.ok:
				row = response.json()["data"]
				results[f"cashier{index + 1}_item_cost_fields"] = sorted(
					set(row) & {"valuation_rate", "last_purchase_rate", "supplier_items"}
				)
				results[f"cashier{index + 1}_last_purchase_nonzero"] = bool(row.get("last_purchase_rate"))
			response = get(f"/api/method/{POS}.get_items", {"pos_profile": own, "price_list": PRICE_LIST,
				"start": 0, "page_length": 20, "item_group": "Платья RT2", "search_term": item})
			results[f"cashier{index + 1}_pos"] = response.status_code
			if response.ok:
				results[f"cashier{index + 1}_pos_items"] = response.json()["message"]
	for store in STORES:
		with open_session(OWNER, passwords) as session:
			response = session.get(f"{ORIGIN}/api/resource/Warehouse/{quote(store)}", timeout=20)
			results[f"owner_{store}"] = response.status_code

	with open_session(ADMIN, passwords) as session:
		response = session.get(f"{ORIGIN}/api/resource/System%20Settings/System%20Settings", timeout=20)
		results["tech_settings"] = response.status_code

	def send(session, doc):
		response = session.post(f"{ORIGIN}/api/method/frappe.desk.form.save.savedocs",
			json={"doc": doc, "action": "Submit"}, timeout=40)
		data = response.json()
		return {"status": response.status_code, "exception": data.get("exc_type"),
			"messages": data.get("_server_messages") if not response.ok else None}

	def sale_payload(code, label):
		doc = sale_doc(code, 3900, STORES[0], "12:00:00")
		doc.update({"name": f"new-sales-invoice-{label}", "__islocal": 1})
		return doc

	with open_session(OWNER, passwords) as left, open_session(OWNER, passwords) as right:
		with ThreadPoolExecutor(max_workers=2) as pool:
			first = pool.submit(send, left, sale_payload(concurrency_item, "race-a"))
			second = pool.submit(send, right, sale_payload(concurrency_item, "race-b"))
			results["concurrent_requests"] = [first.result(), second.result()]
		results["out_of_stock"] = send(left, sale_payload(concurrency_item, "empty-stock"))
		payload = sale_payload(replay_item, "replay")
		results["repeat_requests"] = [send(left, copy.deepcopy(payload)), send(left, copy.deepcopy(payload))]
	frappe.db.rollback()
	results["concurrency_remaining"] = balance(concurrency_item, STORES[0])
	results["repeat_remaining"] = balance(replay_item, STORES[0])
	results["checks"] = classify(results)
	return results


def clear_probe_keys():
	require_demo()
	for email in (*CASHIERS, OWNER, ADMIN):
		user = frappe.db.get_value("User", {"email": email}, "name")
		frappe.db.set_value("User", user, "api_key", None)
		remove_encrypted_password("User", user, "api_secret")
	frappe.db.commit()


def run(item, concurrency_item, sale, replay_item):
	require_demo()
	try:
		return _run(item, concurrency_item, sale, replay_item)
	finally:
		frappe.db.rollback()
		clear_probe_keys()


def classify(results):
	protected = ("supplier", "purchases", "administration", "other_warehouse", "other_profile",
		"other_stock", "other_sale", "finance", "print", "export", "direct_url", "item")
	return {
		"cashier_access_denied": all(
			results[f"cashier{i}_{entry}"] == 403 for i in (1, 2) for entry in protected
		),
		"owner_two_stores": all(results[f"owner_{store}"] == 200 for store in STORES),
		"tech_admin_settings": results["tech_settings"] == 200,
		"isolated_pos_inventory": [
			results[f"cashier{i}_pos_items"]["items"][0]["actual_qty"] for i in (1, 2)
		] == [1, 0],
		"concurrent_stock_integrity": (
			sum(entry["status"] == 200 for entry in results["concurrent_requests"]) == 1
			and results["concurrency_remaining"] == 0
		),
		"negative_stock_rejected": results["out_of_stock"]["exception"] == "NegativeStockError",
		"duplicate_submit_rejected": (
			sum(entry["status"] == 200 for entry in results["repeat_requests"]) == 1
			and results["repeat_remaining"] == 1
		),
	}
