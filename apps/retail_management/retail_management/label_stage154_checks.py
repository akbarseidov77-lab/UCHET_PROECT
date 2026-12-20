"""Real HTTP and optical checks on the isolated retail_demo site."""

import base64
import json
import subprocess
from contextlib import ExitStack
from io import BytesIO
from pathlib import Path

import frappe
import zxingcpp
from PIL import Image, ImageDraw, ImageFont

from retail_management import barcodes, checks, finance_checks, label_codes, pos_checks
from retail_management.acceptance import accounts, approved
from retail_management.demo import CASHIERS, COMPANY, MODES, require_demo
from retail_management.labels import DEFAULTS, _split
from retail_management.purchase_checks import _key, _variants
from retail_management.staff_checks import _rpc
from retail_management.store_model import STORE

ORIGIN = "http://127.0.0.1:8324"


def _art(text):
	image = Image.new("RGB", (184, 70), "white")
	draw = ImageDraw.Draw(image)
	draw.rounded_rectangle((3, 3, 181, 67), radius=7, outline="black", width=4)
	draw.text((92, 34), text, anchor="mm", font=ImageFont.truetype("DejaVuSans-Bold.ttf", 22), fill="black")
	sink = BytesIO()
	image.save(sink, format="PNG")
	return base64.b64encode(sink.getvalue()).decode()


def _optical(pdf, matrix, linear, dpi):
	image = Image.open(
		BytesIO(
			subprocess.check_output(
				["pdftoppm", "-f", "1", "-l", "1", "-singlefile", "-r", str(dpi), "-png", str(pdf)]
			)
		)
	)
	decoded = zxingcpp.read_barcodes(image)
	assert any(
		code.format == zxingcpp.BarcodeFormat.Code128 and code.bytes.decode() == linear for code in decoded
	), (pdf.name, dpi, [(code.format, code.bytes) for code in decoded])
	if matrix is not None:
		assert any(
			code.format == zxingcpp.BarcodeFormat.DataMatrix
			and code.bytes == matrix
			and code.symbology_identifier == ("]d2" if b"\x1d" in matrix else "]d1")
			for code in decoded
		), (pdf.name, dpi)


