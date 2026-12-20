"""Company-scoped label preparation, printing and historical snapshots."""

import base64
import json
from io import BytesIO

import frappe
from PIL import Image, UnidentifiedImageError

from retail_management import barcodes, catalog, label_codes
from retail_management.barcode_schema import INTERNAL
from retail_management.cashier import _endpoint, _fail, _fields, _text
from retail_management.inventory_views import _page, _products
from retail_management.label_pdf import TEMPLATES, render, render_preview, validate_layout
from retail_management.localization import OWNER_ROLE
from retail_management.purchases import _id, _previous, _previous_returns, _qty, _remember, _store
from retail_management.store_model import STORE
from retail_management.stores import _retail_prices

JOB = "Retail Label Job"
SETTINGS = "Retail Label Settings"
PAGE = 40
MAX_COPIES = 500
MAX_BATCH = 5000
KINDS = ("label", "price", "matrix", "marked", "plain_price")
DEFAULTS = {
	"template": "58x40", "width": 58, "height": 40, "orientation": "landscape", "margin": 1,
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
	if any(not isinstance(value[key], bool) for key in DEFAULTS if key.startswith("show_")):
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
		"currency": frappe.db.get_value("Company", company, "default_currency"), "max_copies": MAX_COPIES,
		"can_mark": OWNER_ROLE in frappe.get_roles()}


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
	stock = _stock_copies(point, [row.name for row in rows]) if point and not lines else {}
	for row in rows:
		row.codes = registered[row.name]
		row.preferred = barcodes.preferred(row.codes)
		row.price = prices.get(row.name)
		if info := lines.get(row.name):
			row.received, row.returned = info["qty"], info["returned"]
			net = max(0, info["qty"] - info["returned"])
			row.default_copies = int(net) if net == int(net) else None
		elif point:
			qty = stock.get(row.name, 0)
			row.default_copies = int(qty) if qty == int(qty) else None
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


def _print_lines(company, point, items, receipt_lines, kind="label"):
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
	attributes = catalog._attributes(list(selections))
	codes = barcodes.grouped(selections)
	products = {row.name: row for row in rows}
	lines = []
	for sku, (copies, value) in selections.items():
		actual = (next((row for row in codes[sku] if row["code"] == value), None)
			if value else barcodes.preferred(codes[sku]))
		if kind in ("matrix", "marked") and not value:
			actual = next((row for row in codes[sku] if row["internal"]), actual)
		if kind != "plain_price" and (not actual or not actual["format"]):
			_fail("missing_code", f"Для {sku} назначьте пригодный для печати штрихкод.", 409)
		if kind in ("matrix", "marked") and not barcodes.valid_code(actual["code"], "Code 128"):
			_fail("linear", f"Выберите для {sku} код, пригодный для Code 128.", 409)
		if not receipt_lines and (products[sku].disabled or products[sku].get(catalog.ARCHIVED)):
			_fail("archived", f"Артикул {sku} в архиве. Используйте его задание повторной печати.", 409)
		size, color = (next((attributes[sku][alias] for alias in names if alias in attributes[sku]), None)
			for names in catalog.ALIASES)
		lines.append({"sku": sku, "name": products[sku].item_name, "size": size, "color": color,
			"price": prices.get(sku), "copies": copies, "code": actual["code"] if actual and kind != "plain_price" else None,
			"format": "Code 128" if kind in ("matrix", "marked") else actual["format"] if actual else None})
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


def _stock_copies(point, skus):
	if not skus:
		return {}
	return dict(frappe.get_all("Bin", filters={"warehouse": point.warehouse, "item_code": ["in", sorted(set(skus))]},
		fields=["item_code", "actual_qty"], as_list=True))


def _bulk(point, selection):
	if not point or not isinstance(selection, dict) or set(selection) != {"scope", "value"}:
		_fail("bulk", "Для массовой печати выберите торговую точку и область.")
	scope = _text(selection["scope"])
	if scope not in ("model", "category", "stock"):
		_fail("bulk", "Выберите модель, категорию или остаток точки.")
	filters = {} if scope == "stock" else {scope: _text(selection["value"])}
	query, item = _products(filters, active=True)
	bin_doc = frappe.qb.DocType("Bin")
	rows = (query.join(bin_doc).on(bin_doc.item_code == item.name)
		.where((bin_doc.warehouse == point.warehouse) & (bin_doc.actual_qty > 0))
		.select(item.name, bin_doc.actual_qty).orderby(item.name).limit(MAX_BATCH + 1).run())
	if any(qty != int(qty) for _, qty in rows):
		_fail("fractional_stock", "В отборе есть дробные остатки. Укажите целый тираж по позициям.")
	return [{"sku": sku, "copies": int(qty), "code": ""} for sku, qty in rows]


