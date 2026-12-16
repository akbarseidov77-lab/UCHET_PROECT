"""Owner workflow over the standard ERPNext catalog, price and stock records."""

import re
import unicodedata
from collections import defaultdict

import frappe
from frappe.model.naming import make_autoname
from frappe.query_builder import Order
from frappe.query_builder.functions import IfNull, Lower, Sum
from frappe.utils import getdate

from erpnext.controllers.item_variant import create_variant
from erpnext.stock.get_item_details import get_item_price, get_prices_fitting_packing_unit
from retail_management import staff
from retail_management.cashier import _endpoint, _fail, _fields, _money, _posting_permissions, _text
from retail_management.catalog_photos import approved_urls, change
from retail_management.catalog_schema import ALIASES, ARCHIVED, ATTRIBUTES, LEGACY, SEASON
from retail_management.store_model import STORE
from retail_management.stores import _retail_prices

PAGE = 40
MAX_SELECTED = 100
ITEM_FIELDS = ("name", "item_name", "item_group", "variant_of", "has_variants", "stock_uom",
	"image", "disabled", ARCHIVED, SEASON, LEGACY, "brand", "creation", "modified")


def _input(value, limit, *, optional=False):
	if not isinstance(value, str) or len(value) > limit or any(
		unicodedata.category(char) in ("Cc", "Cf") and char not in "\n\t" for char in value
	):
		_fail("invalid_fields", "Проверьте заполнение полей.")
	value = unicodedata.normalize("NFC", value).strip()
	if not value and not optional:
		_fail("invalid_fields", "Заполните обязательные поля.")
	return value


def _normalized(value):
	return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _attribute(value):
	value = " ".join(_input(value, 100).split())
	if len(value) > 60:
		_fail("invalid_attribute", "Название размера или цвета должно содержать до 60 символов.")
	return value


def _locked(doctype, name):
	if not frappe.db.get_value(doctype, name, "name", for_update=True):
		_fail("not_found", "Запись не найдена.", 404)
	return frappe.get_doc(doctype, name)


def _dictionary_lock():
	# Updating the locked row also invalidates a concurrent repeatable-read snapshot.
	lock = ATTRIBUTES[0]
	frappe.db.get_value("Item Attribute", lock, "name", for_update=True)
	frappe.db.set_value("Item Attribute", lock, "modified", frappe.utils.now_datetime(), update_modified=False)


def _ensure_values(name, values):
	doc = _locked("Item Attribute", name)
	by_normal = defaultdict(list)
	for row in doc.item_attribute_values:
		by_normal[_normalized(row.attribute_value)].append(row.attribute_value)
	used = {row.abbr for row in doc.item_attribute_values}
	added = False
	index = 1
	for value in values:
		normal = _normalized(value)
		if len(by_normal[normal]) > 1:
			if value in by_normal[normal]:
				continue
			_fail("ambiguous_attribute", "Найдены разные существующие значения. Выберите точное название.", 409)
		if not by_normal[normal]:
			while f"R{index:04d}" in used:
				index += 1
			abbr = f"R{index:04d}"
			used.add(abbr)
			doc.append("item_attribute_values", {"attribute_value": value, "abbr": abbr})
			by_normal[normal] = [value]
			added = True
	if added:
		doc.save(ignore_permissions=True)
	return {value: value if value in by_normal[_normalized(value)] else by_normal[_normalized(value)][0]
		for value in values}


def _category(name):
	doc = _locked("Item Group", _text(name))
	if doc.get(ARCHIVED):
		_fail("category_archived", "Выберите действующую категорию.", 409)
	return doc.name


def _codes(value):
	if not isinstance(value, list) or not 1 <= len(value) <= MAX_SELECTED:
		_fail("invalid_selection", "Выберите от 1 до 100 позиций.")
	names = [_text(code) for code in value]
	if len(set(names)) != len(names):
		_fail("invalid_selection", "Позиции в запросе должны быть уникальными.")
	return sorted(names)


