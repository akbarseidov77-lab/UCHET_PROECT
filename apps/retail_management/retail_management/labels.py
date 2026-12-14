"""Company-scoped label preparation, printing and historical snapshots."""

import base64
import json
from io import BytesIO

import frappe
from PIL import Image, UnidentifiedImageError

from retail_management import barcodes, catalog
from retail_management.barcode_schema import INTERNAL
from retail_management.cashier import _endpoint, _fail, _fields, _text
from retail_management.inventory_views import _page, _products
from retail_management.label_pdf import TEMPLATES, render, render_preview
from retail_management.purchases import _id, _previous, _previous_returns, _qty, _remember, _store
from retail_management.store_model import STORE
from retail_management.stores import _retail_prices

JOB = "Retail Label Job"
SETTINGS = "Retail Label Settings"
PAGE = 40
MAX_COPIES = 500
DEFAULTS = {
	"template": "40x30", "width": 40, "height": 30, "orientation": "landscape", "margin": 1,
	"sheet_margin": 8, "gap": 2, "text_size": 8, "show_store": False, "show_logo": False,
	"show_attributes": True, "show_sku": True, "show_price": True, "position": "bottom", "brand": "",
}


def _settings(value):
	if not isinstance(value, dict) or set(value) != DEFAULTS.keys():
		_fail("invalid_template", "Заполните параметры шаблона.")
	for field, choices in (("template", tuple(TEMPLATES)), ("orientation", ("portrait", "landscape")),
		("position", ("top", "bottom"))):
		if value[field] not in choices:
			_fail("invalid_template", "Выберите допустимый шаблон, ориентацию и расположение кода.")
	for field, low, high in (("width", 30, 160), ("height", 22, 160), ("margin", 0, 10),
		("sheet_margin", 0, 25), ("gap", 0, 15), ("text_size", 6, 14)):
		number = value[field]
		if type(number) not in (float, int) or not low <= number <= high:
			_fail("invalid_template", "Проверьте границы размеров, полей, интервалов и шрифта.")
	if any(type(value[key]) is not bool for key in DEFAULTS if key.startswith("show_")):
		_fail("invalid_template", "Выберите поля, которые печатаются на этикетке.")
	if value["brand"] != "":
		_text(value["brand"], 100)
	return value


@_endpoint("GET")
def options(**fields):
	_fields(fields, ("company",))
	companies = barcodes.companies()
	company = barcodes.company(fields["company"]) if fields["company"] else companies[0]
	return {"companies": companies, "company": company, "templates": TEMPLATES,
		"categories": frappe.get_all("Item Group", pluck="name", order_by="name"),
		"stores": frappe.get_all(STORE, filters={"company": company}, fields=["name", "store_name", "active"],
			order_by="store_name"),
		"settings": json.loads(frappe.db.get_value(SETTINGS, company, "settings_json") or json.dumps(DEFAULTS)),
		"currency": frappe.db.get_value("Company", company, "default_currency"), "max_copies": MAX_COPIES}


@_endpoint("POST", retry=True)
def save_settings(**fields):
	_fields(fields, ("company", "settings"))
	company = barcodes.company(fields["company"])
	value = _settings(fields["settings"])
	frappe.db.get_value("Company", company, "name", for_update=True)
	if frappe.db.exists(SETTINGS, company):
		frappe.db.set_value(SETTINGS, company, "settings_json", json.dumps(value))
	else:
		frappe.get_doc({"doctype": SETTINGS, "company": company, "settings_json": json.dumps(value)}).insert(
			ignore_permissions=True)
	return {"settings": value}


def _point(company, name):
	if not name:
		return None
	return _store(company, name)


