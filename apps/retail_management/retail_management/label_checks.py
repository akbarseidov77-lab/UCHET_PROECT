"""Stage 9 acceptance using synthetic data and the real HTTP service."""

import json
import re
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from secrets import token_urlsafe
from urllib.parse import urlencode

import frappe
from frappe.utils import today

from retail_management.acceptance import accounts, basket
from retail_management.barcode_schema import INTERNAL
from retail_management.checks import STORES
from retail_management.demo import ADMIN, CASHIERS, COMPANY, OWNER, PRICE_LIST, require_demo
from retail_management.labels import DEFAULTS
from retail_management.purchase_checks import _bin, _key, _parallel, _variants
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import STORE

ORIGIN = "http://127.0.0.1:8310"


def _auth(stack, passwords, email, route, title):
	session = stack.enter_context(_session())
	_cookie(session, ORIGIN, email, passwords[email], route, title)
	return session


def _artifact_dir(path):
	directory = Path(path).resolve()
	assert directory.is_relative_to("/tmp") or directory.is_relative_to(
		Path(__file__).resolve().parents[3] / "docs/artifacts/stage09")
	directory.mkdir(parents=True, exist_ok=True)
	return directory


def _generation(owner, scope, *, value="", skus=()):
	selection = {"scope": scope, "value": value, "skus": list(skus)}
	data = {"company": COMPANY, "selection": selection}
	plan = _rpc(owner, ORIGIN, "barcodes.plan", data)
	return {**data, "token": plan["token"], "key": _key()}, plan


def _pdf(owner, job):
	path = "/api/method/retail_management.labels.pdf?" + urlencode({"company": COMPANY, "job": job})
	response = owner.get(ORIGIN + path, timeout=45)
	assert response.ok and response.headers["Content-Type"] == "application/pdf", response.text[:250]
	assert "no-store" in response.headers["Cache-Control"] and response.content.startswith(b"%PDF-")
	return response.content, path