def _save(doc):
	# Catalog operations manage affected variants explicitly in the same transaction.
	if doc.doctype == "Item" and doc.has_variants:
		doc.flags.dont_update_variants = True
	return doc.save(ignore_permissions=True)


def _company(name):
	name = _text(name)
	if name not in staff._companies():
		_fail("forbidden", "Организация недоступна.", 403)
	return name


def _lists(company):
	used = frappe.get_all("POS Profile", filters={"company": company, "disabled": 0}, pluck="selling_price_list")
	return frappe.get_all("Price List", filters={"name": ["in", used], "selling": 1, "enabled": 1,
		"currency": frappe.db.get_value("Company", company, "default_currency")},
		fields=["name", "currency"], order_by="name")


def _scope(fields):
	company = _company(fields["company"])
	stores = frappe.get_all(STORE, filters={"company": company}, fields=["name", "store_name", "warehouse"],
		order_by="store_name, name")
	if fields.get("store"):
		stores = [store for store in stores if store.name == fields["store"]]
		if not stores:
			_fail("forbidden", "Торговая точка недоступна.", 403)
	lists = {row.name: row for row in _lists(company)}
	selected = fields.get("price_list")
	if selected and selected not in lists:
		_fail("forbidden", "Розничный прайс-лист недоступен.", 403)
	return company, stores, lists.get(selected) or next(iter(lists.values()), None)


@_endpoint("GET")
def options(**fields):
	_fields(fields, ("company",))
	company = _company(fields["company"]) if fields["company"] else None
	companies = staff._companies()
	company = company or companies[0]
	groups = frappe.get_all("Item Group", fields=["name", "parent_item_group", "lft", "rgt", ARCHIVED],
		order_by="lft")
	attrs = frappe.get_all("Item Attribute Value", filters={"parent": ["in", sum(ALIASES, ())]},
		fields=["parent", "attribute_value"], order_by="attribute_value")
	return {"company": company, "companies": companies, "categories": groups,
		"stores": frappe.get_all(STORE, filters={"company": company}, fields=["name", "store_name"], order_by="store_name"),
		"prices": _lists(company),
		"attributes": {kind: sorted({row.attribute_value for row in attrs if row.parent in names})
			for kind, names in zip(("size", "color"), ALIASES, strict=True)}}


@_endpoint("POST", retry=True)
def attribute(**fields):
	_fields(fields, ("kind", "value"))
	staff._companies()
	if fields["kind"] not in ("size", "color"):
		_fail("invalid_attribute", "Выберите размер или цвет.")
	_dictionary_lock()
	value = _attribute(fields["value"])
	kind = ATTRIBUTES[0 if fields["kind"] == "size" else 1]
	return {"value": _ensure_values(kind, [value])[value]}


@_endpoint("POST", retry=True)
def category(**fields):
	_fields(fields, ("category", "label", "parent", "archived"))
	staff._companies()
	_dictionary_lock()
	label = _input(fields["label"], 120)
	if type(fields["archived"]) is not bool:
		_fail("invalid_fields", "Укажите состояние категории.")
	old = fields["category"]
	parent = fields["parent"]
	if parent:
		_category(parent)
	if not old:
		if not parent or fields["archived"]:
			_fail("invalid_category", "Выберите родительскую категорию для новой позиции.")
		if frappe.db.exists("Item Group", label):
			_fail("duplicate_category", "Категория с таким названием уже существует.", 409)
		doc = _save(frappe.get_doc({"doctype": "Item Group", "item_group_name": label,
			"parent_item_group": parent, "is_group": 1}))
		return {"category": doc.name}
	doc = _locked("Item Group", _text(old))
	if not doc.parent_item_group or not parent:
		_fail("invalid_category", "Корневую категорию изменить нельзя.")
	if parent == old:
		_fail("invalid_category", "Категория не может быть собственной родительской категорией.")
	if fields["archived"]:
		descendants = frappe.get_all("Item Group", filters={"lft": [">=", doc.lft], "rgt": ["<=", doc.rgt]},
			fields=["name", ARCHIVED])
		if any(row.name != old and not row.get(ARCHIVED) for row in descendants) or frappe.db.exists(
			"Item", {"item_group": ["in", [row.name for row in descendants]], ARCHIVED: 0, "disabled": 0}
		):
			_fail("category_used", "В категории остались действующие товары или подкатегории.", 409)
	if label != old:
		if frappe.db.exists("Item Group", label):
			_fail("duplicate_category", "Категория с таким названием уже существует.", 409)
		with _posting_permissions():
			frappe.rename_doc("Item Group", old, label, merge=False)
		doc = frappe.get_doc("Item Group", label)
	doc.parent_item_group = parent
	doc.set(ARCHIVED, fields["archived"])
	_save(doc)
	return {"category": doc.name}


