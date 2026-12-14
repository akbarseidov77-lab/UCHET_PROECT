"""Stage 7 acceptance against an isolated demo site's real HTTP and ledgers."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier
from uuid import uuid4

import frappe
from frappe.utils import nowdate

from retail_management.acceptance import accounts, approved, basket
from retail_management.catalog_checks import _detail, _photo
from retail_management.checks import STORES, account_net
from retail_management.demo import CASHIERS, COMPANY, MODES, OWNER, PRICE_LIST, require_demo
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import STORE


def _key():
	return uuid4().hex


def _purchased(client, origin, doc):
	return _rpc(client, origin, "purchase_views.detail", query={"company": COMPANY, "receipt": doc})


def _listing(client, origin, **filters):
	query = {"company": COMPANY, "supplier": "", "store": "", "from_date": "", "to_date": "", "number": "",
		"sku": "", "state": "", "payment_state": "", "page": 1, **filters}
	return _rpc(client, origin, "purchase_views.listing", query=query)["rows"]


def _parallel(clients, origin, requests):
	requests = [(method, approved(client, origin, body) if method == "cashier.sale" and "quote" not in body else body)
		for client, (method, body) in zip(clients, requests, strict=True)]
	barrier = Barrier(len(requests))

	def invoke(client, request):
		method, payload = request
		barrier.wait(timeout=10)
		reply = client.post(f"{origin}/api/method/retail_management.{method}", json=payload, timeout=45)
		return reply.status_code, reply.json().get("message")

	with ThreadPoolExecutor(max_workers=len(requests)) as pool:
		jobs = [pool.submit(invoke, client, request) for client, request in zip(clients, requests, strict=True)]
		return [job.result() for job in jobs]


def _variants(owner, origin, label, sizes, color="Чёрный"):
	model = _rpc(owner, origin, "catalog.model", {"model": "", "label": label, "category": "Платья",
		"description": "", "brand": "", "season": "", "legacy_sku": ""})["model"]
	skus = _rpc(owner, origin, "catalog.variants", {"model": model,
		"rows": [{"size": size, "color": color, "sku": ""} for size in sizes]})["variants"]
	return model, skus


def _bin(sku, warehouse):
	frappe.db.rollback()
	row = frappe.db.get_value("Bin", {"item_code": sku, "warehouse": warehouse},
		["actual_qty", "stock_value"])
	return tuple(row) if row else (0, 0)


def run(port=8306):
	require_demo()
	assert type(port) is int and port in (8300, 8302, 8304, 8306)
	origin = f"http://127.0.0.1:{port}"
	tag = uuid4().hex[:8]
	date = nowdate()
	stores = [frappe.db.get_value(STORE, {"warehouse": warehouse}) for warehouse in STORES]
	with accounts() as passwords, ExitStack() as stack:
		owner, second, cashier = [stack.enter_context(_session()) for _ in range(3)]
		for client in (owner, second):
			_cookie(client, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, origin, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		supplier_data = {"company": COMPANY, "supplier": "", "label": f"Учебный поставщик {tag}",
			"supplier_type": "Company", "tax_id": "", "comment": "Синтетические данные", "person": "Анна",
			"phone": "+7 900 000 00 01", "email": f"{tag}@example.invalid", "city": "Тестовый город",
			"address": "Учебная улица, 1"}
		supplier = _rpc(owner, origin, "suppliers.save", supplier_data)["supplier"]
		_rpc(owner, origin, "suppliers.save", {**supplier_data, "supplier": supplier, "person": "Ирина",
			"phone": "+7 900 000 00 02"})
		result = _rpc(owner, origin, "suppliers.listing", query={"company": COMPANY, "query": tag, "status": "", "page": 1})
		assert len(result["rows"]) == 1 and result["rows"][0]["phone"] == "+7 900 000 00 02"
		model, skus = _variants(owner, origin, f"Размерный ряд {tag}", ("42", "44", "46", "48"))
		_, other = _variants(owner, origin, f"Вторая модель {tag}", ("42", "44", "46", "48", "50", "52"), "Бордовый")
		main, financial, return_sku, competition, inbound, broken = other
		_rpc(owner, origin, "catalog.photo", {"sku": model, "image": _photo("maroon")})
		_rpc(owner, origin, "catalog.prices", {"company": COMPANY, "price_list": PRICE_LIST,
			"skus": [*skus, *other], "price": 3900})
		_rpc(cashier, origin, "cashier.open_shift", {"opening": 0})

		def receipt_data(items, **overrides):
			return {"company": COMPANY, "supplier": supplier, "store": stores[0], "receipt": "", "version": "",
				"date": date, "delivery_note": "", "action": "receive", "bill": None, "payment": None,
				"items": [{"sku": sku, "qty": qty, "price": price} for sku, qty, price in items],
				"key": _key(), **overrides}

		def submit(items, **overrides):
			return _rpc(owner, origin, "purchases.save_receipt", receipt_data(items, **overrides))

		mixed = [(skus[0], 2, 1100), (skus[1], 1, 1600), (broken, 1, 999)]
		draft_payload = receipt_data(mixed, action="draft")
		draft = _rpc(owner, origin, "purchases.save_receipt", draft_payload)["receipt"]
		assert _bin(broken, STORES[0]) == (0, 0)
		card = _purchased(owner, origin, draft)
		assert card["receipt"]["status"] == 0 and len(card["items"]) == 3
		mixed_done = _rpc(owner, origin, "purchases.save_receipt", {
			**draft_payload, "action": "receive", "receipt": draft, "version": card["receipt"]["version"], "key": _key(),
		})
		mixed_card = _purchased(owner, origin, mixed_done["receipt"])
		assert mixed_card["receipt"]["total"] == 4799 and mixed_card["receipt"]["qty"] == 4
		size_run = submit(zip(skus, (2, 3, 4, 1), (1500,) * 4, strict=True), store=stores[1])["receipt"]
		assert _purchased(owner, origin, size_run)["receipt"]["total"] == 15000
		assert [_bin(sku, STORES[1])[0] for sku in skus] == [2, 3, 4, 1]

		first_payload = receipt_data([(main, 5, 1500)])
		first = _rpc(owner, origin, "purchases.save_receipt", first_payload)
		assert _rpc(owner, origin, "purchases.save_receipt", first_payload) == first
		_rpc(owner, origin, "purchases.save_receipt", {**first_payload, "delivery_note": "Изменено"}, code=409)
		submit([(main, 3, 1700)])
		submit([(main, 4, 1800)])
		assert _bin(main, STORES[0]) == (12, 19800)
		history = [row for row in _detail(owner, origin, main)["purchases"] if row["store"] == "Магазин №1"]
		assert {row["unit_price"] for row in history} == {1500, 1700, 1800}
		assert all(row["supplier"] == supplier_data["label"] and row["document"] for row in history)
		sale = basket(main)
		sale["items"][0]["qty"] = 6
		invoice = _rpc(cashier, origin, "cashier.sale", sale)["sale"]
		assert _bin(main, STORES[0]) == (6, 10600)
		sale_doc = frappe.get_doc("Sales Invoice", invoice)
		assert -account_net(invoice, sale_doc.items[0].income_account) == 23400
		assert account_net(invoice, sale_doc.items[0].expense_account) == 9200
		_rpc(owner, origin, "catalog.prices", {"company": COMPANY, "price_list": PRICE_LIST, "skus": [main], "price": 4500})
		assert _bin(main, STORES[0]) == (6, 10600)
		assert frappe.db.get_value("Sales Invoice", invoice, "grand_total") == 23400
		assert _detail(owner, origin, main)["purchases"] == history
		second_receipt = submit([(main, 2, 1750)], store=stores[1])["receipt"]
		assert _bin(main, STORES[1]) == (2, 3500) and _bin(main, STORES[0]) == (6, 10600)
		assert frappe.db.get_value("Purchase Receipt Item", {"parent": second_receipt}, "cost_center") == STORES[1]

		finance = submit([(financial, 20, 1500)], bill={"number": f"INV-{tag}", "date": date})
		bill = finance["invoice"]
		assert _bin(financial, STORES[0]) == (20, 30000)
		assert frappe.db.get_value("Purchase Invoice", bill, "update_stock") == 0
		assert not frappe.db.exists("Stock Ledger Entry", {"voucher_no": bill})
		payment = {"company": COMPANY, "receipt": finance["receipt"], "invoice": bill, "key": _key(),
			"payment": {"amount": 10000, "mode": MODES[0], "date": date, "reference": ""}}
		pay1 = _rpc(owner, origin, "purchases.pay", payment)
		assert _rpc(owner, origin, "purchases.pay", payment) == pay1
		assert _purchased(owner, origin, finance["receipt"])["invoices"][0]["outstanding_amount"] == 20000
		assert len(_listing(owner, origin, number=finance["receipt"], payment_state="partial")) == 1
		_rpc(owner, origin, "purchases.pay", {**payment, "key": _key(), "payment": {**payment["payment"], "amount": 20001}}, code=409)
		_rpc(owner, origin, "purchases.pay", {**payment, "key": _key(),
			"payment": {**payment["payment"], "amount": 20000}})
		assert _purchased(owner, origin, finance["receipt"])["invoices"][0]["outstanding_amount"] == 0
		assert _bin(financial, STORES[0]) == (20, 30000)
		late = submit([(financial, 1, 1500)])["receipt"]
		late_bill = {"company": COMPANY, "receipt": late, "number": f"LATE-{tag}", "date": date, "key": _key()}
		issued = _rpc(owner, origin, "purchases.invoice", late_bill)
		assert _rpc(owner, origin, "purchases.invoice", late_bill) == issued
		assert _purchased(owner, origin, late)["invoices"][0]["outstanding_amount"] == 1500
		prepaid = submit([(financial, 1, 1500)], bill={"number": f"PAID-{tag}", "date": date},
			payment={"amount": 1500, "mode": MODES[0], "date": date, "reference": ""})
		assert _purchased(owner, origin, prepaid["receipt"])["invoices"][0]["outstanding_amount"] == 0
		assert _bin(financial, STORES[0]) == (22, 33000)

		purchase = submit([(return_sku, 5, 1500)], bill={"number": f"RETURN-{tag}", "date": date})
		card = _purchased(owner, origin, purchase["receipt"])
		row = card["items"][0]["row"]
		return_data = {"company": COMPANY, "receipt": purchase["receipt"], "key": _key(),
			"items": [{"row": row, "qty": 2}], "reason": "Дефект ткани", "date": date}
		returned = _rpc(owner, origin, "purchases.return_goods", return_data)
		assert _rpc(owner, origin, "purchases.return_goods", return_data) == returned
		assert _bin(return_sku, STORES[0]) == (3, 4500)
		assert frappe.db.get_value("Purchase Invoice", returned["credit"], ["grand_total", "update_stock"]) == (-3000, 0)
		detail = _purchased(owner, origin, purchase["receipt"])
		assert detail["invoices"][0]["outstanding_amount"] == 4500
		assert detail["returns"][0]["name"] == returned["return_receipt"]
		_rpc(owner, origin, "purchases.return_goods", {**return_data, "key": _key(),
			"items": [{"row": row, "qty": 4}]}, code=409)
		assert _bin(return_sku, STORES[0]) == (3, 4500)

		stock_race = submit([(competition, 1, 1500)])["receipt"]
		row = _purchased(owner, origin, stock_race)["items"][0]["row"]
		parallel = _parallel([owner, cashier], origin, [
			("purchases.return_goods", {**return_data, "receipt": stock_race, "key": _key(), "items": [{"row": row, "qty": 1}]}),
			("cashier.sale", basket(competition)),
		])
		assert sorted(status for status, _ in parallel) == [200, 409], parallel
		assert _bin(competition, STORES[0])[0] == 0
		submit([(inbound, 3, 1600)])
		move = {"source": stores[0], "target": stores[1], "key": _key(), "items": [{"sku": inbound, "qty": 1}]}
		parallel_incoming = _parallel([owner, second, cashier], origin, [
			("purchases.save_receipt", receipt_data([(inbound, 3, 1700)])),
			("stores.transfer", move),
			("cashier.sale", basket(inbound)),
		])
		assert [status for status, _ in parallel_incoming] == [200, 200, 200], parallel_incoming
		assert _bin(inbound, STORES[0]) == (4, 6700) and _bin(inbound, STORES[1]) == (1, 1600)

		# An invalid bank/account setting occurs after receipt and invoice submission in the same request.
		prior_count = frappe.db.count("Purchase Receipt", {"supplier": supplier})
		prior_value = _bin(broken, STORES[0])
		prior_sle = frappe.db.count("Stock Ledger Entry", {"item_code": broken, "company": COMPANY})
		prior_gl = frappe.db.count("GL Entry", {"company": COMPANY})
		broken_data = receipt_data([(broken, 1, 1500)], bill={"number": f"FAIL-{tag}", "date": date},
			payment={"amount": 100, "mode": "NOT-CONFIGURED", "date": date, "reference": ""})
		_rpc(owner, origin, "purchases.save_receipt", broken_data, code=409)
		assert _bin(broken, STORES[0]) == prior_value
		assert frappe.db.count("Purchase Receipt", {"supplier": supplier}) == prior_count
		assert not frappe.db.exists("Purchase Invoice", {"bill_no": f"FAIL-{tag}"})
		assert frappe.db.count("Stock Ledger Entry", {"item_code": broken, "company": COMPANY}) == prior_sle
		assert frappe.db.count("GL Entry", {"company": COMPANY}) == prior_gl

		_rpc(owner, origin, "suppliers.set_active", {"company": COMPANY, "supplier": supplier, "active": False})
		_rpc(owner, origin, "purchases.save_receipt", receipt_data([(main, 1, 1500)]), code=409)
		overview = _rpc(owner, origin, "suppliers.detail", query={"company": COMPANY, "supplier": supplier,
			"store": "", "from_date": date, "to_date": date})
		assert overview["summary"]["count"] >= 8 and overview["summary"]["returned"] >= 3000
		assert overview["outstanding"] == 6000
		_rpc(owner, origin, "suppliers.set_active", {"company": COMPANY, "supplier": supplier, "active": True})
		private_file = frappe.get_doc({"doctype": "File", "file_name": f"supplier-private-{tag}.txt",
			"is_private": 1, "attached_to_doctype": "Supplier", "attached_to_name": supplier,
			"content": base64.b64encode(b"Synthetic supplier attachment").decode(), "decode": 1}).insert()
		frappe.db.commit()
		for path in (private_file.file_url, "/retail-purchases", "/retail-suppliers", "/api/resource/Supplier", "/api/resource/Purchase%20Receipt",
			"/api/resource/Purchase%20Invoice", "/api/resource/Payment%20Entry",
			"/api/method/retail_management.purchase_views.listing", "/api/method/retail_management.suppliers.listing",
			"/api/method/frappe.desk.query_report.run?report_name=Accounts+Payable",
			"/api/method/frappe.core.doctype.data_import.data_import.download_template?doctype=Supplier",
			f"/printview?doctype=Purchase%20Receipt&name={draft}"):
			assert cashier.get(origin + path, timeout=20).status_code == 403, path
		for method, payload in (("save_receipt", first_payload), ("pay", payment), ("return_goods", return_data)):
			reply = cashier.post(f"{origin}/api/method/retail_management.purchases.{method}", json=payload, timeout=20)
			assert reply.status_code == 403 and "Traceback" not in reply.text
		_rpc(owner, origin, "purchases.save_receipt", receipt_data([(main, 1, 1500)], company="FOREIGN"), code=403)
		_rpc(owner, origin, "purchases.save_receipt", receipt_data([(main, 1, 1500)], store="FOREIGN"), code=403)
	return {"checks": list(range(1, 17)), "supplier": supplier, "model": model, "sku": main,
		"fifo": [23400, 9200, 14200, 6, 10600], "debt": [30000, 20000, 0], "return": [3, 4500]}