def _price_data(company, point, rows):
	filters = {"company": company, "disabled": 0}
	if point:
		filters["name"] = frappe.db.get_value(STORE, point.name, "pos_template")
		profile = frappe.db.get_value("POS Profile", filters, ["selling_price_list"], as_dict=True)
	else:
		price_lists = set(frappe.get_all("POS Profile", filters=filters, pluck="selling_price_list"))
		price_lists.discard(None)
		preferred = frappe.db.get_single_value("Selling Settings", "selling_price_list")
		if len(price_lists) == 1:
			profile = frappe._dict(selling_price_list=next(iter(price_lists)))
		else:
			profile = frappe._dict(selling_price_list=preferred) if preferred in price_lists else None
	currency = frappe.db.get_value("Company", company, "default_currency")
	prices = _retail_prices([frappe._dict(item_code=row.name, stock_uom=row.stock_uom) for row in rows],
		[profile], currency) if profile and profile.selling_price_list and rows else {}
	return ({code: rate for (_, code), rate in prices.items()}, currency)


def _receipt_lines(doc):
	returned = _previous_returns(doc)
	lines = {}
	for row in doc.items:
		cell = lines.setdefault(row.item_code, {"qty": 0, "returned": 0})
		cell["qty"] += row.stock_qty
		cell["returned"] += returned.get(row.name, 0) * row.conversion_factor
	return lines


@_endpoint("GET")
def items(**fields):
	_fields(fields, ("company", "store", "sku", "query", "model", "category", "receipt", "status", "page"))
	company = barcodes.company(fields["company"])
	point = _point(company, fields["store"])
	receipt = fields["receipt"]
	page = _page(fields["page"])
	lines = {}
	if receipt:
		doc, original = barcodes.receipt(company, receipt)
		if point and point.name != original.name:
			_fail("invalid_store", "Поступление относится к другой торговой точке.", 409)
		point = original
		lines = _receipt_lines(doc)
	query, item = _products(fields, active=not bool(receipt or fields["sku"]))
	if lines:
		query = query.where(item.name.isin(list(lines)))
	elif point and not fields["sku"]:
		bin_doc = frappe.qb.DocType("Bin")
		query = query.where(item.name.isin(frappe.qb.from_(bin_doc).select(bin_doc.item_code)
			.where((bin_doc.warehouse == point.warehouse) & (bin_doc.actual_qty > 0))))
	codes = frappe.qb.DocType("Item Barcode")
	found = frappe.qb.from_(codes).select(codes.parent).where(codes.parenttype == "Item")
	internal = found.where(codes[INTERNAL] == 1)
	status = fields["status"]
	if status == "present":
		query = query.where(item.name.isin(found))
	elif status == "absent":
		query = query.where(item.name.notin(found))
	elif status == "no_internal":
		query = query.where(item.name.notin(internal))
	elif status:
		_fail("invalid_filter", "Укажите допустимый статус штрихкода.")
	result = query.select(*(item[field] for field in catalog.ITEM_FIELDS)).orderby(item.name
		).offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True)
	rows = catalog._enrich(result[:PAGE], [], None)
	prices, currency = _price_data(company, point, rows)
	registered = barcodes.grouped([row.name for row in rows])
	for row in rows:
		row.codes = registered[row.name]
		row.preferred = barcodes.preferred(row.codes)
		row.price = prices.get(row.name)
		if info := lines.get(row.name):
			row.received, row.returned = info["qty"], info["returned"]
			net = max(0, info["qty"] - info["returned"])
			row.default_copies = int(net) if net == int(net) else None
	return {"rows": rows, "page": page, "next": len(result) > PAGE, "currency": currency,
		"store": point.name if point else None,
		"receipt_copies": sum(max(0, row["qty"] - row["returned"]) for row in lines.values()) if lines else None}