def stock_unit():
	configured = frappe.defaults.get_global_default("retail_stock_uom")
	for label in (configured, "Штука", "Nos"):
		if label and frappe.db.get_value("UOM", {"name": label, "enabled": 1, "must_be_whole_number": 1}):
			return label
	_fail("configuration", "Настройте целочисленную единицу учёта запасов.", 409)


@_endpoint("POST", retry=True)
def model(**fields):
	_fields(fields, ("model", "label", "category", "description", "brand", "season", "legacy_sku"))
	staff._companies()
	_dictionary_lock()
	group = _category(fields["category"])
	brand = _input(fields["brand"], 100, optional=True)
	if brand and not frappe.db.exists("Brand", brand):
		frappe.get_doc({"doctype": "Brand", "brand": brand}).insert(ignore_permissions=True)
	if fields["model"]:
		doc = _locked("Item", _text(fields["model"]))
		if not doc.has_variants:
			_fail("invalid_model", "Выберите карточку модели.")
	else:
		doc = frappe.get_doc({"doctype": "Item", "item_code": make_autoname("MOD-.########"),
			"stock_uom": stock_unit(), "is_stock_item": 1, "has_variants": 1, "valuation_method": "FIFO",
			"attributes": [{"attribute": name} for name in ATTRIBUTES]})
	previous_group = doc.item_group
	doc.update({"item_name": _input(fields["label"], 120), "item_group": group,
		"description": frappe.utils.sanitize_html(_input(fields["description"], 4000, optional=True)),
		"brand": brand or None, SEASON: _input(fields["season"], 100, optional=True),
		LEGACY: _input(fields["legacy_sku"], 100, optional=True)})
	_save(doc)
	if previous_group and previous_group != group:
		_set_variant_categories([doc.name], group)
	return {"model": doc.name}


def _size_color(template):
	attributes = {row.attribute for row in template.attributes}
	names = [next(iter(attributes.intersection(aliases)), None) for aliases in ALIASES]
	if None in names or len(attributes) != 2:
		_fail("invalid_model", "Модель должна иметь ровно два атрибута — размер и цвет.", 409)
	return names


def _attributes(codes):
	ret = defaultdict(dict)
	if codes:
		for row in frappe.get_all("Item Variant Attribute", filters={"parent": ["in", codes]},
			fields=["parent", "attribute", "attribute_value"]):
			ret[row.parent][row.attribute] = row.attribute_value
	return ret


