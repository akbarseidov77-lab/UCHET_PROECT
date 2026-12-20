"""Issue and protect internal codes using the core Item Barcode registry."""

import re
from collections import defaultdict

import frappe
from frappe.model.naming import getseries

from retail_management import catalog, purchase_access
from retail_management.barcode_schema import FORMAT, INTERNAL, PREFERRED, ROLE
from retail_management.cashier import _endpoint, _fail, _fields, _hash, _text
from retail_management.catalog_schema import ARCHIVED
from retail_management.inventory_views import _products
from retail_management import stores
from retail_management.purchases import _id, _previous, _receipt, _receipt_store, _remember, _store

SERIES = "RETAIL-INTERNAL-BARCODE"
INTERNAL_PATTERN = re.compile(r"RT[0-9]{10}", re.IGNORECASE)
FORMATS = {"Code 128": None, "EAN-13": 13, "EAN-8": 8, "UPC-A": 12, "UPC-E": 8}
NATIVE_FORMAT = {"EAN-13": "EAN-13", "EAN-8": "EAN-8", "UPC-A": "UPC-A"}


def companies():
	return purchase_access.companies(ROLE, "Раздел доступен владельцу или уполномоченному сотруднику.")


def company(value):
	name = _text(value)
	if name not in companies():
		_fail("forbidden", "Организация недоступна.", 403)
	return name


def _check_digit(body):
	return str(-sum(int(digit) * (3 if idx % 2 == 0 else 1)
		for idx, digit in enumerate(reversed(body))) % 10)


def expand_upce(code):
	n, a, b, c, d, e, tail, check = code
	if tail in "012":
		return n + a + b + tail + "0000" + c + d + e + check
	if tail == "3":
		return n + a + b + c + "00000" + d + e + check
	if tail == "4":
		return n + a + b + c + d + "00000" + e + check
	return n + a + b + c + d + e + "0000" + tail + check


def compress_upca(code):
	number, maker, product, check = code[0], code[1:6], code[6:11], code[-1]
	if number not in "01":
		return None
	if maker[2:] in ("000", "100", "200") and product.startswith("00"):
		return number + maker[:2] + product[2:] + maker[2] + check
	if maker.endswith("00") and product.startswith("000"):
		return number + maker[:3] + product[3:] + "3" + check
	if maker.endswith("0") and product.startswith("0000"):
		return number + maker[:4] + product[-1] + "4" + check
	if product.startswith("0000") and product[-1] in "56789":
		return number + maker + product[-1] + check
	return None


def valid_code(code, fmt):
	if fmt not in FORMATS or not isinstance(code, str):
		return False
	length = FORMATS[fmt]
	if length is None:
		return bool(re.fullmatch(r"[ -~]{1,60}", code))
	if not re.fullmatch(rf"[0-9]{{{length}}}", code):
		return False
	if fmt == "UPC-E":
		if code[0] not in "01":
			return False
		expanded = expand_upce(code)
		if compress_upca(expanded) != code:
			return False
		code = expanded
	return _check_digit(code[:-1]) == code[-1]


def format_of(row):
	if row.get(FORMAT):
		return row[FORMAT]
	native = row.get("barcode_type")
	if native == "UPC":
		native = "UPC-E" if len(row.barcode) == 8 else "UPC-A"
	if native == "EAN":
		native = "EAN-8" if len(row.barcode) == 8 else "EAN-13"
	if native in FORMATS and valid_code(row.barcode, native):
		return native
	# Legacy codes have no declared print format. Infer checked EAN/UPC codes and
	# render the remaining printable legacy strings in Code 128.
	for fmt in ("EAN-13", "UPC-A", "EAN-8", "Code 128"):
		if valid_code(row.barcode, fmt):
			return fmt
	return None


def _rows(skus, *, lock=False):
	if not skus:
		return []
	table = frappe.qb.DocType("Item Barcode")
	query = (frappe.qb.from_(table).select(table.name, table.parent, table.barcode, table.barcode_type,
		table[INTERNAL], table[PREFERRED], table[FORMAT])
		.where((table.parenttype == "Item") & table.parent.isin(list(skus))).orderby(table.parent, table.idx))
	return (query.for_update() if lock else query).run(as_dict=True)