def _logo(company):
	url = frappe.db.get_value("Company", company, "company_logo")
	if not url:
		return None
	name = frappe.db.get_value("File", {"file_url": url, "attached_to_doctype": "Company",
		"attached_to_name": company, "is_folder": 0}, "name")
	if not name or not url.startswith(("/files/", "/private/files/")):
		_fail("invalid_logo", "Приложите растровый логотип к карточке организации.", 409)
	try:
		content = frappe.get_doc("File", name).get_content()
		if not isinstance(content, bytes) or len(content) > 2_000_000:
			raise ValueError
		with Image.open(BytesIO(content), formats=["PNG", "JPEG", "WEBP"]) as image:
			if image.width * image.height > 4_000_000:
				raise ValueError
			image.thumbnail((256, 96))
			out = BytesIO()
			image.convert("RGBA").save(out, "PNG")
			return base64.b64encode(out.getvalue()).decode("ascii")
	except (ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError):
		_fail("invalid_logo", "Выберите растровый логотип организации до 2 МБ и 4 Мп.", 409)


def _print_lines(company, point, items, receipt_lines):
	if not isinstance(items, list) or not 1 <= len(items) <= MAX_COPIES:
		_fail("invalid_selection", "Выберите позиции для печати.")
	selections = {}
	for row in items:
		if not isinstance(row, dict) or set(row) != {"sku", "copies", "code"}:
			_fail("invalid_rows", "Укажите артикул, тираж и код.")
		sku = _text(row["sku"])
		if sku in selections or (receipt_lines is not None and sku not in receipt_lines):
			_fail("invalid_selection", "Выберите уникальные артикулы из выбранного поступления.")
		selections[sku] = (_qty(row["copies"]), _text(row["code"], 100) if row["code"] else "")
	if sum(quantity for quantity, _ in selections.values()) > MAX_COPIES:
		_fail("print_limit", f"Разделите тираж на задания до {MAX_COPIES} экземпляров.")
	rows = frappe.get_all("Item", filters={"name": ["in", list(selections)], "has_variants": 0, "is_stock_item": 1},
		fields=catalog.ITEM_FIELDS)
	if len(rows) != len(selections):
		_fail("invalid_selection", "Некоторые товары недоступны.")
	prices, currency = _price_data(company, point, rows)
	attributes = catalog._attributes(selections)
	codes = barcodes.grouped(selections)
	products = {row.name: row for row in rows}
	lines = []
	for sku, (copies, value) in selections.items():
		actual = (next((row for row in codes[sku] if row["code"] == value), None)
			if value else barcodes.preferred(codes[sku]))
		if not actual or not actual["format"]:
			_fail("missing_code", f"Для {sku} назначьте пригодный для печати штрихкод.", 409)
		if not receipt_lines and (products[sku].disabled or products[sku].get(catalog.ARCHIVED)):
			_fail("archived", f"Артикул {sku} в архиве. Используйте его задание повторной печати.", 409)
		size, color = (next((attributes[sku][alias] for alias in names if alias in attributes[sku]), None)
			for names in catalog.ALIASES)
		lines.append({"sku": sku, "name": products[sku].item_name, "size": size, "color": color,
			"price": prices.get(sku), "copies": copies, "code": actual["code"], "format": actual["format"]})
	return lines, currency


def _receipt_defaults(info):
	rows = []
	for sku, row in info.items():
		net = max(0, row["qty"] - row["returned"])
		if net != int(net):
			_fail("fractional_receipt", "В поступлении есть дробные количества. Укажите целый тираж по позициям.")
		if net:
			rows.append({"sku": sku, "copies": int(net), "code": ""})
	return rows


def _job(company, value):
	row = frappe.db.get_value(JOB, {"name": _text(value), "company": company},
		["name", "receipt", "owner", "creation", "copies", "snapshot"], as_dict=True)
	if not row:
		_fail("forbidden", "Задание печати недоступно.", 403)
	return row