def _split(items):
	if not items:
		_fail("empty", "В отборе нет экземпляров для печати.")
	if sum(row["copies"] for row in items) > MAX_BATCH:
		_fail("print_limit", f"Сократите отбор до {MAX_BATCH} экземпляров за один запуск.")
	groups, current, available = [], [], MAX_COPIES
	for item in items:
		remaining = item["copies"]
		while remaining:
			take = min(available, remaining)
			current.append({**item, "copies": take})
			remaining -= take
			available -= take
			if available == 0:
				groups.append(current)
				current, available = [], MAX_COPIES
	if current:
		groups.append(current)
	return groups


def _marked(company, point, selected, receipt, receipt_lines):
	if (not isinstance(selected, list) or not 1 <= len(selected) <= MAX_COPIES
		or any(not isinstance(key, str) or len(key) != 64 for key in selected)
		or len(set(selected)) != len(selected)):
		_fail("units", "Выберите до 500 разных экземпляров.")
	filters = {"name": ["in", selected], "company": company, "store": point.name}
	if receipt:
		filters["receipt"] = receipt
	units = {row.name: row for row in frappe.get_all(label_codes.UNIT, filters=filters,
		fields=["name", "sku", "payload", "gtin", "serial"])}
	if len(units) != len(selected):
		_fail("units", "Один или несколько экземпляров недоступны в выбранной точке или поступлении.", 403)
	skus = sorted({row.sku for row in units.values()})
	lines, currency = _print_lines(company, point, [{"sku": sku, "copies": 1, "code": ""} for sku in skus],
		receipt_lines, "marked")
	products = {row["sku"]: row for row in lines}
	rows = []
	for key in selected:
		unit = units[key]
		rows.append({**products[unit.sku], "unit": key, "gtin": unit.gtin, "serial": unit.serial,
			"marked_payload": unit.payload})
	return rows, currency


def _job_logo(company, kind, settings):
	if kind == "marked":
		logo = frappe.db.get_value(label_codes.ARTWORK, company, "mark_logo")
		if not logo:
			_fail("logo", "Владелец должен загрузить утверждённую эмблему маркировки.")
		return logo
	if kind == "matrix":
		return frappe.db.get_value(label_codes.ARTWORK, company, "shop_logo") or (
			_logo(company) if settings["show_logo"] else None
		)
	return _logo(company) if settings["show_logo"] else None


def _save_job(company, receipt, snapshot):
	doc = frappe.get_doc({"doctype": JOB, "company": company, "receipt": receipt or None,
		"kind": snapshot["kind"], "template_name": snapshot["settings"]["template"],
		"copies": sum(row["copies"] for row in snapshot["rows"]), "snapshot": json.dumps(snapshot)})
	return doc.insert(ignore_permissions=True)


def _job(company, value):
	row = frappe.db.get_value(JOB, {"name": _text(value), "company": company},
		["name", "receipt", "owner", "creation", "copies", "snapshot", "kind"], as_dict=True)
	if not row:
		_fail("forbidden", "Задание печати недоступно.", 403)
	if row.kind == "marked":
		label_codes.owner(company)
	return row