@_endpoint("POST", retry=True)
def variants(**fields):
	_fields(fields, ("model", "rows"))
	staff._companies()
	_dictionary_lock()
	template = _locked("Item", _text(fields["model"]))
	if not template.has_variants or template.get(ARCHIVED) or template.disabled:
		_fail("invalid_model", "Выберите действующую модель.")
	names = _size_color(template)
	data = fields["rows"]
	if not isinstance(data, list) or not 1 <= len(data) <= MAX_SELECTED:
		_fail("invalid_selection", "Укажите от 1 до 100 сочетаний.")
	rows = []
	for row in data:
		if not isinstance(row, dict) or set(row) != {"size", "color", "sku"}:
			_fail("invalid_variant", "Укажите размер, цвет и при необходимости артикул.")
		sku = _input(row["sku"], 80, optional=True)
		if sku and not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9._-]*", sku):
			_fail("invalid_sku", "Допустимы буквы, цифры, точка, дефис и подчёркивание.")
		rows.append((_attribute(row["size"]), _attribute(row["color"]), sku))
	values = [_ensure_values(attr, [row[index] for row in rows]) for index, attr in enumerate(names)]
	old = frappe.get_all("Item", filters={"variant_of": template.name}, pluck="name")
	existing = {tuple(attrs.get(attr) for attr in names): code for code, attrs in _attributes(old).items()}
	result = []
	item = frappe.qb.DocType("Item")
	for size, color, sku in rows:
		key = (values[0][size], values[1][color])
		if previous := existing.get(key):
			if sku and sku != previous:
				_fail("variant_exists", f"Сочетание уже имеет артикул {previous}.", 409)
			result.append(previous)
			continue
		if sku and (frappe.qb.from_(item).select(item.name).where(Lower(item.name) == sku.lower()).limit(1).run()):
			_fail("duplicate_sku", "Этот артикул уже используется.", 409)
		if not sku:
			while not sku or frappe.db.exists("Item", sku):
				sku = make_autoname("SKU-.########")
		with _posting_permissions():
			doc = create_variant(template.name, dict(zip(names, key, strict=True)))
		doc.item_code = sku
		doc.item_name = f"{template.item_name} · {key[0]} · {key[1]}"
		doc.image = None
		_save(doc)
		existing[key] = doc.name
		result.append(doc.name)
	return {"variants": list(dict.fromkeys(result))}


@_endpoint("POST", retry=True)
def barcodes(**fields):
	_fields(fields, ("sku", "codes"))
	from retail_management.barcode_schema import INTERNAL
	from retail_management.barcodes import INTERNAL_PATTERN, locked_item

	staff._companies()
	doc = locked_item(_text(fields["sku"]))
	if doc.has_variants:
		_fail("invalid_variant", "Штрихкод назначается конкретному товару.")
	codes = fields["codes"]
	if not isinstance(codes, list) or len(codes) > 30:
		_fail("invalid_barcode", "Укажите не более 30 штрихкодов.")
	codes = list(dict.fromkeys(_text(code, 100) for code in codes))
	for code in codes:
		previous = frappe.db.get_value("Item Barcode", {"barcode": code}, "parent")
		if previous and previous != doc.name:
			_fail("barcode_exists", "Этот штрихкод уже закреплён за другим товаром.", 409)
	old = {row.barcode: row for row in doc.barcodes}
	if any(row.get(INTERNAL) and code not in codes for code, row in old.items()):
		_fail("internal_barcode", "Сохраните выданный внутренний штрихкод.", 409)
	if any(INTERNAL_PATTERN.fullmatch(code) and code not in old for code in codes):
		_fail("reserved_code", "Этот диапазон зарезервирован для внутренних штрихкодов.", 409)
	doc.set("barcodes", [old.get(code) or {"barcode": code} for code in codes])
	try:
		_save(doc)
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		_fail("barcode_exists", "Этот штрихкод уже закреплён за другим товаром.", 409)
	return {"codes": codes}


@_endpoint("POST", retry=True)
def photo(**fields):
	_fields(fields, ("sku", "image"))
	staff._companies()
	doc = _locked("Item", _text(fields["sku"]))
	return {"photo": change(doc, fields["image"])}


@_endpoint("POST", retry=True)
def prices(**fields):
	_fields(fields, ("company", "price_list", "skus", "price"))
	_, _, price_list = _scope(fields)
	if not fields["price_list"] or not price_list:
		_fail("configuration", "Выберите утверждённый розничный прайс-лист.", 409)
	amount = _money(fields["price"])
	if amount <= 0:
		_fail("invalid_price", "Цена должна быть больше нуля.")
	docs = [_locked("Item", sku) for sku in _codes(fields["skus"])]
	if any(doc.has_variants or doc.disabled or doc.get(ARCHIVED) for doc in docs):
		_fail("invalid_variant", "Цена назначается действующим товарным вариантам.", 409)
	for doc in docs:
		_set_price(doc, price_list.name, amount)
	return {"count": len(docs)}