@_endpoint("POST", retry=True)
def prepare(**fields):
	_fields(fields, ("company", "store", "kind", "receipt", "items", "settings", "key"))
	company = barcodes.company(fields["company"])
	identity = _id(company, fields["key"], "prepare", {key: value for key, value in fields.items() if key != "key"},
		namespace="barcode")
	if prior := _previous(identity):
		return prior
	point = _point(company, fields["store"])
	kind = _text(fields["kind"])
	if kind not in ("label", "price"):
		_fail("invalid_template", "Выберите этикетку или ценник.")
	value = _settings(fields["settings"])
	receipt_lines = None
	if fields["receipt"]:
		receipt, original = barcodes.receipt(company, fields["receipt"])
		if point and point.name != original.name:
			_fail("invalid_store", "Поступление относится к другой торговой точке.", 409)
		point = original
		receipt_lines = _receipt_lines(receipt)
	selected = fields["items"]
	if selected == [] and receipt_lines:
		selected = _receipt_defaults(receipt_lines)
	rows, currency = _print_lines(company, point, selected, receipt_lines)
	branding = value["brand"] or (frappe.db.get_value(STORE, point.name, "store_name") if point else company)
	snapshot = {"rows": rows, "kind": kind, "settings": value, "currency": currency, "brand": branding,
		"logo": _logo(company) if value["show_logo"] else None}
	render(snapshot)
	doc = frappe.get_doc({"doctype": JOB, "company": company, "receipt": fields["receipt"] or None,
		"kind": kind, "template_name": value["template"], "copies": sum(row["copies"] for row in rows),
		"snapshot": json.dumps(snapshot)})
	doc.insert(ignore_permissions=True)
	return _remember(identity, {"job": doc.name, "copies": doc.copies,
		"unpriced": sum(row["copies"] for row in rows if row["price"] is None)})


@_endpoint("GET")
def history(**fields):
	_fields(fields, ("company", "page"))
	company = barcodes.company(fields["company"])
	page = _page(fields["page"])
	rows = frappe.get_all(JOB, filters={"company": company},
		fields=["name", "receipt", "owner", "creation", "kind", "template_name", "copies"],
		order_by="creation desc, name desc", start=(page - 1) * PAGE, page_length=PAGE + 1)
	return {"rows": rows[:PAGE], "next": len(rows) > PAGE}


@_endpoint("GET")
def details(**fields):
	_fields(fields, ("company", "job"))
	job = _job(barcodes.company(fields["company"]), fields["job"])
	snapshot = json.loads(job.pop("snapshot"))
	return {**job, "rows": snapshot["rows"], "currency": snapshot["currency"], "kind": snapshot["kind"]}


@_endpoint("GET")
def pdf(**fields):
	_fields(fields, ("company", "job"))
	job = _job(barcodes.company(fields["company"]), fields["job"])
	frappe.response.update({"type": "download", "filename": f"labels-{job.name}.pdf",
		"content_type": "application/pdf", "display_content_as": "inline",
		"filecontent": render(json.loads(job.snapshot))})


@_endpoint("POST", retry=True)
def repeat_one(**fields):
	_fields(fields, ("company", "job", "sku", "key"))
	company = barcodes.company(fields["company"])
	identity = _id(company, fields["key"], "repeat_one", [fields["job"], fields["sku"]], namespace="barcode")
	if prior := _previous(identity):
		return prior
	original = _job(company, fields["job"])
	snapshot = json.loads(original.snapshot)
	sku = _text(fields["sku"])
	row = next((row for row in snapshot["rows"] if row["sku"] == sku), None)
	if row is None:
		_fail("invalid_selection", "Артикула нет в задании печати.")
	snapshot["rows"] = [{**row, "copies": 1}]
	doc = frappe.get_doc({"doctype": JOB, "company": company, "receipt": original.receipt,
		"kind": snapshot["kind"], "template_name": snapshot["settings"]["template"],
		"copies": 1, "snapshot": json.dumps(snapshot)})
	doc.insert(ignore_permissions=True)
	return _remember(identity, {"job": doc.name, "copies": 1})


@_endpoint("GET")
def preview(**fields):
	_fields(fields, ("company", "job"))
	job = _job(barcodes.company(fields["company"]), fields["job"])
	frappe.local.response_headers["Content-Security-Policy"] = "default-src 'none'; img-src data:"
	frappe.response.update({"type": "download", "filename": f"preview-{job.name}.svg",
		"content_type": "image/svg+xml", "display_content_as": "inline",
		"filecontent": render_preview(json.loads(job.snapshot))})