def grouped(skus):
	result = defaultdict(list)
	for row in _rows(skus):
		result[row.parent].append({"code": row.barcode, "format": format_of(row),
			"internal": bool(row[INTERNAL]), "preferred": bool(row[PREFERRED])})
	return result


def preferred(rows):
	printable = [row for row in rows if row["format"] and valid_code(row["code"], row["format"])]
	return next((row for row in printable if row["preferred"]),
		next((row for row in printable if row["internal"]), printable[0] if printable else None))


def protect_codes(doc, method=None):
	from retail_management.label_codes import MATRIX_CODE

	if doc.is_new() and any(MATRIX_CODE.fullmatch(value or "") for value in (doc.name, doc.item_code)):
		frappe.throw("Этот формат артикула зарезервирован для внутреннего Data Matrix.")
	if not frappe.get_meta("Item Barcode").has_field(INTERNAL):
		return
	previous = {}
	if not doc.is_new():
		frappe.db.get_value("Item", doc.name, "name", for_update=True)
		previous = {row.barcode: row for row in _rows((doc.name,), lock=True)}
	rows = {row.barcode: row for row in doc.barcodes}
	if len(rows) != len(doc.barcodes) or sum(bool(row.get(PREFERRED)) for row in doc.barcodes) > 1:
		frappe.throw("Укажите уникальные коды и не более одного предпочтительного.")
	if doc.get(ARCHIVED) and previous.keys() != rows.keys():
		frappe.throw("Штрихкоды архивного товара сохраняются.")
	if doc.has_variants and any(code not in previous for code in rows):
		frappe.throw("Назначайте штрихкод конкретному варианту.")
	for code, old in previous.items():
		if old[INTERNAL] and (code not in rows or not rows[code].get(INTERNAL)
			or rows[code].get(FORMAT) != old[FORMAT]):
			frappe.throw("Выданный внутренний штрихкод и его формат сохраняются.")
	internal = 0
	for code, row in rows.items():
		old = previous.get(code, {})
		if code not in previous and (MATRIX_CODE.fullmatch(code or "") or "\x1d" in (code or "")):
			frappe.throw("Внутренние Data Matrix и коды маркировки хранятся в отдельном реестре.")
		issued = frappe.flags.retail_barcode_issuance == (doc.name, code)
		if INTERNAL_PATTERN.fullmatch(code or "") and code not in previous and not issued:
			frappe.throw("Этот диапазон зарезервирован для генерации внутренних штрихкодов.")
		if row.get(INTERNAL):
			internal += 1
			if not issued and not old.get(INTERNAL):
				frappe.throw("Внутренний код формируется только штатным действием генерации.")
		elif old.get(INTERNAL):
			frappe.throw("Происхождение внутреннего штрихкода сохраняется.")
		fmt = row.get(FORMAT)
		if fmt and (fmt != old.get(FORMAT) or code not in previous) and not valid_code(code, fmt):
			frappe.throw("Проверьте формат, длину и контрольную цифру штрихкода.")
	if internal > 1:
		frappe.throw("У варианта может быть один внутренний код.")


def receipt(company_name, name):
	doc = _receipt(company_name, name)
	store = _receipt_store(doc)
	if doc.docstatus != 1 or doc.is_return:
		_fail("invalid_receipt", "Выберите проведённое поступление без признака возврата.", 409)
	return doc, store


def _selection(company_name, selection):
	if not isinstance(selection, dict) or set(selection) != {"scope", "skus", "value"}:
		_fail("invalid_selection", "Выберите область генерации.")
	scope = _text(selection["scope"])
	val = selection["value"]
	if scope == "selected":
		return catalog._codes(selection["skus"])
	if scope == "receipt":
		doc, _ = receipt(company_name, val)
		codes = sorted({row.item_code for row in doc.items})
	elif scope in ("model", "category"):
		query, item = _products({scope: _text(val)}, active=True)
		codes = [code for code, in query.select(item.name).orderby(item.name).limit(101).run()]
	else:
		_fail("invalid_selection", "Выберите товары, модель, категорию или поступление.")
	return catalog._codes(codes)