def _set_price(doc, price_list, amount):
	rows = get_item_price(frappe._dict(price_list=price_list, uom=doc.stock_uom,
		transaction_date=getdate()), doc.name, limit=None)
	seasonal = set(frappe.get_all("Item Price", filters={"item_code": doc.name, "price_list": price_list,
		"retail_seasonal_basis": ["!=", ""]}, pluck="name"))
	current = get_prices_fitting_packing_unit([row for row in rows if row.name not in seasonal], 1)
	price = _locked("Item Price", current[0].name) if current else frappe.get_doc({
		"doctype": "Item Price", "item_code": doc.name, "price_list": price_list,
		"uom": doc.stock_uom, "valid_from": getdate(),
	})
	if price.price_list_rate != amount or price.is_new():
		price.price_list_rate = amount
		_save(price)

def _set_variant_categories(models, category):
	children = frappe.get_all("Item", filters={"variant_of": ["in", models]}, pluck="name")
	frappe.db.bulk_update("Item", {sku: {"item_group": category} for sku in children})
	for sku in children:
		frappe.clear_document_cache("Item", sku)


def _descendants(docs):
	children = frappe.get_all("Item", filters={"variant_of": ["in", [doc.name for doc in docs if doc.has_variants]]},
		pluck="name")
	return sorted(set(children) | {doc.name for doc in docs})


def _pending(codes):
	for doctype, child in (("Stock Entry", "Stock Entry Detail"), ("Purchase Receipt", "Purchase Receipt Item"),
		("Stock Reconciliation", "Stock Reconciliation Item"), ("Purchase Invoice", "Purchase Invoice Item"),
		("Sales Invoice", "Sales Invoice Item"), ("Delivery Note", "Delivery Note Item"),
		("Purchase Order", "Purchase Order Item"), ("Sales Order", "Sales Order Item")):
		doc, line = frappe.qb.DocType(doctype), frappe.qb.DocType(child)
		condition = doc.docstatus == 0
		if doctype == "Purchase Order":
			condition |= (doc.docstatus == 1) & doc.status.notin(["Closed", "Completed"]) & (line.received_qty < line.qty)
		if doctype == "Sales Order":
			condition |= (doc.docstatus == 1) & doc.status.notin(["Closed", "Completed"]) & (line.delivered_qty < line.qty)
		if (frappe.qb.from_(doc).join(line).on(line.parent == doc.name).select(doc.name)
			.where(line.item_code.isin(codes) & condition).limit(1).run()):
			return True
	return False


@_endpoint("POST", retry=True)
def bulk(**fields):
	_fields(fields, ("action", "skus", "category"))
	staff._companies()
	action = fields["action"]
	if action not in ("category", "archive", "activate"):
		_fail("invalid_action", "Выберите действие с товарами.")
	_dictionary_lock()
	target = _category(fields["category"]) if action == "category" else None
	selection = _codes(fields["skus"])
	docs = [_locked("Item", sku) for sku in selection]
	codes = _descendants(docs)
	if action == "archive":
		item = frappe.qb.DocType("Item")
		(frappe.qb.from_(item).select(item.name).where(item.name.isin(codes))
			.orderby(item.name).for_update().run())
		if frappe.db.get_value("Bin", {"item_code": ["in", codes], "actual_qty": ["!=", 0]},
			"name", for_update=True) or _pending(codes):
			_fail("archive_blocked", "Завершите незакрытые документы и уберите остатки товаров со всех складов.", 409)
	if action == "category":
		for doc in docs:
			doc.item_group = target
			_save(doc)
		_set_variant_categories([doc.name for doc in docs if doc.has_variants], target)
	else:
		categories = frappe.get_all("Item", filters={"name": ["in", codes]}, pluck="item_group")
		if action == "activate" and frappe.db.exists("Item Group", {"name": ["in", categories], ARCHIVED: 1}):
			_fail("category_archived", "Сначала активируйте категорию.", 409)
		for code in codes:
			doc = _locked("Item", code)
			doc.set(ARCHIVED, action == "archive")
			if action == "activate":
				doc.disabled = 0
			_save(doc)
	return {"count": len(codes)}


