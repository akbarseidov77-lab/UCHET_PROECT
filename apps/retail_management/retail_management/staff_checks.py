"""Synthetic HTTP acceptance. Invoke only with bench execute on a demo site."""

import re
from contextlib import ExitStack
from secrets import token_urlsafe
from urllib.parse import quote

import frappe
import requests
from frappe.utils import add_to_date, now_datetime
from frappe.utils.password import set_encrypted_password

from retail_management.acceptance import accounts, approved, basket
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.checks import STORES, balance, receive, run as fifo
from retail_management.demo import ADMIN, MODES, OWNER, PRICE_LIST, ensure, require_demo
from retail_management.localization import OWNER_ROLE

OUTLETS = ("Магазин №1", "Магазин №2")


def _origin(port):
	assert type(port) is int and port in (8300, 8302)
	return f"http://127.0.0.1:{port}"


def _session():
	session = requests.Session()
	session.trust_env = False
	session.headers["Host"] = frappe.local.site
	return session


def _login(session, origin, email, password):
	response = session.post(origin + "/api/method/login", json={"usr": email, "pwd": password}, timeout=20)
	return response


def _cookie(session, origin, email, password, page, title):
	response = _login(session, origin, email, password)
	assert response.ok, (email, response.status_code)
	if page:
		assert response.json().get("home_page", "").lstrip("/") == page, response.json().get("home_page")
		page = session.get(f"{origin}/{page}", timeout=20)
		assert page.ok and title in page.text, (email, page.status_code)
		token = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text)
		assert token
		session.headers["X-Frappe-CSRF-Token"] = token.group(1)


def _rpc(session, origin, method, data=None, *, query=None, code=200):
	if method == "cashier.sale" and data is not None and set(data) == {"key", "payment", "items"}:
		if code == 200:
			data = approved(session, origin, data)
		elif code in (404, 409):
			return _rpc(session, origin, "cashier.quote", data, code=code)
	url = origin + "/api/method/retail_management." + method
	response = (session.get(url, params=query, timeout=25) if data is None else
		session.post(url, json=data, timeout=25))
	assert response.status_code == code, (method, response.status_code, response.json().get("message"))
	assert not {"exc", "exception", "_server_messages"} & response.json().keys(), method
	return response.json()["message"]


def _credentials(user):
	key, secret, bearer, refresh = [token_urlsafe(30) for _ in range(4)]
	frappe.db.set_value("User", user, "api_key", key)
	set_encrypted_password("User", user, secret, "api_secret")
	client = ensure("OAuth Client", {"app_name": "Retail synthetic revocation test"},
		redirect_uris="http://127.0.0.1/callback", default_redirect_uri="http://127.0.0.1/callback",
		scopes="all", grant_type="Authorization Code", response_type="Code")
	doc = frappe.get_doc({"doctype": "OAuth Bearer Token", "client": client.name, "user": user,
		"scopes": "all", "access_token": bearer, "refresh_token": refresh, "status": "Active",
		"expiration_time": add_to_date(now_datetime(), hours=1), "expires_in": 3600}).insert()
	frappe.db.commit()
	return f"token {key}:{secret}", f"Bearer {bearer}", doc.name, refresh, client.client_id