def _plan(company_name, selection):
	skus = _selection(company_name, selection)
	codes = grouped(skus)
	return {"skus": skus, "total": len(skus), "with_codes": sum(bool(codes[sku]) for sku in skus),
		"missing": sum(not any(row["internal"] for row in codes[sku]) for sku in skus), "token": _hash(skus)}


@_endpoint("POST")
def plan(**fields):
	_fields(fields, ("company", "selection"))
	return _plan(company(fields["company"]), fields["selection"])


def locked_item(sku):
	if not frappe.db.get_value("Item", sku, "name", for_update=True):
		_fail("not_found", "Товар не найден.", 404)
	return frappe.get_doc("Item", sku, for_update=True)


def _issue(doc):
	while True:
		number = getseries(SERIES, 10)
		if len(number) != 10:
			_fail("series_exhausted", "Диапазон внутренних штрихкодов исчерпан.", 409)
		code = "RT" + number
		if not frappe.db.get_value("Item Barcode", {"barcode": code}, "name", for_update=True):
			break
	prior = frappe.flags.retail_barcode_issuance
	frappe.flags.retail_barcode_issuance = (doc.name, code)
	try:
		doc.append("barcodes", {"barcode": code, INTERNAL: 1, FORMAT: "Code 128"})
		catalog._save(doc)
	finally:
		frappe.flags.retail_barcode_issuance = prior
	return code


@_endpoint("POST", retry=True)
def generate(**fields):
	_fields(fields, ("company", "selection", "token", "key"))
	name = company(fields["company"])
	identity = _id(name, fields["key"], "generate", [fields["selection"], fields["token"]], namespace="barcode")
	if prior := _previous(identity):
		return prior
	skus = _selection(name, fields["selection"])
	if _hash(skus) != fields["token"]:
		_fail("stale_selection", "Состав списка изменился. Повторите предварительный просмотр.", 409)
	items = [locked_item(sku) for sku in skus]
	results = []
	for doc in items:
		if doc.has_variants or not doc.is_stock_item or doc.disabled or doc.get(ARCHIVED):
			_fail("invalid_variant", "Выберите действующие складские артикулы.", 409)
		row = next((row for row in doc.barcodes if row.get(INTERNAL)), None)
		results.append({"sku": doc.name, "code": row.barcode if row else _issue(doc), "created": not row})
	return _remember(identity, {"rows": results})


@_endpoint("POST", retry=True)
def supplier_code(**fields):
	from retail_management.label_codes import MATRIX_CODE

	_fields(fields, ("company", "sku", "code", "format", "preferred"))
	company(fields["company"])
	doc = locked_item(_text(fields["sku"]))
	if doc.has_variants or not doc.is_stock_item or doc.disabled or doc.get(ARCHIVED):
		_fail("invalid_variant", "Выберите действующий складской артикул.", 409)
	code = _text(fields["code"], 100)
	fmt = _text(fields["format"])
	flag = fields["preferred"]
	if type(flag) is not bool or not valid_code(code, fmt):
		_fail("invalid_barcode", "Проверьте формат, длину и контрольную цифру штрихкода.")
	if INTERNAL_PATTERN.fullmatch(code) or MATRIX_CODE.fullmatch(code):
		_fail("reserved_code", "Этот диапазон зарезервирован для генерации внутренних штрихкодов.", 409)
	existing = frappe.db.get_value("Item Barcode", {"barcode": code}, ["parent", "barcode"], as_dict=True)
	related = registered_parent(code) if not existing else existing.parent
	if (related and related != doc.name) or (existing and existing.barcode != code):
		_fail("barcode_exists", "Штрихкод уже закреплён в каталоге.", 409)
	row = next((row for row in doc.barcodes if row.barcode == code), None)
	if row is None:
		if len(doc.barcodes) >= 31:
			_fail("invalid_barcode", "Достигнут предел кодов для артикула.")
		row = doc.append("barcodes", {"barcode": code})
	row.update({FORMAT: fmt, "barcode_type": NATIVE_FORMAT.get(fmt, "")})
	if flag:
		for item_code in doc.barcodes:
			item_code.set(PREFERRED, item_code is row)
	try:
		catalog._save(doc)
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		_fail("barcode_exists", "Штрихкод уже закреплён в каталоге.", 409)
	return {"code": code}


