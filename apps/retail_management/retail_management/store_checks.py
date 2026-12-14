"""Synthetic Stage 5 acceptance through real HTTP sessions and ERPNext ledgers."""

import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from secrets import token_urlsafe
from threading import Barrier
from urllib.parse import quote
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import nowdate
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

from retail_management.acceptance import accounts, approved, basket
from retail_management.checks import STORES, account_net, balance, receive, run as fifo, submit
from retail_management.demo import ADMIN, CASHIERS, COMPANY, OWNER, PRICE_LIST, ensure, require_demo
from retail_management.staff_checks import _cookie, _origin, _rpc, _session
from retail_management.store_model import MANAGER, STORE


def _totals(sku):
	rows = frappe.get_all("Bin", filters={"item_code": sku}, fields=["actual_qty", "stock_value"])
	return sum(row.actual_qty for row in rows), sum(row.stock_value for row in rows)


def _ledger_type(document, root_type):
	return frappe.get_all("GL Entry", filters={"voucher_no": document, "is_cancelled": 0,
		"account": ["in", frappe.get_all("Account", filters={"company": COMPANY, "root_type": root_type}, pluck="name")]},
		fields=["account", "cost_center", "debit", "credit"])


def _concurrent(owner, cashier, origin, move, sale):
	sale = approved(cashier, origin, sale)
	barrier = Barrier(2)

	def send(client, method, request):
		barrier.wait(timeout=10)
		reply = client.post(f"{origin}/api/method/retail_management.{method}", json=request, timeout=45)
		return reply.status_code, reply.json()["message"]

	with ThreadPoolExecutor(max_workers=2) as pool:
		a = pool.submit(send, owner, "stores.transfer", move)
		b = pool.submit(send, cashier, "cashier.sale", sale)
		results = (a.result(), b.result())
	assert sorted(status for status, _ in results) == [200, 409], results
	assert next(body for status, body in results if status == 409)["error"]["code"] == "insufficient_stock"


def _configure_stock():
	fixture = fifo()
	model = frappe.db.get_value("Item", fixture["replay_item"], "variant_of")
	sku = fixture["replay_item"]
	last = frappe.db.get_value("Item", {"variant_of": model, "name": ["!=", sku]}, "name")
	for code in (sku, last):
		ensure("Item Price", {"item_code": code, "price_list": PRICE_LIST}, price_list_rate=3900)
	for warehouse, qty in zip(STORES, (5, 3), strict=True):
		receipt = receive(sku, warehouse, qty, 1500, "08:00:00")
		assert receipt.items[0].cost_center == warehouse
	receive(last, STORES[0], 1, 1500, "08:00:00")
	frappe.db.commit()
	return sku, last, model


def _other_company():
	other = ensure("Company", {"company_name": "Независимая синтетическая организация"},
		abbr="RT5X", default_currency="RUB", country=frappe.db.get_value("Company", COMPANY, "country"),
		chart_of_accounts="Standard")
	tag = "RT5X-CASH"
	ensure("Mode of Payment", {"mode_of_payment": tag}, type="Cash",
		accounts=[{"company": other.name, "default_account": other.default_cash_account}])
	warehouse = frappe.db.get_value("Warehouse", {"company": other.name, "is_group": 0}, "name")
	center = frappe.db.get_value("Cost Center", {"company": other.name, "is_group": 0}, "name")
	profile = ensure("POS Profile", {"name": "RT5X-POS"}, company=other.name,
		warehouse=warehouse, cost_center=center, write_off_cost_center=center,
		write_off_account=other.write_off_account or other.default_expense_account,
		customer="Розничный клиент RT2", selling_price_list=PRICE_LIST, currency="RUB",
		update_stock=1, payments=[{"mode_of_payment": tag, "default": 1}])
	from retail_management.store_model import migrate

	migrate()
	frappe.db.commit()
	return frappe.db.get_value(STORE, {"pos_template": profile.name}, "name")


