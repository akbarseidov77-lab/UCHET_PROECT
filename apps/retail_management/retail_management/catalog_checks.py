"""Synthetic catalog acceptance. Run only on a dedicated site with retail_demo."""

import base64
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from io import BytesIO
from secrets import token_urlsafe
from threading import Barrier
from time import perf_counter
from uuid import uuid4

import frappe
from PIL import Image
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from frappe.utils import now_datetime
from frappe.utils.password import update_password

from retail_management.acceptance import accounts, basket
from retail_management.catalog_schema import ATTRIBUTES
from retail_management.checks import STORES, SUPPLIER, balance, receive, run as fifo
from retail_management.demo import ADMIN, CASHIERS, COMPANY, MODES, OWNER, PRICE_LIST, ensure, require_demo
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import STORE


def _photo(color):
	output = BytesIO()
	Image.new("RGB", (300, 240), color).save(output, "PNG")
	return base64.b64encode(output.getvalue()).decode()


def _filters(**updates):
	return {"company": COMPANY, "price_list": PRICE_LIST, "mode": "variants", "query": "", "category": "",
		"model": "", "size": "", "color": "", "store": "", "availability": "", "status": "",
		"sort": "sku", "page": 1, **updates}


def _detail(owner, origin, sku):
	return _rpc(owner, origin, "catalog.detail", query={"company": COMPANY, "price_list": PRICE_LIST, "sku": sku})


def _parallel(clients, origin, method, payloads):
	start = Barrier(2)

	def submit(client, payload):
		start.wait(timeout=10)
		response = client.post(f"{origin}/api/method/retail_management.{method}", json=payload, timeout=45)
		return response.status_code, response.json().get("message")

	with ThreadPoolExecutor(max_workers=2) as pool:
		jobs = [pool.submit(submit, client, payload) for client, payload in zip(clients, payloads, strict=True)]
		return [job.result() for job in jobs]


def _create_group(owner, origin, label, parent):
	return _rpc(owner, origin, "catalog.category",
		{"category": "", "label": label, "parent": parent, "archived": False})["category"]