def _stock_query(codes, stores):
	bin_doc = frappe.qb.DocType("Bin")
	return (frappe.qb.from_(bin_doc).select(bin_doc.item_code, bin_doc.warehouse,
		Sum(bin_doc.actual_qty).as_("qty"), Sum(bin_doc.stock_value).as_("cost"))
		.where(bin_doc.item_code.isin(codes) & bin_doc.warehouse.isin([row.warehouse for row in stores]))
		.groupby(bin_doc.item_code, bin_doc.warehouse))


def _enrich(rows, stores, price_list, *, detail=False):
	codes = [row.name for row in rows if not row.has_variants]
	models = [row.name for row in rows if row.has_variants]
	parents = frappe.get_all("Item", filters={"name": ["in", [row.variant_of for row in rows if row.variant_of]]},
		fields=["name", "image"])
	parent_photos = {row.name: row.image for row in parents}
	photos = approved_urls([*(row.image for row in rows), *parent_photos.values()])
	attrs = _attributes(codes)
	stock = defaultdict(list)
	store_labels = {row.warehouse: row.store_name for row in stores}
	if codes and stores:
		for cell in _stock_query(codes, stores).run(as_dict=True):
			stock[cell.item_code].append({"store": store_labels[cell.warehouse], "qty": cell.qty, "cost": cell.cost})
	if models and stores:
		bin_doc = frappe.qb.DocType("Bin")
		item = frappe.qb.DocType("Item")
		query = (frappe.qb.from_(bin_doc).join(item).on(item.name == bin_doc.item_code)
			.select(item.variant_of, bin_doc.warehouse, Sum(bin_doc.actual_qty).as_("qty"), Sum(bin_doc.stock_value).as_("cost"))
			.where(item.variant_of.isin(models) & bin_doc.warehouse.isin(list(store_labels)))
			.groupby(item.variant_of, bin_doc.warehouse))
		for cell in query.run(as_dict=True):
			stock[cell.variant_of].append({"store": store_labels[cell.warehouse], "qty": cell.qty, "cost": cell.cost})
	rates = _retail_prices([frappe._dict(item_code=row.name, stock_uom=row.stock_uom)
		for row in rows if not row.has_variants], [frappe._dict(selling_price_list=price_list.name)],
		price_list.currency) if price_list else {}
	for row in rows:
		fallback = parent_photos.get(row.variant_of)
		row.photo = next((url for url in (row.image, fallback) if url in photos), None)
		row.own_photo = row.image if row.image in photos else None
		row.pop("image", None)
		attr = attrs[row.name]
		row.size, row.color = (next((attr[name] for name in aliases if name in attr), None) for aliases in ALIASES)
		row.price = rates.get((price_list.name, row.name)) if price_list else None
		cells = stock[row.name]
		row.qty = sum(cell["qty"] for cell in cells)
		row.cost = sum(cell["cost"] for cell in cells) if cells else None
		row.average_stock_cost = row.cost / row.qty if row.qty > 0 and row.cost is not None else None
		row.archived = bool(row.pop(ARCHIVED, 0) or row.disabled)
		if detail:
			row.stock = cells
	return rows


def _filter_products(products, sku, fields, stores):
	for field, names in zip(("size", "color"), ALIASES, strict=True):
		if fields[field]:
			attr = frappe.qb.DocType("Item Variant Attribute")
			matches = (frappe.qb.from_(attr).select(attr.parent).where(attr.attribute.isin(names)
				& (Lower(attr.attribute_value) == _attribute(fields[field]).lower())))
			products = products.where(sku.name.isin(matches))
	if fields["availability"]:
		bin_doc = frappe.qb.DocType("Bin")
		in_stock = frappe.qb.from_(bin_doc).select(bin_doc.item_code).where(
			bin_doc.warehouse.isin([store.warehouse for store in stores]) & (bin_doc.actual_qty > 0))
		if fields["availability"] == "in":
			products = products.where(sku.name.isin(in_stock) if stores else sku.name == "")
		elif fields["availability"] == "out":
			if stores:
				products = products.where(sku.name.notin(in_stock))
		else:
			_fail("invalid_filter", "Выберите допустимый фильтр наличия.")
	return products