def _rollback_creation(fields):
	from retail_management import stores

	get_doc = frappe.get_doc

	def fail_registry(*args, **kwargs):
		if args and isinstance(args[0], dict) and args[0].get("doctype") == STORE:
			raise RuntimeError("Synthetic rollback test after native setup")
		return get_doc(*args, **kwargs)

	failed = {**fields, "store_code": fields["store_code"] + "-FAIL"}
	label = f'{failed["store_name"]} [{failed["store_code"]}]'
	count = frappe.db.count("POS Profile", {"company": COMPANY})
	with patch.object(frappe, "get_doc", side_effect=fail_registry), patch.object(frappe.local, "form_dict", frappe._dict()):
		result = stores.create(**failed)
	assert result["error"]["code"] == "operation_failed", result
	frappe.local.response.pop("http_status_code", None)
	assert not frappe.db.exists("Warehouse", {"company": COMPANY, "warehouse_name": label})
	assert not frappe.db.exists("Cost Center", {"company": COMPANY, "cost_center_name": label})
	assert not frappe.db.exists(STORE, {"company": COMPANY, "store_code": failed["store_code"]})
	assert frappe.db.count("POS Profile", {"company": COMPANY}) == count


def run(port=8300):
	require_demo()
	origin = _origin(port)
	sku, last, model = _configure_stock()
	foreign = _other_company()
	first, second = [frappe.db.get_value(STORE, {"warehouse": warehouse}, "name") for warehouse in STORES]
	code = "S05-" + uuid4().hex[:8].upper()
	password = "Aa9!" + token_urlsafe(24)
	email = f"{code.lower()}@retail.example.com"
	with accounts() as passwords, ExitStack() as stack:
		owner, technical, left, right, third = [stack.enter_context(_session()) for _ in range(5)]
		_cookie(owner, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(technical, origin, ADMIN, passwords[ADMIN], None, "")
		_cookie(left, origin, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		_cookie(right, origin, CASHIERS[1], passwords[CASHIERS[1]], "retail-cashier", "Рабочее место кассира")
		csrf = technical.get(origin + "/retail-stores", timeout=20)
		assert csrf.ok
		technical.headers["X-Frappe-CSRF-Token"] = re.search(r'<meta name="csrf-token" content="([^"]+)"',
			csrf.text).group(1)
		new_store = {"company": COMPANY, "store_name": "Тестовая точка №3", "store_code": code, "address": "Тестовая улица, 3"}
		_rollback_creation(new_store)
		_rpc(owner, origin, "stores.create", new_store, code=403)
		store = _rpc(technical, origin, "stores.create", new_store)["store"]
		assert _rpc(technical, origin, "stores.create", new_store) == {"store": store}
		_rpc(technical, origin, "stores.create", {**new_store, "address": "Другой адрес"}, code=409)
		frappe.db.rollback()
		outlet = frappe.get_doc(STORE, store)
		profile = frappe.get_doc("POS Profile", outlet.pos_template)
		assert (profile.company, profile.warehouse, profile.cost_center) == (COMPANY, outlet.warehouse, outlet.cost_center)
		assert not profile.applicable_for_users
		assert frappe.db.count(STORE, {"company": COMPANY, "store_code": code}) == 1
		assert frappe.db.count("POS Profile", {"warehouse": outlet.warehouse}) == 1
		assert not frappe.db.exists("Bin", {"warehouse": outlet.warehouse})
		warehouses = [*STORES, outlet.warehouse]

		def quantities():
			return [balance(sku, warehouse) for warehouse in warehouses]

		assert quantities() == [5, 3, 0]
		assert frappe.db.count("Item", {"item_code": sku}) == 1
		filters = {"company": COMPANY, "store": "", "sku": sku, "category": "Блузки RT2", "model": model,
			"size": "S", "color": "Красный"}
		stock = _rpc(owner, origin, "stores.inventory", query=filters)
		assert stock["totals"] == {"qty": 8, "cost": 12000, "selling": 31200, "unpriced": 0}
		barcode = frappe.db.get_value("Item Barcode", {"parent": sku}, "barcode")
		assert sku in {row["item_code"] for row in _rpc(owner, origin, "stores.search",
			query={"store": first, "query": barcode})}

		move = {"source": first, "target": store, "key": token_urlsafe(22), "items": [{"sku": sku, "qty": 2}]}
		entry = _rpc(owner, origin, "stores.transfer", move)["document"]
		assert _rpc(owner, origin, "stores.transfer", move) == {"document": entry}
		_rpc(owner, origin, "stores.transfer", {**move, "target": second}, code=409)
		_rpc(owner, origin, "stores.transfer", {**move, "target": first}, code=400)
		_rpc(owner, origin, "stores.detail", query={"store": foreign}, code=403)
		_rpc(owner, origin, "stores.transfer", {**move, "target": foreign}, code=403)
		_rpc(technical, origin, "stores.transfer", {**move, "target": foreign}, code=400)
		assert foreign not in {row["name"] for row in _rpc(owner, origin, "stores.listing")["stores"]}
		_rpc(owner, origin, "stores.transfer", {**move, "key": token_urlsafe(22),
			"items": [{"sku": sku, "qty": 4}]}, code=409)
		frappe.db.rollback()
		assert quantities() == [3, 3, 2] and _totals(sku) == (8, 12000)
		assert not _ledger_type(entry, "Income") and not _ledger_type(entry, "Expense")
		stransfer = frappe.get_doc("Stock Entry", entry)
		assert stransfer.docstatus == 1 and stransfer.owner == frappe.db.get_value("User", {"email": OWNER}, "name")
		history = _rpc(owner, origin, "stores.history", query={"store": store})
		assert next(row for row in history if row["name"] == entry)["items"][0]["qty"] == 2

		user = _rpc(owner, origin, "staff.create", {"first_name": "Тестовый", "last_name": "Кассир",
			"email": email, "outlet": outlet.pos_template, "password": password})["user"]
		_cookie(third, origin, email, password, "retail-cashier", "Рабочее место кассира")
		opening = _rpc(third, origin, "cashier.open_shift", {"opening": 0})["shift"]
		for client, expected in zip((left, right, third), (3, 3, 2), strict=True):
			product = _rpc(client, origin, "cashier.lookup", query={"query": sku})
			assert product["available"] == expected and {"stock_value", "valuation_rate", "cost"}.isdisjoint(product)
			for path in ("/retail-stores", "/api/resource/Retail%20Store", "/api/resource/Bin",
				"/api/v2/document/Stock%20Entry", "/api/method/retail_management.stores.listing",
				"/api/method/frappe.desk.query_report.run?report_name=Stock+Balance",
				"/api/method/frappe.core.doctype.data_import.data_import.download_template?doctype=Stock+Entry",
				"/printview?doctype=Stock+Entry&name=" + quote(entry)):
				assert client.get(origin + path, timeout=20).status_code == 403, path
			_rpc(client, origin, "cashier.sale", {**basket(sku), "pos_profile": outlet.pos_template}, code=400)
			response = client.post(origin + "/api/method/retail_management.stores.transfer", json=move, timeout=20)
			assert response.status_code == 403 and "Traceback" not in response.text
		sale = _rpc(third, origin, "cashier.sale", basket(sku))["sale"]
		frappe.db.rollback()
		assert quantities() == [3, 3, 1] and _totals(sku) == (7, 10500)
		invoice = frappe.get_doc("Sales Invoice", sale)
		assert invoice.items[0].warehouse == outlet.warehouse and invoice.items[0].cost_center == outlet.cost_center
		assert invoice.pos_profile != outlet.pos_template
		assert account_net(sale, invoice.items[0].expense_account) == 1500
		refund = make_sales_return(sale)
		refund.insert().submit()
		frappe.db.commit()
		assert quantities() == [3, 3, 2] and _totals(sku) == (8, 12000)
		assert refund.items[0].cost_center == outlet.cost_center
		assert account_net(refund.name, invoice.items[0].expense_account) == -1500
		for document in (sale, refund.name):
			assert {row.cost_center for row in _ledger_type(document, "Income")} == {outlet.cost_center}
		company = frappe.get_doc("Company", COMPANY)
		expense = submit("Journal Entry", voucher_type="Journal Entry", company=COMPANY, posting_date=nowdate(),
			accounts=[{"account": company.default_expense_account, "debit_in_account_currency": 100,
				"cost_center": outlet.cost_center},
				{"account": company.default_cash_account, "credit_in_account_currency": 100}])
		assert {row.cost_center for row in _ledger_type(expense.name, "Expense")} == {outlet.cost_center}
		frappe.db.commit()

		_rpc(left, origin, "cashier.open_shift", {"opening": 0})
		_concurrent(owner, left, origin, {**move, "key": token_urlsafe(22), "items": [{"sku": last, "qty": 1}]}, basket(last))
		frappe.db.rollback()
		assert balance(last, STORES[0]) == 0
		_rpc(technical, origin, "stores.set_active", {"store": store, "active": False}, code=409)
		_rpc(owner, origin, "staff.access", {"user": user, "enabled": False})
		_rpc(technical, origin, "stores.set_active", {"store": store, "active": False}, code=409)
		detail = _rpc(technical, origin, "stores.detail", query={"store": store})
		modes = next(row for row in detail["shifts"] if row["name"] == opening)["payment_modes"]
		_rpc(technical, origin, "stores.settle_shift", {"store": store, "shift": opening,
			"counted": {mode: 0 for mode in modes}})
		assert _rpc(technical, origin, "stores.set_active", {"store": store, "active": False},
			code=409)["error"]["code"] == "stock_exists"
		frappe.db.rollback()
		for item in frappe.get_all("Bin", filters={"warehouse": outlet.warehouse, "actual_qty": [">", 0]},
			fields=["item_code", "actual_qty"]):
			_rpc(owner, origin, "stores.transfer", {"source": store, "target": second, "key": token_urlsafe(22),
				"items": [{"sku": item.item_code, "qty": int(item.actual_qty)}]})
		frappe.db.rollback()
		draft = frappe.get_doc({"doctype": "Stock Entry", "stock_entry_type": "Material Transfer",
			"purpose": "Material Transfer", "company": COMPANY, "items": [{
				"item_code": sku, "qty": 1, "s_warehouse": STORES[1], "t_warehouse": outlet.warehouse,
			}]}).insert()
		frappe.db.commit()
		assert _rpc(technical, origin, "stores.set_active", {"store": store, "active": False},
			code=409)["error"]["code"] == "drafts_exist"
		frappe.delete_doc("Stock Entry", draft.name)
		frappe.db.commit()
		_rpc(owner, origin, "staff.access", {"user": user, "enabled": True})
		assert _rpc(technical, origin, "stores.set_active", {"store": store, "active": False},
			code=409)["error"]["code"] == "staff_exists"
		_rpc(owner, origin, "staff.access", {"user": user, "enabled": False})
		_rpc(technical, origin, "stores.set_active", {"store": store, "active": False})
		_rpc(owner, origin, "staff.access", {"user": user, "enabled": True}, code=409)
		_rpc(owner, origin, "stores.transfer", {**move, "key": token_urlsafe(22)}, code=409)
		assert _rpc(owner, origin, "stores.history", query={"store": store})
		# Simulate an inconsistent native user edit on the isolated test site.
		frappe.db.rollback()
		frappe.db.set_value("User", user, "enabled", 1)
		frappe.clear_cache(user=user)
		frappe.db.commit()
		try:
			_cookie(third, origin, email, password, "retail-cashier", "Рабочее место кассира")
			assert _rpc(third, origin, "cashier.open_shift", {"opening": 0},
				code=409)["error"]["code"] == "store_inactive"
			assert _rpc(third, origin, "cashier.sale", basket(sku),
				code=409)["error"]["code"] == "store_inactive"
		finally:
			_rpc(owner, origin, "staff.access", {"user": user, "enabled": False})
		_rpc(technical, origin, "stores.set_active", {"store": store, "active": True})
		frappe.db.rollback()
		owner_doc = frappe.get_doc("User", {"email": OWNER})
		owner_doc.add_roles(MANAGER)
		frappe.db.commit()
		try:
			assert _rpc(owner, origin, "stores.create", new_store) == {"store": store}
		finally:
			frappe.db.rollback()
			owner_doc.reload().remove_roles(MANAGER)
			frappe.db.commit()
	return {"sku": sku, "store": store, "transfer": entry, "sale": sale, "return": refund.name,
		"balances_after_transfer": [3, 3, 2], "stock_value_after_transfer": 12000, "regression_fifo": "PASS"}


def browser_fixture(path):
	"""Write temporary Chromium credentials and a synthetic in-stock SKU."""
	import json
	import os
	from frappe.utils.password import update_password

	require_demo()
	sku, _, _ = _configure_stock()
	fixture = {"sku": sku}
	for role, email in (("owner", OWNER), ("technician", ADMIN), ("cashier", CASHIERS[0])):
		password = "Aa9!" + token_urlsafe(24)
		update_password(frappe.db.get_value("User", {"email": email}, "name"), password)
		fixture[role] = {"email": email, "password": password}
	with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
		json.dump(fixture, output)
	frappe.db.commit()
	return {"sku": sku}