def run(port=8304):
	require_demo()
	assert type(port) is int and port in (8300, 8302, 8304)
	origin = f"http://127.0.0.1:{port}"
	fifo_result = fifo()
	root = frappe.db.get_value("Item Group", {"parent_item_group": ["is", "not set"]})
	tag = uuid4().hex[:8]
	with accounts() as passwords, ExitStack() as stack:
		owner, other, cashier, tech = [stack.enter_context(_session()) for _ in range(4)]
		for client in (owner, other):
			_cookie(client, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, origin, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		_cookie(tech, origin, ADMIN, passwords[ADMIN], None, "")
		page = tech.get(origin + "/retail-stores", timeout=20)
		tech.headers["X-Frappe-CSRF-Token"] = re.search(r'<meta name="csrf-token" content="([^"]+)"', page.text).group(1)
		group = _create_group(owner, origin, f"Одежда {tag}", root)
		sub = _create_group(owner, origin, f"Платья {tag}", group)
		model = _rpc(owner, origin, "catalog.model", {"model": "", "label": f"Платье классическое {tag}",
			"category": sub, "brand": "", "season": "Осень", "legacy_sku": f"EXCEL-{tag}", "description": "Тестовая модель"})["model"]
		model_image = _rpc(owner, origin, "catalog.photo", {"sku": model, "image": _photo("maroon")})["photo"]
		assert _detail(owner, origin, model)["item"]["photo"] == model_image
		original = [{"size": size, "color": color, "sku": f"ART-{tag}" if (size, color) == ("42", "Бордовый") else ""}
			for size in ("42", "44", "46") for color in ("Бордовый", "Чёрный")]
		request = {"model": model, "rows": original}
		batches = _parallel([owner, other], origin, "catalog.variants", [request, request])
		assert all(status == 200 for status, _ in batches), batches
		skus = batches[0][1]["variants"]
		assert skus == batches[1][1]["variants"] and len(set(skus)) == 6 and skus[0] == f"ART-{tag}"
		assert _rpc(owner, origin, "catalog.variants", {"model": model,
			"rows": [{"size": " 42 ", "color": " бордовый ", "sku": ""}]})["variants"] == [skus[0]]
		frappe.db.rollback()
		assert frappe.db.count("Item", {"variant_of": model}) == 6
		assert not frappe.db.exists("Bin", {"item_code": ["in", skus]})
		rows = _detail(owner, origin, model)["variants"]
		assert {(row["size"], row["color"]) for row in rows} == {(row["size"], row["color"]) for row in original}
		assert all(row["photo"] == model_image for row in rows)
		photo = _rpc(owner, origin, "catalog.photo", {"sku": skus[0], "image": _photo("black")})["photo"]
		assert photo != model_image and _detail(owner, origin, skus[0])["item"]["photo"] == photo
		assert owner.get(origin + photo, timeout=20).content.startswith(b"\xff\xd8")
		assert _rpc(owner, origin, "catalog.photo", {"sku": skus[0], "image": "PHN2Zy8+"},
			code=400)["error"]["code"] == "bad_photo"
		_rpc(owner, origin, "catalog.photo", {"sku": skus[0], "image": None})
		assert _detail(owner, origin, skus[0])["item"]["photo"] == model_image
		assert _detail(owner, origin, model)["item"]["photo"] == model_image

		renamed = _rpc(owner, origin, "catalog.category", {"category": sub, "label": f"Вечерние платья {tag}",
			"parent": root, "archived": False})["category"]
		assert _detail(owner, origin, model)["item"]["item_group"] == renamed
		_rpc(owner, origin, "catalog.category", {"category": renamed, "label": renamed,
			"parent": root, "archived": True}, code=409)
		assert [row["name"] for row in _rpc(owner, origin, "catalog.listing",
			query=_filters(category=renamed, model=model))["rows"]] == sorted(skus)
		p = {"company": COMPANY, "price_list": PRICE_LIST, "skus": skus, "price": 3900}
		assert _rpc(owner, origin, "catalog.prices", p)["count"] == 6

		first, size44 = skus[0], skus[2]
		codes = ["00" + tag.upper(), f"SECOND-{tag}"]
		assert _rpc(owner, origin, "catalog.barcodes", {"sku": first, "codes": codes})["codes"] == codes
		_rpc(owner, origin, "catalog.barcodes", {"sku": size44, "codes": [codes[0]]}, code=409)
		race = _parallel([owner, other], origin, "catalog.barcodes",
			[{"sku": sku, "codes": [f"RACE-{tag}"]} for sku in (skus[4], skus[5])])
		assert sorted(status for status, _ in race) == [200, 409], race
		for code in codes:
			found = _rpc(cashier, origin, "cashier.lookup", query={"query": code})
			assert found["sku"] == first and found["photo"] == model_image and found["price"] == 3900
		third = _rpc(tech, origin, "stores.create", {"company": COMPANY, "store_name": f"Каталог {tag}",
			"store_code": f"CAT-{tag}", "address": "Синтетический стенд"})["store"]
		frappe.db.rollback()
		store_doc = frappe.get_doc(STORE, third)
		assert frappe.db.exists("Supplier", SUPPLIER)
		receive(first, STORES[0], 3, 1500, "08:15:00")
		receive(size44, STORES[0], 2, 1500, "08:15:00")
		receive(first, STORES[1], 1, 1700, "08:15:00")
		receive(first, store_doc.warehouse, 2, 1800, "08:15:00")
		frappe.db.commit()
		_rpc(cashier, origin, "cashier.open_shift", {"opening": 0})
		first_sale = _rpc(cashier, origin, "cashier.sale", basket(first))
		assert first_sale["total"] == 3900
		frappe.db.rollback()
		assert [balance(code, STORES[0]) for code in (first, size44)] == [2, 2]
		before = _detail(owner, origin, first)
		assert before["item"]["qty"] == 5
		assert len(before["item"]["stock"]) == 3 and {row["unit_price"] for row in before["purchases"]} == {1500, 1700, 1800}
		_rpc(owner, origin, "catalog.prices", {**p, "skus": [first, size44], "price": 4500})
		changed = _detail(owner, origin, first)
		assert before["item"]["cost"] == changed["item"]["cost"] and changed["item"]["price"] == 4500
		assert any(re.sub(r"\D", "", str(row["price"])).startswith("4500")
			and re.sub(r"\D", "", str(row["old"])).startswith("3900")
			and row["author"] == frappe.db.get_value("User", {"email": OWNER}, "name")
			for row in changed["retail_history"] if row["old"] is not None)
		assert _detail(owner, origin, size44)["item"]["price"] == 4500
		assert _detail(owner, origin, skus[1])["item"]["price"] == 3900
		next_sale = _rpc(cashier, origin, "cashier.sale", basket(first))
		frappe.db.rollback()
		assert next_sale["total"] == 4500 and frappe.db.get_value("Sales Invoice", first_sale["sale"], "grand_total") == 3900
		assert frappe.db.count("Item", {"name": first}) == 1

		for query in (tag, first, codes[0], codes[1]):
			results = _rpc(owner, origin, "catalog.listing", query=_filters(query=query, size="42",
				color="бордовый", store=third, availability="in", category=renamed))
			assert [row["name"] for row in results["rows"]] == [first], query
		assert _rpc(owner, origin, "catalog.listing", query=_filters(mode="models", query=codes[1],
			availability="in", store=third))["rows"][0]["name"] == model
		_rpc(owner, origin, "catalog.bulk", {"action": "archive", "skus": [first, skus[1]], "category": ""}, code=409)
		assert not _detail(owner, origin, skus[1])["item"]["archived"]
		_rpc(owner, origin, "catalog.bulk", {"action": "archive", "skus": [skus[1]], "category": ""})
		assert _detail(owner, origin, skus[1])["item"]["archived"]
		_rpc(cashier, origin, "cashier.sale", basket(skus[1]), code=404)
		_rpc(owner, origin, "catalog.bulk", {"action": "activate", "skus": [skus[1]], "category": ""})
		assert not _detail(owner, origin, skus[1])["item"]["archived"]
		historical = skus[3]
		frappe.db.rollback()
		receive(historical, STORES[0], 1, 1500, "08:15:00")
		frappe.db.commit()
		sold = _rpc(cashier, origin, "cashier.sale", basket(historical))["sale"]
		_rpc(owner, origin, "catalog.bulk", {"action": "archive", "skus": [historical], "category": ""})
		frappe.db.rollback()
		refund = make_sales_return(sold).insert().submit()
		frappe.db.commit()
		assert refund.return_against == sold and balance(historical, STORES[0]) == 1
		assert _detail(owner, origin, historical)["item"]["archived"]
		_rpc(owner, origin, "catalog.bulk", {"action": "category", "skus": [model], "category": group})
		assert _detail(owner, origin, model)["item"]["item_group"] == group
		_rpc(owner, origin, "catalog.category", {"category": renamed, "label": renamed,
			"parent": root, "archived": True})
		frappe.db.rollback()
		assert frappe.db.get_value("Item", first, "item_group") == group
		for route in ("/retail-catalog", "/api/resource/Item", "/api/resource/Item%20Price",
			"/api/resource/Supplier", "/api/resource/Stock%20Ledger%20Entry",
			"/api/method/retail_management.catalog.listing", "/api/method/frappe.desk.query_report.run?report_name=Stock+Balance",
			"/api/method/frappe.core.doctype.data_import.data_import.download_template?doctype=Item", "/printview?doctype=Item"):
			assert cashier.get(origin + route, timeout=20).status_code == 403, route
		for method, payload in (("prices", p), ("barcodes", {"sku": first, "codes": []}), ("model", {"model": model})):
			assert cashier.post(f"{origin}/api/method/retail_management.catalog.{method}", json=payload,
				timeout=20).status_code == 403
		_rpc(cashier, origin, "cashier.lookup", query={"query": codes[0], "warehouse": store_doc.warehouse}, code=400)
		assert {key for key in _rpc(cashier, origin, "cashier.lookup", query={"query": first})} == {
			"sku", "name", "category", "photo", "attributes", "barcodes", "price", "currency", "available"}
	return {"model": model, "variants": skus, "pricing": [first_sale["total"], next_sale["total"]],
		"fifo": fifo_result["fifo_sale"], "checks": list(range(1, 15))}


def performance(port=8304, count=5000):
	require_demo()
	assert type(port) is int and port in (8300, 8302, 8304)
	assert type(count) is int and 5000 <= count <= 10000
	tag = f"PERF-{uuid4().hex[:8]}"
	now = now_datetime()
	root = frappe.db.get_value("Item Group", {"parent_item_group": ["is", "not set"]})
	group = ensure("Item Group", {"item_group_name": tag}, parent_item_group=root).name
	columns = ["name", "item_code", "item_name", "item_group", "variant_of", "stock_uom", "is_stock_item",
		"is_sales_item", "has_variants", "disabled", "retail_catalog_archived", "owner", "creation", "modified"]
	names = [f"{tag}-{index:05d}" for index in range(count)]
	models = [f"{tag}-M{index:04d}" for index in range((count + 9) // 10)]
	parent = models[0]
	# Generate only item/attribute fixture rows. Production creation uses ERPNext's Item controller.
	model_rows = [(name, name, name, group, None, "Штука", 1, 1, 1, 0, 0, "Administrator", now, now)
		for name in models]
	variant_rows = [(name, name, f"{tag} Модель {index:05d}", group, models[index // 10],
		"Штука", 1, 1, 0, 0, 0, "Administrator", now, now) for index, name in enumerate(names)]
	frappe.db.bulk_insert("Item", columns, model_rows + variant_rows, chunk_size=250)
	attr_columns = ["name", "parent", "parenttype", "parentfield", "idx", "attribute", "attribute_value"]
	template_attrs = [(uuid4().hex[:14], name, "Item", "attributes", idx, attr, None)
		for name in models for idx, attr in enumerate(ATTRIBUTES, 1)]
	variant_attrs = [(uuid4().hex[:14], name, "Item", "attributes", idx, attr, value)
		for index, name in enumerate(names) for idx, (attr, value) in enumerate(
			zip(ATTRIBUTES, (str(40 + 2 * ((index % 10) // 2)), "Чёрный" if index % 2 == 0 else "Бордовый"), strict=True), 1)]
	frappe.db.bulk_insert("Item Variant Attribute", attr_columns, template_attrs + variant_attrs, chunk_size=250)
	frappe.db.commit()
	origin = f"http://127.0.0.1:{port}"
	timing = {}
	with accounts() as passwords, _session() as owner:
		_cookie(owner, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		for scenario, params in (
			("pagination", _filters(category=group, page=63)), ("search", _filters(query=names[3178])),
			("filter", _filters(category=group, size="42", color="Бордовый")),
		):
			start = perf_counter()
			rows = _rpc(owner, origin, "catalog.listing", query=params)
			timing[scenario] = round((perf_counter() - start) * 1000)
			assert len(rows["rows"]) == (1 if scenario == "search" else 40)
		start = perf_counter()
		card = _detail(owner, origin, parent)
		assert len(card["variants"]) == 10 and card["variant_count"] == 10 and not card["variant_next"]
		timing["model_detail"] = round((perf_counter() - start) * 1000)
	return {"skus": count, "models": len(models), "milliseconds": timing, "condition": "loopback HTTP, authenticated owner, one request per scenario"}


def browser_fixture(path):
	require_demo()
	fixture = {"photo": _photo("maroon")}
	for role, email in (("owner", OWNER), ("cashier", CASHIERS[0])):
		password = "Aa9!" + token_urlsafe(24)
		update_password(frappe.db.get_value("User", {"email": email}, "name"), password)
		fixture[role] = {"email": email, "password": password}
	with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
		json.dump(fixture, output)
	frappe.db.commit()