@_endpoint("GET")
def listing(**fields):
	_fields(fields, ("company", "store", "price_list", "mode", "query", "category", "model",
		"size", "color", "availability", "status", "sort", "page"))
	_, stores, price_list = _scope(fields)
	return _listing(fields, stores, price_list)


def _listing(fields, stores, price_list):
	page = fields["page"]
	if not re.fullmatch(r"[1-9][0-9]{0,5}", str(page)):
		_fail("invalid_page", "Неверный номер страницы.")
	page = int(page)
	item = frappe.qb.DocType("Item")
	query = frappe.qb.from_(item).select(*(item[name] for name in ITEM_FIELDS)).where(item.is_stock_item == 1)
	mode = fields["mode"]
	if mode not in ("models", "variants"):
		_fail("invalid_filter", "Выберите модели или варианты.")
	query = query.where(item.has_variants == int(mode == "models"))
	if fields["category"]:
		group = frappe.db.get_value("Item Group", _text(fields["category"]), ["lft", "rgt"], as_dict=True)
		if not group:
			_fail("invalid_category", "Категория не найдена.")
		category = frappe.qb.DocType("Item Group")
		query = query.where(item.item_group.isin(frappe.qb.from_(category).select(category.name)
			.where((category.lft >= group.lft) & (category.rgt <= group.rgt))))
	if fields["model"]:
		query = query.where((item.name if mode == "models" else item.variant_of) == _text(fields["model"]))
	status = fields["status"]
	if status == "active":
		query = query.where((IfNull(item[ARCHIVED], 0) == 0) & (item.disabled == 0))
	elif status == "archived":
		query = query.where((item[ARCHIVED] == 1) | (item.disabled == 1))
	elif status:
		_fail("invalid_filter", "Выберите допустимый статус.")
	product = item.as_("catalog_product")
	products = frappe.qb.from_(product).select(product.name if mode == "variants" else product.variant_of)
	products = products.where(IfNull(product.variant_of, "") != "") if mode == "models" else products
	products = _filter_products(products, product, fields, stores)
	if fields["query"]:
		term = _input(fields["query"], 140)
		mask = "%" + term.lower().replace("%", "").replace("_", "") + "%"
		from retail_management.barcodes import registered_parent

		barcode_sku = registered_parent(term) or ""
		def search(row):
			return (Lower(row.name).like(mask) | Lower(row.item_name).like(mask)
				| Lower(row[LEGACY]).like(mask) | (row.name == barcode_sku))

		if mode == "models":
			parent = item.as_("catalog_model")
			matching_models = frappe.qb.from_(parent).select(parent.name).where(search(parent))
			products = products.where(search(product) | product.variant_of.isin(matching_models))
			if any(fields[key] for key in ("availability", "size", "color")):
				query = query.where(item.name.isin(products))
			else:
				query = query.where(search(item) | item.name.isin(products))
		else:
			query = query.where(search(item))
	if any(fields[key] for key in ("availability", "size", "color")) and (mode == "variants" or not fields["query"]):
		query = query.where(item.name.isin(products))
	sort = fields["sort"]
	if sort not in ("name", "sku", "modified"):
		_fail("invalid_filter", "Выберите допустимый порядок сортировки.")
	column = {"name": item.item_name, "sku": item.name, "modified": item.modified}[sort]
	rows = query.orderby(column, order=Order.desc if sort == "modified" else Order.asc).orderby(
		item.name).offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True)
	return {"rows": _enrich(rows[:PAGE], stores, price_list), "page": page, "next": len(rows) > PAGE,
		"currency": price_list.currency if price_list else None}