def run(directory):
	require_demo()
	target = Path(directory).resolve()
	assert target.is_relative_to("/tmp") or target.is_relative_to("/workspace/scratch")
	target.mkdir(parents=True, exist_ok=True)
	packs = _split([{"sku": "SYNTHETIC", "copies": 1201, "code": ""}])
	assert [sum(row["copies"] for row in batch) for batch in packs] == [500, 500, 201]
	pos_checks.ORIGIN = ORIGIN
	with accounts() as passwords, ExitStack() as stack:
		owner, left, _, _ = pos_checks._sessions(stack, passwords)
		store = frappe.db.get_value(STORE, {"warehouse": checks.STORES[0]}, "name")

		def post(method, data, code=200):
			return _rpc(owner, ORIGIN, method, data={"company": COMPANY, **data}, code=code)

		def get(method, **data):
			return _rpc(owner, ORIGIN, method, query={"company": COMPANY, **data})

		def prepare(kind, items, *, receipt="", template="58x40", code=200, **fields):
			return post(
				"labels.prepare",
				{
					"store": store,
					"receipt": receipt,
					"items": items,
					"kind": kind,
					"settings": {**DEFAULTS, "template": template},
					"key": _key(),
					**fields,
				},
				code=code,
			)

		def pdf(job, file):
			query = {"company": COMPANY, "job": job["job"]}
			response = owner.get(
				ORIGIN + "/api/method/retail_management.labels.pdf", params=query, timeout=30
			)
			assert response.ok and response.content.startswith(b"%PDF")
			path = target / file
			path.write_bytes(response.content)
			return path

		model, skus = _variants(
			owner,
			ORIGIN,
			"Футболка женская из хлопка с удлинённым рукавом " + _key()[:5],
			("44", "46"),
			"Белый",
		)
		for sku in skus:
			pos_checks._price(owner, sku, 1600)
		supplier = post(
			"suppliers.save",
			{
				"supplier": "",
				"label": "Учебный поставщик " + _key()[:6],
				"supplier_type": "Company",
				"tax_id": "",
				"comment": "",
				"person": "",
				"phone": "",
				"email": "",
				"city": "",
				"address": "",
			},
		)["supplier"]
		receipt = post(
			"purchases.save_receipt",
			{
				"supplier": supplier,
				"store": store,
				"receipt": "",
				"version": "",
				"date": str(frappe.utils.getdate()),
				"delivery_note": "",
				"action": "receive",
				"bill": None,
				"payment": None,
				"items": [{"sku": sku, "qty": i + 4, "price": 800} for i, sku in enumerate(skus)],
				"key": _key(),
			},
		)["receipt"]
		selection = {"scope": "model", "skus": [], "value": model}
		plan = post("barcodes.plan", {"selection": selection})
		linear = post("barcodes.generate", {"selection": selection, "token": plan["token"], "key": _key()})
		first = skus[0]
		before = {row["sku"]: row["code"] for row in linear["rows"]}
		post("label_codes.save_logo", {"kind": "shop", "image": _art("УЧЕБНЫЙ")})
		post("label_codes.save_logo", {"kind": "mark", "image": _art("ТЕСТ GS1")})
		frappe.db.rollback()
		original = finance_checks.migration_snapshot()
		item = [{"sku": first, "copies": 1, "code": ""}]
		jobs = {}
		for template in ("40x30", "58x40", "58x60", "a4"):
			job = jobs[template] = prepare(
				"matrix",
				item if template != "a4" else [],
				receipt=receipt if template == "a4" else "",
				template=template,
			)
			info = get("labels.details", job=job["job"])
			assert info["rows"][0]["code"] == before[first]
			assert info["rows"][0]["color"] == "Белый" and info["rows"][0]["size"] == "44"
			matrix = info["rows"][0]["matrix"]
			path = pdf(job, "matrix-" + template + ".pdf")
			for dpi in (203, 300):
				_optical(path, matrix.encode(), before[first], dpi)
		assert jobs["a4"]["copies"] == 9
		model_job = prepare("matrix", [], template="a4", bulk={"scope": "model", "value": model})
		assert model_job["copies"] == 9
		assert get("labels.details", job=model_job["job"])["rows"][0]["matrix"] == matrix
		price = prepare("plain_price", item)
		plain = pdf(price, "price.pdf")
		text = subprocess.check_output(["pdftotext", str(plain), "-"]).decode()
		assert "Футболка" in text and "1 600,00 ₽" in text
		legacy = pdf(prepare("label", item), "code128.pdf")
		_optical(legacy, None, before[first], 203)
		replay = post("labels.repeat_one", {"job": jobs["a4"]["job"], "sku": first, "key": _key()})
		assert get("labels.details", job=replay["job"])["rows"][0]["matrix"] == matrix
		assert post("barcodes.generate", {"selection": selection, "token": plan["token"], "key": _key()})[
			"rows"
		] == [{**row, "created": False} for row in linear["rows"]]
		print(
			"PASS 203/300 dpi, four layouts, price, Cyrillic, stock and receipt quantities, legacy and repeat",
			flush=True,
		)

		gtin = "0460123456789" + barcodes._check_digit("0460123456789")
		serial = "DEMO(" + _key()[:9] + ")"
		source = f"01{gtin}21{serial}\x1d91DEMO\x1d92" + "X" * 44
		raw = source.encode()
		encoded = base64.b64encode(raw).decode()
		payload = {"store": store, "receipt": receipt, "sku": first, "codes": [encoded], "confirmed": True}
		assert post("label_codes.import_units", payload) == {"inserted": 1, "unchanged": 0}
		assert post("label_codes.import_units", payload) == {"inserted": 0, "unchanged": 1}
		post("label_codes.import_units", {**payload, "sku": skus[1]}, code=409)
		post("label_codes.import_units", {**payload, "codes": [encoded, encoded]}, code=409)
		units = get("label_codes.units", store=store, receipt=receipt, sku=first, page=1)["rows"]
		unit = next(row["name"] for row in units if row["serial"] == serial)
		official = prepare("marked", [], receipt=receipt, units=[unit])
		details = get("labels.details", job=official["job"])["rows"][0]
		assert "marked_payload" not in details and details["copies"] == 1
		path = pdf(official, "private-gs1-test.pdf")
		for dpi in (203, 300):
			_optical(path, raw, before[first], dpi)
		prepare("marked", [], receipt=receipt, units=[unit, unit], code=400)
		post("labels.repeat_one", {"job": official["job"], "sku": first, "key": _key()}, code=400)
		post("labels.repeat_one", {"job": official["job"], "sku": first, "unit": unit, "key": _key()})
		frappe.db.rollback()
		assert frappe.db.get_value(label_codes.UNIT, unit, "payload") == encoded
		assert finance_checks.migration_snapshot() == original
		print(
			"PASS imported GS1 bytes including FNC1 and separators, unique unit, reprint, unchanged ledgers",
			flush=True,
		)

		for code in (matrix, "]d1" + matrix, before[first]):
			card = _rpc(left, ORIGIN, "cashier.lookup", query={"query": code})
			assert card["sku"] == first and (card["size"], card["color"]) == ("44", "Белый")
			for purpose in ("purchase", "transfer"):
				assert get("barcodes.lookup", store=store, code=code, purpose=purpose)["name"] == first
		post(
			"barcodes.supplier_code",
			{"sku": skus[1], "code": matrix, "format": "Code 128", "preferred": False},
			409,
		)
		count = post(
			"inventory.create_count",
			{"store": store, "scope": "selected", "category": "", "skus": [first], "key": _key()},
		)["name"]
		for revision, code in enumerate((matrix, before[first]), 1):
			result = post(
				"inventory.update_count",
				{"count": count, "rows": {}, "add": "", "scan": code, "revision": revision},
			)
			assert result["sku"] == first and result["revision"] == revision + 1
		denied = left.get(
			ORIGIN + "/api/method/retail_management.labels.pdf",
			params={"company": COMPANY, "job": official["job"]},
			timeout=15,
		)
		assert denied.status_code == 403
		denied = left.post(
			ORIGIN + "/api/method/retail_management.label_codes.import_units",
			json={"company": COMPANY, **payload},
			timeout=15,
		)
		assert denied.status_code == 403
		pos_checks._cleanup_shift(left)
		pos_checks._raw(left, "open_shift", {"opening": 0})
		basket = pos_checks._base([(first, 1)], MODES[0])
		sale = pos_checks._raw(left, "sale", approved(left, ORIGIN, basket))
		assert sale["total"] == 1600
		for term in (matrix, before[first]):
			found = _rpc(
				left,
				ORIGIN,
				"adjustments.find",
				query={"text": term, "date": str(frappe.utils.getdate()), "page": 1},
			)["rows"]
			assert any(row["name"] == sale["sale"] for row in found)
		pos_checks._cleanup_shift(left)
		(target / "fixture.json").write_text(
			json.dumps({"sku": first, "matrix": matrix, "store": store, "job": jobs["58x40"]["job"]})
		)
		print(
			"PASS both codes in inventory, purchases, transfers, return search and real POS sale with restricted access",
			flush=True,
		)


def browser(directory):
	from retail_management.demo import OWNER
	from retail_management.staff_checks import _cookie, _session

	require_demo()
	target = Path(directory).resolve()
	assert target.is_relative_to("/tmp") or target.is_relative_to("/workspace/scratch")
	data = json.loads((target / "fixture.json").read_text())
	data["directory"] = str(target)
	data["linear"] = frappe.db.get_value("Item Barcode", {"parent": data["sku"]}, "barcode")
	tag = "WEB" + _key()[:11]
	gtin = "0460123456789" + barcodes._check_digit("0460123456789")
	data.update({"serial": tag, "source": f"01{gtin}21{tag}\x1d93XXXX"})
	with accounts() as passwords:
		for key, user, path, title in (
			("owner", OWNER, "retail-owner", "Управление магазином"),
			("cashier", CASHIERS[0], "retail-cashier", "Рабочее место кассира"),
		):
			with _session() as client:
				_cookie(client, ORIGIN, user, passwords[user], path, title)
				data[key] = client.cookies.get("sid")
		script = Path(__file__).resolve().parents[3] / "ops/retail/check-stage154.cjs"
		subprocess.run(["node", str(script)], input=json.dumps(data), text=True, check=True)
