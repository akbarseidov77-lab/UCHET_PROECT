"""Separate SKU aliases and imported GS1 unit codes."""

import base64
import binascii
import re
from io import BytesIO

import frappe
import zxingcpp
from PIL import Image, ImageOps, UnidentifiedImageError

from retail_management import barcodes, staff
from retail_management.cashier import _endpoint, _fail, _fields, _hash, _text
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.catalog_schema import ARCHIVED
from retail_management.purchases import _store

MATRIX = "Retail Matrix Code"
UNIT = "Retail Marked Unit"
ARTWORK = "Retail Label Artwork"
MATRIX_CODE = re.compile(r"UCHET-[A-F0-9]{16}", re.IGNORECASE)
GS1 = re.compile(
	r"01(?P<gtin>[0-9]{14})21(?P<serial>[!-~]{1,20})\x1d"
	r"(?:91(?P<verify>[!-~]{4})\x1d92(?P<signature>[!-~]{1,140})|93(?P<short>[!-~]{1,12}))"
)
MAX_UNITS = 500


def _insert(doctype, name, **values):
	doc = frappe.get_doc({"doctype": doctype, "name": name, **values})
	doc.flags.name_set = True
	doc.insert(ignore_permissions=True)


def owner(company):
	if CASHIER_ROLE in frappe.get_roles() or _text(company) not in staff._companies():
		_fail("forbidden", "Коды маркировки и эмблема доступны владельцу организации.", 403)
	return company


def alias_parent(code):
	# Some scanners include the optional AIM identifier for Data Matrix.
	if code.startswith("]d1"):
		code = code[3:]
	if MATRIX_CODE.fullmatch(code):
		return frappe.db.get_value(MATRIX, {"code": code.upper()}, "sku")
	return None


def aliases(skus):
	if not skus:
		return {}
	# Match lock ordering of ordinary barcode generation. The Item row protects
	# the previously absent alias as well as the existing one.
	result = {}
	for sku in sorted(set(skus)):
		if not frappe.db.get_value("Item", sku, "name", for_update=True):
			_fail("unknown_sku", "Артикул недоступен.", 409)
		code = frappe.db.get_value(MATRIX, {"sku": sku}, "code", for_update=True)
		if not code:
			for attempt in range(100):
				code = "UCHET-" + _hash(["retail-matrix", sku, attempt])[:16].upper()
				if not (
					frappe.db.exists(MATRIX, {"code": code})
					or frappe.db.exists("Item Barcode", {"barcode": code})
					or frappe.db.exists("Item", code)
				):
					break
			else:
				_fail("code_collision", "Не удалось выделить код для артикула.", 409)
			_insert(MATRIX, code, code=code, sku=sku)
		result[sku] = code
	return result