def run(artifacts):
	require_demo()
	directory = _artifact_dir(artifacts)
	tag = _key()[:8]
	date = today()
	stores = [frappe.db.get_value(STORE, {"warehouse": warehouse}) for warehouse in STORES]
	with accounts() as passwords, ExitStack() as stack:
		owner, second = [_auth(stack, passwords, OWNER, "retail-owner", "Управление магазином") for _ in range(2)]
		cashier, right = [_auth(stack, passwords, email, "retail-cashier", "Рабочее место кассира")
			for email in CASHIERS[:2]]
		admin = _auth(stack, passwords, ADMIN, None, "")
		csrf = admin.get(ORIGIN + "/retail-stores", timeout=20)
		admin.headers["X-Frappe-CSRF-Token"] = re.search(r'<meta name="csrf-token" content="([^"]+)"', csrf.text).group(1)
		third = _rpc(admin, ORIGIN, "stores.create", {"company": COMPANY, "store_name": "Учебная точка",
			"store_code": "LABEL-" + tag.upper(), "address": "Тестовый адрес"})["store"]
		frappe.db.rollback()
		profile, warehouse = frappe.db.get_value(STORE, third, ["pos_template", "warehouse"])
		third_password = "Aa9!" + token_urlsafe(24)
		third_email = "label-" + tag + "@retail.example.com"
		_rpc(owner, ORIGIN, "staff.create", {"first_name": "Учебный", "last_name": "Кассир",
			"email": third_email, "outlet": profile, "password": third_password})
		third_cashier = _auth(stack, {third_email: third_password}, third_email,
			"retail-cashier", "Рабочее место кассира")

		def post(method, values, code=200):
			return _rpc(owner, ORIGIN, method, {"company": COMPANY, **values}, code=code)

		def get(method, **query):
			return _rpc(owner, ORIGIN, method, query={"company": COMPANY, **query})

		def receive(items, store=stores[0]):
			return post("purchases.save_receipt", {"supplier": supplier, "store": store, "receipt": "", "version": "",
				"date": date, "delivery_note": "", "action": "receive", "bill": None, "payment": None,
				"items": [{"sku": sku, "qty": qty, "price": price} for sku, qty, price in items], "key": _key()})["receipt"]

		def print_job(rows, *, settings=None, receipt="", kind="label"):
			return post("labels.prepare", {"store": stores[0], "receipt": receipt, "kind": kind,
				"items": rows, "settings": settings or DEFAULTS, "key": _key()})

		def native_counts():
			frappe.db.rollback()
			return tuple(frappe.db.count(doc) for doc in (
				"Stock Ledger Entry", "GL Entry", "Bin", "Sales Invoice", "Purchase Receipt", "Item Price"))

		supplier = post("suppliers.save", {"supplier": "", "label": "Учебный поставщик " + tag,
			"supplier_type": "Company", "tax_id": "", "comment": "", "person": "", "phone": "", "email": "",
			"city": "", "address": ""})["supplier"]
		model, skus = _variants(owner, ORIGIN, "Платья Учебная коллекция " + tag, ("42", "44", "46", "48", "50"))
		primary, other = skus[:2]
		_rpc(owner, ORIGIN, "catalog.prices", {"company": COMPANY, "price_list": PRICE_LIST,
			"skus": skus, "price": 3900})
		first = receive(zip(skus, (3, 5, 2, 4, 6), (1500,) * 5, strict=True))
		request, planned = _generation(owner, "selected", skus=[primary])
		assert planned["missing"] == 1
		result = post("barcodes.generate", request)
		code = result["rows"][0]["code"]
		assert re.fullmatch(r"RT[0-9]{10}", code)
		assert get("barcodes.lookup", store=stores[0], code=code, purpose="purchase")["name"] == primary
		assert post("barcodes.generate", request) == result
		assert post("barcodes.generate", {**request, "key": _key()})["rows"][0] == {
			"sku": primary, "code": code, "created": False}
		assert post("barcodes.generate", {**request, "token": "changed"}, 409)["error"]["code"] == "key_conflict"
		print("PASS 01 individual issue; 02 immediate retries", flush=True)

		# A known valid, unique UPC-A with a leading zero.
		from retail_management.barcodes import _check_digit, expand_upce
		body = "0" + str(int(tag, 16)).zfill(10)
		upc = body + _check_digit(body)
		alt = {"sku": primary, "code": upc, "format": "UPC-A", "preferred": True}
		post("barcodes.supplier_code", alt)
		assert get("barcodes.lookup", store=stores[0], code=upc, purpose="purchase")["name"] == primary
		assert get("barcodes.lookup", store=stores[0], code="0" + upc, purpose="purchase")["name"] == primary
		assert post("barcodes.supplier_code", {**alt, "sku": other}, 409)["error"]["code"] == "barcode_exists"
		post("barcodes.supplier_code", {**alt, "code": upc[:-1] + str((int(upc[-1]) + 1) % 10)}, 400)
		baseline = native_counts()
		try:
			locked = frappe.get_doc("Item", primary)
			locked.set("barcodes", [row for row in locked.barcodes if row.barcode != code])
			locked.save()
		except frappe.ValidationError:
			frappe.db.rollback()
		else:
			raise AssertionError("Native Item save removed an issued barcode")
		try:
			locked = frappe.get_doc("Item", other)
			locked.append("barcodes", {"barcode": "RT9000000000", INTERNAL: 1})
			locked.save()
		except frappe.ValidationError:
			frappe.db.rollback()
		else:
			raise AssertionError("Native Item save assigned a reserved code")
		assert native_counts() == baseline
		print("PASS 05 UPC and internal; 07 global uniqueness and native safeguards", flush=True)

		category = frappe.get_doc({"doctype": "Item Group", "item_group_name": "Учебные коды " + tag,
			"parent_item_group": frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["is", "not set"]})}).insert().name
		uom = frappe.db.get_value("Item", primary, "stock_uom")
		bulk = []
		for n in range(100):
			item = frappe.get_doc({"doctype": "Item", "item_code": f"TEST-{tag}-{n:03}", "item_group": category,
				"item_name": f"Синтетический образец {n}", "stock_uom": uom, "is_stock_item": 1}).insert()
			bulk.append(item.name)
		frappe.db.commit()
		prep, _ = _generation(owner, "selected", skus=bulk[:5])
		existing = {row["sku"]: row["code"] for row in post("barcodes.generate", prep)["rows"]}
		prep, plan = _generation(owner, "category", value=category)
		assert plan["total"] == 100 and plan["missing"] == 95
		mass = post("barcodes.generate", prep)["rows"]
		assert sum(row["created"] for row in mass) == 95
		assert {row["sku"]: row["code"] for row in mass if not row["created"]} == existing
		assert len({row["code"] for row in mass}) == 100
		print("PASS 03 category generation for 100 SKU", flush=True)

		a, _ = _generation(owner, "selected", skus=[other])
		b, _ = _generation(owner, "selected", skus=skus[1:3])
		outcomes = _parallel((owner, second), ORIGIN, (("barcodes.generate", a), ("barcodes.generate", b)))
		assert [status for status, _ in outcomes] == [200, 200], outcomes
		assert outcomes[0][1]["rows"][0]["code"] == outcomes[1][1]["rows"][0]["code"]
		assert outcomes[1][1]["rows"][1]["code"] != outcomes[1][1]["rows"][0]["code"]
		prep, _ = _generation(owner, "model", value=model)
		assert len(post("barcodes.generate", prep)["rows"]) == 5
		prep, plan = _generation(owner, "receipt", value=first)
		assert not plan["missing"] and not any(row["created"] for row in post("barcodes.generate", prep)["rows"])
		print("PASS 04 parallel overlapping and distinct variants, model and receipt", flush=True)

		second_receipt = receive([(primary, 3, 1700)], stores[1])
		assert second_receipt != first and get("barcodes.lookup", store=stores[1], code=code,
			purpose="purchase")["name"] == primary
		print("PASS 08 repeated procurement preserves the SKU and barcode", flush=True)
		receive([(primary, 1, 2100)], third)
		for session, qty in ((cashier, 3), (right, 3), (third_cashier, 1)):
			safe = _rpc(session, ORIGIN, "cashier.lookup", query={"query": code})
			assert safe["sku"] == primary and safe["available"] == qty
			assert not {"cost", "supplier", "valuation_rate"} & safe.keys()
		assert get("barcodes.lookup", store=stores[0], code=code, purpose="transfer")["actual_qty"] == 3
		assert _bin(primary, warehouse) == (1, 2100)
		print("PASS 09 identical code and isolated stock in three stores", flush=True)

		baseline = native_counts()
		all_labels = print_job([], settings={**DEFAULTS, "template": "a4", "orientation": "portrait"}, receipt=first)
		assert all_labels["copies"] == 20
		info = get("labels.details", job=all_labels["job"])
		assert {row["sku"]: row["copies"] for row in info["rows"]} == dict(zip(skus, (3, 5, 2, 4, 6), strict=True))
		docs = {}
		docs["receipt-a4"] = {"job": all_labels["job"], "width": 210, "height": 297, "rows": info["rows"]}
		print("PASS 10 exactly 20 receipt labels across five variants", flush=True)
		line = [{"sku": primary, "copies": 2, "code": upc}]
		partial = print_job(line, receipt=first, settings={**DEFAULTS, "template": "40x30"})
		assert partial["copies"] == 2 and baseline == native_counts()
		docs["label-40x30"] = {"job": partial["job"], "width": 40, "height": 30,
			"rows": get("labels.details", job=partial["job"])["rows"]}
		print("PASS 11 independent print quantities", flush=True)
		copy = post("labels.repeat_one", {"job": all_labels["job"], "sku": primary, "key": _key()})
		assert copy["copies"] == 1
		repeated = get("labels.details", job=copy["job"])["rows"][0]
		assert repeated["code"] == upc and repeated["sku"] == primary
		assert _pdf(owner, copy["job"])[0] == _pdf(owner, copy["job"])[0]
		print("PASS 12 historical reprint", flush=True)

		_rpc(cashier, ORIGIN, "cashier.open_shift", {"opening": 0})
		bill = _rpc(cashier, ORIGIN, "cashier.sale", basket(primary))["sale"]
		stock = _bin(primary, STORES[0])
		old_pdf = _pdf(owner, copy["job"])[0]
		_rpc(owner, ORIGIN, "catalog.prices", {"company": COMPANY, "price_list": PRICE_LIST,
			"skus": [primary], "price": 4500})
		new = print_job([{"sku": primary, "copies": 1, "code": code}], kind="price",
			settings={**DEFAULTS, "template": "58x40", "show_store": True})
		assert get("labels.details", job=new["job"])["rows"][0]["price"] == 4500
		assert get("labels.details", job=copy["job"])["rows"][0]["price"] == 3900
		assert _pdf(owner, copy["job"])[0] == old_pdf and _bin(primary, STORES[0]) == stock
		assert frappe.db.get_value("Sales Invoice", bill, "grand_total") == 3900
		print("PASS 13 new price, historical price and ledgers", flush=True)
		docs["price-58x40"] = {"job": new["job"], "width": 58, "height": 40,
			"rows": get("labels.details", job=new["job"])["rows"]}
		fifty = print_job([{"sku": other, "copies": 1, "code": ""}], settings={**DEFAULTS, "template": "50x30"})
		docs["label-50x30"] = {"job": fifty["job"], "width": 50, "height": 30,
			"rows": get("labels.details", job=fifty["job"])["rows"]}
		proof_codes = []
		ean13 = "2" + str(int(tag, 16)).zfill(11)
		ean8 = str(int(tag, 16) % 10_000_000).zfill(7)
		upce = "0" + str(int(tag, 16) % 10_000).zfill(4) + "15"
		for variant, vendor, fmt in ((other, ean13 + _check_digit(ean13), "EAN-13"),
			(skus[2], ean8 + _check_digit(ean8), "EAN-8"),
			(skus[3], upce + _check_digit(expand_upce(upce + "0")[:-1]), "UPC-E")):
			post("barcodes.supplier_code", {"sku": variant, "code": vendor, "format": fmt, "preferred": False})
			assert get("barcodes.lookup", store=stores[0], code=vendor, purpose="purchase")["name"] == variant
			if fmt == "UPC-E":
				assert get("barcodes.lookup", store=stores[0], code="0" + expand_upce(vendor),
					purpose="purchase")["name"] == variant
			proof_codes.append({"sku": variant, "copies": 1, "code": vendor})
		vendor = print_job(proof_codes, settings={**DEFAULTS, "template": "a4", "orientation": "portrait"})
		docs["supplier-formats-a4"] = {"job": vendor["job"], "width": 210, "height": 297,
			"rows": get("labels.details", job=vendor["job"])["rows"]}
		post("labels.prepare", {"store": stores[0], "receipt": "", "kind": "label", "items": line,
			"settings": {**DEFAULTS, "template": "custom", "width": 30, "orientation": "portrait"},
			"key": _key()}, 400)

		for filename, doc in docs.items():
			data, _ = _pdf(owner, doc["job"])
			(directory / (filename + ".pdf")).write_bytes(data)
		manifest = {name: {"width": doc["width"], "height": doc["height"],
			"codes": dict(Counter(code for row in doc["rows"] for code in [row["code"]] * row["copies"])),
			"formats": {row["code"]: row["format"] for row in doc["rows"]}} for name, doc in docs.items()}
		(directory / "labels-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
		get("labels.items", store=stores[0], sku="", model="", category="", query=upc, receipt=first, status="present", page=1)
		_rpc(owner, ORIGIN, "barcodes.lookup", query={"company": COMPANY, "store": stores[0],
			"purpose": "purchase", "code": "unknown" + tag}, code=404)
		_, path = _pdf(owner, new["job"])
		for target in (path, "/retail-labels", "/api/resource/Retail%20Label%20Job",
			"/api/resource/Purchase%20Receipt/" + first):
			reply = cashier.get(ORIGIN + target, timeout=25)
			assert reply.status_code == 403 and not reply.content.startswith(b"%PDF-")
		for method, data in (("barcodes.generate", request), ("barcodes.supplier_code", {"company": COMPANY, **alt}),
			("labels.save_settings", {"company": COMPANY, "settings": DEFAULTS})):
			reply = cashier.post(ORIGIN + "/api/method/retail_management." + method, json=data, timeout=25)
			assert reply.status_code == 403 and "Traceback" not in reply.text
		_rpc(owner, ORIGIN, "labels.details", query={"company": "Другая организация", "job": new["job"]}, code=403)
		print("PASS 18 unknown code via RPC; 19 cashier and company boundary", flush=True)
		return {"replay": request, "result": result, "upc": upc, "primary": primary, "receipt": first}


def verify_restart(path):
	require_demo()
	assert str(path).startswith("/tmp/stage09-")
	data = json.loads(Path(path).read_text(encoding="utf-8"))
	with accounts() as passwords, ExitStack() as stack:
		owner = _auth(stack, passwords, OWNER, "retail-owner", "Управление магазином")
		assert _rpc(owner, ORIGIN, "barcodes.generate", data["replay"]) == data["result"]
		print("PASS 02 stable barcode after HTTP restart")