@_endpoint("POST", retry=True)
def choose_code(**fields):
	_fields(fields, ("company", "sku", "code"))
	company(fields["company"])
	doc = locked_item(_text(fields["sku"]))
	code = _text(fields["code"], 100)
	if not any(row.barcode == code and format_of(row) for row in doc.barcodes):
		_fail("invalid_barcode", "Код печати не принадлежит этому артикулу.")
	for row in doc.barcodes:
		row.set(PREFERRED, row.barcode == code)
	catalog._save(doc)
	return {"code": code}


def registered_parent(code):
	parent = frappe.db.get_value("Item Barcode", {"barcode": code, "parenttype": "Item"}, "parent")
	if parent:
		return parent
	from retail_management.label_codes import alias_parent

	if parent := alias_parent(code):
		return parent
	# Some readers return UPC-A as the equivalent EAN-13 with one extra zero.
	if not frappe.get_meta("Item Barcode").has_field(FORMAT):
		return None
	if code.startswith("0") and valid_code(code, "EAN-13"):
		upca = code[1:]
	elif valid_code(code, "UPC-A"):
		upca = code
	elif valid_code(code, "UPC-E"):
		upca = expand_upce(code)
	else:
		return None
	alternates = ((upca, "UPC-A"), ("0" + upca, "EAN-13"), (compress_upca(upca), "UPC-E"))
	for alternate, expected in alternates:
		if not alternate or alternate == code:
			continue
		row = frappe.db.get_value("Item Barcode", {"barcode": alternate, "parenttype": "Item"},
			["barcode", "parent", "barcode_type", FORMAT], as_dict=True)
		if row and format_of(row) == expected:
			return row.parent
	return None


def scanned_product(code):
	code = _text(code, 100)
	parent = registered_parent(code)
	product = frappe.db.get_value("Item", parent, catalog.ITEM_FIELDS, as_dict=True) if parent else None
	if (not product or product.has_variants or product.disabled or product.get(ARCHIVED)
		or not frappe.db.get_value("Item", parent, "is_stock_item")):
		_fail("unknown_barcode", "Штрихкод не найден среди действующих товаров.", 404)
	return product


@_endpoint("GET")
def lookup(**fields):
	_fields(fields, ("company", "code", "store", "purpose"))
	purpose = _text(fields["purpose"])
	if purpose == "purchase":
		name = purchase_access.company(fields["company"])
	elif purpose == "transfer":
		name = _text(fields["company"])
		if name not in stores._companies():
			_fail("forbidden", "Организация недоступна.", 403)
	else:
		_fail("invalid_action", "Недопустимое действие.")
	item = scanned_product(fields["code"])
	store = _store(name, fields["store"])
	if not store.active:
		_fail("inactive_store", "Торговая точка приостановлена.", 409)
	if purpose == "purchase" and not frappe.db.get_value("Item", item.name, "is_purchase_item"):
		_fail("invalid_variant", "Этот товар недоступен для закупки.", 409)
	if purpose == "transfer":
		qty = frappe.db.get_value("Bin", {"warehouse": store.warehouse, "item_code": item.name}, "actual_qty")
		if not qty or qty < 1:
			_fail("insufficient_stock", "Товара нет в наличии на складе отправителя.", 409)
		item.actual_qty = qty
	product = catalog._enrich([item], [], None)[0]
	return {key: product.get(key) for key in ("name", "item_name", "size", "color", "photo", "actual_qty")}