def run(port=8300):
	require_demo()
	origin = _origin(port)
	data = fifo()
	sku = data["replay_item"]
	ensure("Item Price", {"item_code": sku, "price_list": PRICE_LIST}, price_list_rate=3900)
	for store in STORES:
		receive(sku, store, 5, 1500, "11:30:00")
	frappe.db.commit()
	with accounts() as passwords, ExitStack() as stack:
		clients = [stack.enter_context(_session()) for _ in range(8)]
		owner, a, b, technical, token_client, oauth_client, stale, anonymous = clients
		_cookie(owner, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(technical, origin, ADMIN, passwords[ADMIN], None, "")
		assert technical.get(origin + "/api/resource/System%20Settings/System%20Settings", timeout=20).ok
		assert owner.get(origin + "/retail-staff", timeout=20).ok
		assert not frappe.has_permission("User", "create", user=frappe.db.get_value("User", {"email": OWNER}, "name"))
		emails = [f"stage4-{token_urlsafe(8).lower()}@retail.example.com" for _ in (1, 2)]
		initial = ["Aa9!" + token_urlsafe(22) for _ in emails]
		users = []
		for email, password in zip(emails, initial, strict=True):
			fields = {"first_name": "Тестовый", "last_name": "Кассир", "email": email,
				"outlet": OUTLETS[0], "password": password}
			assert _rpc(owner, origin, "staff.create", {**fields, "roles": ["System Manager"]},
				code=400)["error"]["code"] == "invalid_fields"
			users.append(_rpc(owner, origin, "staff.create", fields)["user"])
		_cookie(a, origin, emails[0], initial[0], "retail-cashier", "Рабочее место кассира")
		_cookie(b, origin, emails[1], initial[1], "retail-cashier", "Рабочее место кассира")
		for session, user in zip((a, b), users, strict=True):
			assert CASHIER_ROLE in frappe.get_roles(user)
			assert OWNER_ROLE not in frappe.get_roles(user) and "System Manager" not in frappe.get_roles(user)
			for url in ("/retail-staff", "/retail-owner", "/desk", "/api/resource/Supplier", "/api/resource/Item",
				"/api/resource/GL%20Entry", "/api/resource/Stock%20Ledger%20Entry", "/api/resource/Sales%20Invoice",
				"/api/method/frappe.desk.query_report.run?report_name=Gross+Profit",
				"/api/method/frappe.core.doctype.data_import.data_import.download_template?doctype=Supplier",
				"/api/method/frappe.utils.print_format.download_pdf?doctype=Sales+Invoice",
				"/api/method/retail_management.staff.listing"):
				assert session.get(origin + url, timeout=20).status_code == 403, url
			assert session.post(origin + "/api/method/retail_management.staff.access",
				json={"user": user, "enabled": True, "roles": ["System Manager"]}, timeout=20).status_code == 403
			assert session.get(origin + "/api/resource/Warehouse/" + quote(STORES[1]), timeout=20).status_code == 403
			assert _rpc(session, origin, "cashier.lookup", query={"query": sku, "warehouse": STORES[1]},
				code=400)["error"]["code"] == "invalid_fields"
		opens = [_rpc(session, origin, "cashier.open_shift", {"opening": 0})["shift"] for session in (a, b)]
		assert opens[0] != opens[1]
		assert _rpc(owner, origin, "staff.move", {"user": users[0], "outlet": OUTLETS[1]},
			code=409)["error"]["code"] == "shift_open"
		invoices = [_rpc(session, origin, "cashier.sale", basket(sku))["sale"] for session in (a, b)]
		frappe.db.rollback()
		assert balance(sku, STORES[0]) == 3
		for session, invoice, user, opening in zip((a, b), invoices, users, opens, strict=True):
			assert [row["sale"] for row in _rpc(session, origin, "cashier.sales")] == [invoice]
			summary = _rpc(session, origin, "cashier.shift_totals")
			assert (summary["sales_count"], summary["total"], summary["currency"]) == (1, 3900, "RUB")
			assert frappe.db.get_value("Sales Invoice", invoice, "owner") == user
			assert frappe.db.get_value("POS Opening Entry", opening, "user") == user
		live = [row for row in _rpc(owner, origin, "staff.shifts") if row["user"] in users]
		assert len(live) == 2 and all(row["total"] == 3900 and row["sales_count"] == 1 and row["payments"] for row in live)
		_rpc(a, origin, "cashier.close_shift", {"counted": {MODES[0]: 3900}})
		_rpc(owner, origin, "staff.move", {"user": users[0], "outlet": OUTLETS[1]})
		assert a.get(origin + "/api/method/retail_management.cashier.context", timeout=20).status_code in (401, 403)
		_cookie(a, origin, emails[0], initial[0], "retail-cashier", "Рабочее место кассира")
		assert _rpc(a, origin, "cashier.context")["outlet"] == OUTLETS[1]
		assert _rpc(a, origin, "cashier.lookup", query={"query": sku})["available"] == 5
		_rpc(a, origin, "cashier.open_shift", {"opening": 0})
		new_sale = _rpc(a, origin, "cashier.sale", basket(sku))["sale"]
		frappe.db.rollback()
		assert frappe.db.get_value("Sales Invoice Item", {"parent": invoices[0]}, "warehouse") == STORES[0]
		assert frappe.db.get_value("Sales Invoice Item", {"parent": new_sale}, "warehouse") == STORES[1]
		assert balance(sku, STORES[1]) == 4
		token, bearer, oauth_doc, refresh, oauth_client_id = _credentials(users[0])
		for session, auth in ((token_client, token), (oauth_client, bearer)):
			session.headers["Authorization"] = auth
			assert _rpc(session, origin, "cashier.context")["outlet"] == OUTLETS[1]
		_rpc(owner, origin, "staff.access", {"user": users[0], "enabled": False})
		for session in (a, token_client, oauth_client):
			assert session.get(origin + "/api/method/retail_management.cashier.context", timeout=20).status_code in (401, 403)
		assert not _login(anonymous, origin, emails[0], initial[0]).ok
		frappe.db.rollback()
		assert frappe.db.get_value("OAuth Bearer Token", oauth_doc, "status") == "Revoked"
		refresh_response = anonymous.post(origin + "/api/method/frappe.integrations.oauth2.get_token",
			data={"grant_type": "refresh_token", "client_id": oauth_client_id, "refresh_token": refresh}, timeout=20)
		assert not refresh_response.ok and "access_token" not in refresh_response.json()
		_rpc(owner, origin, "staff.access", {"user": users[0], "enabled": True})
		for session in (a, token_client, oauth_client):
			assert session.get(origin + "/api/method/retail_management.cashier.context", timeout=20).status_code in (401, 403)
		_cookie(stale, origin, emails[0], initial[0], "retail-cashier", "Рабочее место кассира")
		next_password = "Bb8!" + token_urlsafe(22)
		assert _rpc(owner, origin, "staff.password", {"user": users[0], "password": next_password}) == {"saved": True}
		assert stale.get(origin + "/api/method/retail_management.cashier.context", timeout=20).status_code in (401, 403)
		assert not _login(anonymous, origin, emails[0], initial[0]).ok
		_cookie(a, origin, emails[0], next_password, "retail-cashier", "Рабочее место кассира")
		_rpc(a, origin, "cashier.close_shift", {"counted": {MODES[0]: 3900}})
		_rpc(b, origin, "cashier.close_shift", {"counted": {MODES[0]: 3900}})
		_rpc(owner, origin, "staff.rename", {"user": users[0], "first_name": "Проверенный", "last_name": "Кассир"})
		history = _rpc(owner, origin, "staff.history", query={"user": users[0]})
		assert {row["name"] for row in history["sales"]} == {invoices[0], new_sale}
		assert all(shift["closed_at"] for shift in history["shifts"])
		assert {event["action"] for event in history["events"]} == {"created", "moved", "blocked", "enabled", "renamed", "password_reset"}
		assert {event["actor"] for event in history["events"]} == {frappe.db.get_value("User", {"email": OWNER}, "name")}
		assert all(secret not in frappe.as_json(history) for secret in [*initial, next_password, token, bearer, refresh])
		return {"passed": list(range(1, 11)), "roles": 3, "oauth": "bearer and refresh revoked", "fifo": data}