def _decode(encoded, maximum):
	if not isinstance(encoded, str) or len(encoded) > ((maximum + 2) // 3) * 4:
		raise ValueError
	data = base64.b64decode(encoded, validate=True)
	if not data or len(data) > maximum:
		raise ValueError
	return data


def _gs1(raw):
	try:
		match = GS1.fullmatch(raw.decode("ascii"))
	except UnicodeError:
		match = None
	if not match or barcodes._check_digit(match["gtin"][:-1]) != match["gtin"][-1]:
		_fail("gs1_structure", "Нужен исходный GS1 Data Matrix с GTIN, серийным номером и разделителями GS.")
	return match


def _modules(content, *, gs1=False):
	code = zxingcpp.create_barcode(content, zxingcpp.BarcodeFormat.DataMatrix, gs1=gs1, force_square=True)
	return Image.fromarray(zxingcpp.write_barcode_to_image(code, add_quiet_zones=False)).convert("L")


def _match_gs1(dots, raw):
	padded = ImageOps.expand(dots, border=2, fill=255)
	image = padded.resize((padded.width * 4, padded.height * 4), Image.Resampling.NEAREST)
	read = zxingcpp.read_barcode(image, formats=zxingcpp.BarcodeFormat.DataMatrix)
	return read and read.bytes == raw and read.symbology_identifier == "]d2"


def symbol(raw, *, official=False):
	if official:
		match = _gs1(raw)
		fields = [("01", match["gtin"]), ("21", match["serial"])]
		fields += (
			[("91", match["verify"]), ("92", match["signature"])]
			if match["verify"]
			else [("93", match["short"])]
		)
		# The encoder accepts both separator conventions. Choose one that leaves
		# parentheses or brackets in the data untouched, then check the raw result.
		for left, right in ("()", "[]"):
			try:
				dots = _modules("".join(f"{left}{ai}{right}{value}" for ai, value in fields), gs1=True)
				if dots.width == dots.height and _match_gs1(dots, raw):
					return dots
			except (ValueError, RuntimeError):
				continue
	else:
		try:
			dots = _modules(raw)
			if dots.width == dots.height:
				return dots
		except (ValueError, RuntimeError):
			pass
	_fail("matrix", "Не удалось построить квадратный Data Matrix с сохранением исходных данных.")


def _normalize_logo(encoded):
	try:
		data = _decode(encoded, 2_000_000)
		with Image.open(BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as image:
			if image.width * image.height > 4_000_000 or getattr(image, "n_frames", 1) != 1:
				raise ValueError
			image.thumbnail((400, 180))
			rgba = ImageOps.exif_transpose(image).convert("RGBA")
			background = Image.new("RGBA", rgba.size, "white")
			background.alpha_composite(rgba)
			output = BytesIO()
			background.convert("L").point(lambda value: 255 if value >= 155 else 0, "1").save(output, "PNG")
			return base64.b64encode(output.getvalue()).decode("ascii")
	except (ValueError, OSError, binascii.Error, UnidentifiedImageError, Image.DecompressionBombError):
		_fail("logo", "Выберите статичный PNG, JPEG или WebP до 2 МБ и 4 Мп.")


@_endpoint("POST", retry=True)
def save_logo(**fields):
	_fields(fields, ("company", "kind", "image"))
	company = owner(fields["company"])
	column = {"shop": "shop_logo", "mark": "mark_logo"}.get(_text(fields["kind"]))
	if not column:
		_fail("logo", "Выберите назначение эмблемы.")
	image = _normalize_logo(fields["image"]) if fields["image"] is not None else None
	frappe.db.get_value("Company", company, "name", for_update=True)
	row = frappe.db.get_value(ARTWORK, company, ["shop_logo", "mark_logo"], as_dict=True, for_update=True)
	if row:
		other = "mark_logo" if column == "shop_logo" else "shop_logo"
		if image and image == row[other]:
			_fail("logo", "Укажите разные изображения для магазина и маркировки.")
		frappe.db.set_value(ARTWORK, company, column, image)
	else:
		_insert(ARTWORK, company, company=company, **{column: image})
	return {"saved": bool(image)}


@_endpoint("POST", retry=True)
def import_units(**fields):
	_fields(fields, ("company", "store", "receipt", "sku", "codes", "confirmed"))
	company = owner(fields["company"])
	store = _store(company, fields["store"])
	sku = _text(fields["sku"])
	codes = fields["codes"]
	if fields["confirmed"] is not True or not isinstance(codes, list) or not 1 <= len(codes) <= MAX_UNITS:
		_fail("units", "Выберите до 500 полученных кодов и подтвердите их источник.")
	item = barcodes.locked_item(sku)
	if item.has_variants or item.disabled or item.get(ARCHIVED) or not item.is_stock_item:
		_fail("sku", "Укажите действующий складской SKU.")
	receipt = None
	if fields["receipt"]:
		receipt, original = barcodes.receipt(company, fields["receipt"])
		if original.name != store.name or not any(row.item_code == sku for row in receipt.items):
			_fail("receipt", "Поступление должно содержать этот артикул в выбранной точке.")
	plan = {}
	for line, encoded in enumerate(codes, 1):
		try:
			raw = _decode(encoded, 190)
		except (ValueError, binascii.Error):
			_fail("payload", f"Строка {line}. Требуется Base64 исходных байтов маркировки.")
		match = _gs1(raw)
		key = _hash([match["gtin"], match["serial"]])
		if key in plan:
			_fail("duplicate", f"Строка {line}. Экземпляр повторяется в списке.", 409)
		symbol(raw, official=True)
		plan[key] = {
			"company": company,
			"store": store.name,
			"sku": sku,
			"receipt": receipt.name if receipt else None,
			"gtin": match["gtin"],
			"serial": match["serial"],
			"payload": base64.b64encode(raw).decode("ascii"),
		}
	inserted = 0
	for key, values in sorted(plan.items()):
		existing = frappe.db.get_value(UNIT, key, list(values), as_dict=True, for_update=True)
		if existing:
			if any((existing[field] or None) != (value or None) for field, value in values.items()):
				_fail(
					"duplicate",
					"Этот GTIN и серийный номер уже закреплены за экземпляром. Импорт отменён.",
					409,
				)
		else:
			try:
				_insert(UNIT, key, **values)
			except frappe.DuplicateEntryError as error:
				raise frappe.QueryDeadlockError("Concurrent marked-unit import") from error
			inserted += 1
	return {"inserted": inserted, "unchanged": len(plan) - inserted}


@_endpoint("GET")
def units(**fields):
	_fields(fields, ("company", "store", "sku", "receipt", "page"))
	from retail_management.inventory_views import _page

	company = owner(fields["company"])
	store = _store(company, fields["store"])
	page = _page(fields["page"])
	filters = {"company": company, "store": store.name}
	for key in ("sku", "receipt"):
		if fields[key]:
			filters[key] = _text(fields[key])
	rows = frappe.get_all(
		UNIT,
		filters=filters,
		fields=["name", "sku", "gtin", "serial", "receipt"],
		order_by="sku, name",
		start=(page - 1) * 40,
		limit=41,
	)
	return {"rows": rows[:40], "next": len(rows) > 40}