@_endpoint("POST", retry=True)
def prepare(**fields):
	optional = tuple(field for field in ("bulk", "units") if field in fields)
	_fields(fields, ("company", "store", "kind", "receipt", "items", "settings", "key", *optional))
	company = barcodes.company(fields["company"])
	identity = _id(company, fields["key"], "prepare", {key: value for key, value in fields.items() if key != "key"},
		namespace="barcode")
	if prior := _previous(identity):
		return prior
	point = _point(company, fields["store"])
	kind = _text(fields["kind"])
	if kind not in KINDS:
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
	if not isinstance(selected, list):
		_fail("invalid_selection", "Выберите позиции для печати.")
	if kind == "marked":
		label_codes.owner(company)
		if selected or "bulk" in fields or not point:
			_fail("units", "Укажите точку и конкретные экземпляры.")
		rows, currency = _marked(company, point, fields.get("units"), fields["receipt"], receipt_lines)
		batches = [rows]
	elif "units" in fields:
		_fail("units", "Выберите формат маркировки для печати экземпляров.")
	else:
		if "bulk" in fields:
			if selected or receipt_lines is not None:
				_fail("bulk", "Выберите одну область массовой печати.")
			selected = _bulk(point, fields["bulk"])
		elif selected == [] and receipt_lines:
			selected = _receipt_defaults(receipt_lines)
		packs = _split(selected) if "bulk" in fields or (not fields["items"] and receipt_lines) else [selected]
		batches = []
		for pack in packs:
			rows, currency = _print_lines(company, point, pack, receipt_lines, kind)
			batches.append(rows)
		if kind == "matrix":
			matrix = label_codes.aliases(row["sku"] for group in batches for row in group)
			for group in batches:
				for row in group:
					row["matrix"] = matrix[row["sku"]]
	store_name = frappe.db.get_value(STORE, point.name, "store_name") if point else None
	branding = value["brand"] or store_name or company
	logo = _job_logo(company, kind, value)
	jobs, copies, unpriced = [], 0, 0
	for rows in batches:
		snapshot = {"rows": rows, "kind": kind, "settings": value, "currency": currency,
			"brand": branding, "logo": logo}
		if kind in ("matrix", "marked", "plain_price"):
			snapshot["store_name"] = store_name
		# Validate one print for each distinct layout before recording the full run.
		validate_layout(snapshot)
		doc = _save_job(company, fields["receipt"], snapshot)
		jobs.append({"job": doc.name, "copies": doc.copies})
		copies += doc.copies
		unpriced += sum(row["copies"] for row in rows if row["price"] is None)
	result = {"job": jobs[0]["job"], "copies": copies, "unpriced": unpriced}
	if len(jobs) > 1:
		result["jobs"] = jobs
	return _remember(identity, result)


@_endpoint("GET")
def history(**fields):
	_fields(fields, ("company", "page"))
	company = barcodes.company(fields["company"])
	page = _page(fields["page"])
	filters = {"company": company}
	if OWNER_ROLE not in frappe.get_roles():
		filters["kind"] = ["!=", "marked"]
	rows = frappe.get_all(JOB, filters=filters,
		fields=["name", "receipt", "owner", "creation", "kind", "template_name", "copies"],
		order_by="creation desc, name desc", start=(page - 1) * PAGE, page_length=PAGE + 1)
	return {"rows": rows[:PAGE], "next": len(rows) > PAGE}


@_endpoint("GET")
def details(**fields):
	_fields(fields, ("company", "job"))
	job = _job(barcodes.company(fields["company"]), fields["job"])
	snapshot = json.loads(job.pop("snapshot"))
	if snapshot["kind"] == "marked":
		for row in snapshot["rows"]:
			row.pop("marked_payload", None)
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
	_fields(fields, ("company", "job", "sku", "key", *(("unit",) if "unit" in fields else ())))
	company = barcodes.company(fields["company"])
	original = _job(company, fields["job"])
	selection = [fields["job"], fields["sku"]]
	if "unit" in fields:
		selection.append(fields["unit"])
	identity = _id(company, fields["key"], "repeat_one", selection, namespace="barcode")
	if prior := _previous(identity):
		return prior
	snapshot = json.loads(original.snapshot)
	sku = _text(fields["sku"])
	if snapshot["kind"] == "marked" and not fields.get("unit"):
		_fail("units", "Выберите точный экземпляр для повторной печати.")
	row = next((row for row in snapshot["rows"] if row["sku"] == sku and
		row.get("unit") == fields.get("unit")), None)
	if row is None:
		_fail("invalid_selection", "Артикула нет в задании печати.")
	snapshot["rows"] = [{**row, "copies": 1}]
	doc = _save_job(company, original.receipt, snapshot)
	return _remember(identity, {"job": doc.name, "copies": 1})


@_endpoint("GET")
def preview(**fields):
	_fields(fields, ("company", "job"))
	job = _job(barcodes.company(fields["company"]), fields["job"])
	frappe.local.response_headers["Content-Security-Policy"] = "default-src 'none'; img-src data:"
	frappe.response.update({"type": "download", "filename": f"preview-{job.name}.svg",
		"content_type": "image/svg+xml", "display_content_as": "inline",
		"filecontent": render_preview(json.loads(job.snapshot))})