def _price_history(sku, price_list):
	if not price_list:
		return []
	prices = frappe.get_all("Item Price", filters={"item_code": sku, "price_list": price_list.name},
		fields=["name", "price_list_rate", "creation", "owner"])
	events = frappe.get_all("Version", filters={"ref_doctype": "Item Price", "docname": ["in", [row.name for row in prices]]},
		fields=["docname", "creation", "owner", "data"], order_by="creation asc")
	by_price = defaultdict(list)
	for event in events:
		for name, old, new in frappe.parse_json(event.data).get("changed", []):
			if name == "price_list_rate":
				by_price[event.docname].append({"time": event.creation, "author": event.owner, "old": old, "price": new})
	history = []
	for row in prices:
		changes = by_price[row.name]
		history.extend(changes)
		history.append({"time": row.creation, "author": row.owner, "old": None,
			"price": changes[0]["old"] if changes else row.price_list_rate})
	latest = sorted(history, key=lambda row: row["time"], reverse=True)[:50]
	authors = {row.name: row.full_name for row in frappe.get_all("User",
		filters={"name": ["in", {event["author"] for event in latest}]}, fields=["name", "full_name"])}
	for event in latest:
		event["author_name"] = authors.get(event["author"], event["author"])
	return latest


def _purchase_history(sku, company):
	records = []
	warehouses = {row.warehouse: row.store_name for row in frappe.get_all(STORE,
		filters={"company": company}, fields=["warehouse", "store_name"])}
	for doctype in ("Purchase Receipt", "Purchase Invoice"):
		doc, line = frappe.qb.DocType(doctype), frappe.qb.DocType(doctype + " Item")
		query = (frappe.qb.from_(doc).join(line).on(line.parent == doc.name)
			.select(doc.name, doc.posting_date, doc.posting_time, line.qty, line.stock_qty, line.base_net_rate,
				line.conversion_factor, doc.supplier, doc.supplier_name, line.warehouse, line.base_net_amount)
			.where((doc.docstatus == 1) & (doc.is_return == 0) & (doc.company == company) & (line.item_code == sku)))
		if doctype == "Purchase Invoice":
			query = query.where((doc.update_stock == 1) & (IfNull(line.purchase_receipt, "") == ""))
		for row in query.orderby(doc.posting_date, doc.posting_time, doc.name, order=Order.desc).limit(50).run(as_dict=True):
			records.append({"document": row.name, "type": doctype, "date": row.posting_date,
				"time": row.posting_time, "qty": row.stock_qty, "supplier": row.supplier_name or row.supplier,
				"store": warehouses.get(row.warehouse), "amount": row.base_net_amount,
				"unit_price": row.base_net_rate / row.conversion_factor if row.conversion_factor else None})
	return sorted(records, key=lambda row: (row["date"], str(row["time"]), row["document"]), reverse=True)[:50]


@_endpoint("GET")
def detail(**fields):
	required = ("company", "price_list", "sku")
	_fields(fields, (*required, "variant_page") if "variant_page" in fields else required)
	page = fields.get("variant_page", 1)
	if not re.fullmatch(r"[1-9][0-9]{0,5}", str(page)):
		_fail("invalid_page", "Неверный номер страницы.")
	page = int(page)
	company, stores, price_list = _scope(fields)
	sku = _text(fields["sku"])
	item = frappe.db.get_value("Item", sku, (*ITEM_FIELDS, "description"), as_dict=True)
	if not item:
		_fail("not_found", "Товар не найден.", 404)
	variant_count = frappe.db.count("Item", {"variant_of": sku}) if item.has_variants else 0
	rows = frappe.get_all("Item", filters={"variant_of": sku}, fields=ITEM_FIELDS,
		order_by="name", start=(page - 1) * PAGE, limit=PAGE) if variant_count else []
	card, *rows = _enrich([item, *rows], stores, price_list, detail=True)
	purchases = _purchase_history(sku, company) if not rows and not item.has_variants else []
	return {"item": card, "variants": rows, "purchases": purchases, "variant_count": variant_count,
		"variant_page": page, "variant_next": page * PAGE < variant_count,
		"retail_history": _price_history(sku, price_list) if not item.has_variants else [],
		"barcodes": frappe.get_all("Item Barcode", filters={"parent": sku}, pluck="barcode", order_by="idx"),
		"currency": frappe.db.get_value("Company", company, "default_currency")}
