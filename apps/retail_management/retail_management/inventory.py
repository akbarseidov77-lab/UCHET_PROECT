"""Outlet inventory operations. Counts record observations; ERPNext owns stock and GL."""

import json

import frappe
from frappe.utils import flt, now_datetime
from erpnext.stock.utils import get_valuation_method
from erpnext.stock.valuation import FIFOValuation

from retail_management import catalog, purchase_access
from retail_management.cashier import _endpoint, _fail, _fields, _hash, _money, _text
from retail_management.catalog_schema import ARCHIVED
from retail_management.inventory_schema import BASIS, KIND, ORIGINAL_DATE, ROLE
from retail_management.purchases import _date, _id, _previous, _qty, _remember, _save, _store
from retail_management.store_model import STORE

COUNT = "Retail Inventory Count"
MINIMUM = "Retail Stock Minimum"
LEDGER = "Stock Ledger Entry"
MAX_COUNT = 5000
WRITE_OFF = {
	"damage": "Повреждение", "defect": "Производственный брак", "stain": "Загрязнение",
	"loss": "Утрата", "shortage": "Недостача", "unfit": "Непригодность для продажи", "other": "Иное",
}


def companies():
	return purchase_access.companies(ROLE, "Раздел доступен владельцу или уполномоченному сотруднику склада.")


def company(value):
	name = _text(value)
	if name not in companies():
		_fail("forbidden", "Организация недоступна.", 403)
	return name


def _active(store):
	if not store.active:
		_fail("inactive_store", "Работа торговой точки приостановлена.", 409)
	if frappe.db.get_single_value("Stock Settings", "allow_negative_stock"):
		_fail("configuration", "Отключите отрицательные остатки в настройках ERPNext.", 409)


def _location(name, store):
	row = _store(name, store, lock=True)
	_active(row)
	return row


def _item(sku, company_name, *, lock=False):
	row = frappe.db.get_value("Item", _text(sku), ["name", "item_group", "stock_uom", "is_stock_item",
		"has_variants", "has_batch_no", "has_serial_no", "disabled", ARCHIVED], as_dict=True, for_update=lock)
	if not row or not row.is_stock_item or row.has_variants:
		_fail("unknown_sku", "Артикул не найден в каталоге складских товаров.")
	if lock and (row.disabled or row[ARCHIVED] or row.has_batch_no or row.has_serial_no
		or get_valuation_method(row.name, company_name) != "FIFO"):
		_fail("unsupported_sku", "Для этого артикула используйте штатный документ ERPNext с его правилами учёта.", 409)
	return row


def _balance(store, sku):
	return frappe.db.get_value("Bin", {"warehouse": store.warehouse, "item_code": sku},
		["actual_qty", "stock_value"], as_dict=True, for_update=True) or frappe._dict(actual_qty=0, stock_value=0)


def _entry(store, company_name, lines, kind, remarks, *, date=None, original=None, basis=None, moment=None):
	incoming = kind in ("opening", "surplus")
	opening = kind == "opening"
	if opening:
		accounts = frappe.get_all("Account", filters={"company": company_name, "account_type": "Temporary",
			"is_group": 0, "disabled": 0}, pluck="name", limit=2)
		account = accounts[0] if len(accounts) == 1 else None
	else:
		account = frappe.db.get_value("Company", company_name, "stock_adjustment_account")
	if not account:
		_fail("configuration", "Настройте счёт начального ввода или счёт складских корректировок организации.", 409)
	purpose = "Material Receipt" if incoming else "Material Issue"
	when = moment or now_datetime()
	doc = frappe.new_doc("Stock Entry").update({
		"company": company_name, "purpose": purpose, "stock_entry_type": purpose,
		"is_opening": "Yes" if opening else "No", "set_posting_time": 1,
		"posting_date": date or when.date(), "posting_time": when.time(),
		"remarks": remarks, KIND: kind, ORIGINAL_DATE: original, BASIS: basis,
	})
	for sku, qty, rate in lines:
		item = _item(sku, company_name, lock=True)
		line = {"item_code": sku, "qty": qty, "uom": item.stock_uom, "stock_uom": item.stock_uom,
			"conversion_factor": 1, "expense_account": account, "cost_center": store.cost_center}
		line["t_warehouse" if incoming else "s_warehouse"] = store.warehouse
		if incoming:
			line.update(basic_rate=rate, set_basic_rate_manually=1)
		doc.append("items", line)
	_save(doc, submit=True)
	return doc.name


def _rate(value):
	value = _money(value)
	if not value:
		_fail("invalid_cost", "Укажите подтверждённую положительную учётную стоимость.")
	return value


def _request(name, fields, operation):
	return _id(name, fields["key"], operation, {key: value for key, value in fields.items() if key != "key"},
		namespace="inventory")


def _basis(store, sku, value):
	reference = _text(value, 120)
	key = _hash([store.name, sku, reference.casefold()])
	if frappe.db.get_value("Stock Entry", {BASIS: key, "docstatus": 1}, "name", for_update=True):
		_fail("duplicate_loss", "Потеря по этому основанию для артикула уже проведена.", 409)
	return key


def _shortage(store, sku, qty, *, bin_row=None):
	bin_row = bin_row if bin_row is not None else _balance(store, sku)
	if qty > bin_row.actual_qty:
		_fail("insufficient_stock", "На складе недостаточно товара.", 409)
	latest = frappe.db.get_value(LEDGER, {"warehouse": store.warehouse, "item_code": sku, "is_cancelled": 0},
		["stock_queue", "stock_value", "qty_after_transaction", "posting_datetime"], as_dict=True,
		order_by="posting_datetime desc, creation desc, name desc", for_update=True)
	if (not latest or not latest.stock_queue or flt(latest.qty_after_transaction - bin_row.actual_qty, 6)
		or flt(latest.stock_value - bin_row.stock_value, 2) or latest.posting_datetime > now_datetime()):
		_fail("valuation_pending", "Проверьте состояние расчёта складской стоимости в ERPNext.", 409)
	queue = FIFOValuation(json.loads(latest.stock_queue))
	queue.remove_stock(qty=qty)
	return flt(latest.stock_value - queue.get_total_stock_and_value()[1], 2)


def _posted_value(documents):
	return flt(sum(frappe.get_all(LEDGER, filters={"voucher_type": "Stock Entry",
		"voucher_no": ["in", documents], "is_cancelled": 0}, pluck="stock_value_difference")), 2)


@_endpoint("POST", retry=True)
def opening(**fields):
	_fields(fields, ("company", "store", "sku", "date", "layers", "comment", "key"))
	name = company(fields["company"])
	identity = _request(name, fields, "opening")
	store = _store(name, fields["store"], lock=True)
	if (result := _previous(identity)) is not None:
		return result
	_active(store)
	sku = _item(fields["sku"], name, lock=True).name
	date = _date(fields["date"])
	comment = _text(fields["comment"], 500)
	layers = fields["layers"]
	if not isinstance(layers, list) or not 1 <= len(layers) <= 50:
		_fail("invalid_layers", "Укажите от 1 до 50 слоёв начального остатка.")
	if frappe.db.get_value(LEDGER, {"warehouse": store.warehouse, "item_code": sku},
		"name", for_update=True):
		_fail("opening_exists", "Для артикула на складе уже есть история движений.", 409)
	prepared = []
	previous_date = None
	for layer in layers:
		if not isinstance(layer, dict) or set(layer) != {"qty", "rate", "original_date"}:
			_fail("invalid_layers", "Проверьте количество, стоимость и дату слоя.")
		original = _date(layer["original_date"]) if layer["original_date"] else None
		if original and (original > date or (previous_date and original < previous_date)):
			_fail("invalid_date", "Расположите известные даты слоёв по возрастанию до даты ввода.")
		previous_date = original or previous_date
		prepared.append((_qty(layer["qty"]), _rate(layer["rate"]), original))
	documents = [_entry(store, name, [(sku, qty, rate)], "opening", comment, date=date, original=original)
		for qty, rate, original in prepared]
	return _remember(identity, {"documents": documents, "value": _posted_value(documents)})


@_endpoint("POST", retry=True)
def preview_writeoff(**fields):
	_fields(fields, ("company", "store", "sku", "qty"))
	name = company(fields["company"])
	store = _location(name, fields["store"])
	sku = _item(fields["sku"], name, lock=True).name
	return {"value": _shortage(store, sku, _qty(fields["qty"]))}


@_endpoint("POST", retry=True)
def writeoff(**fields):
	_fields(fields, ("company", "store", "sku", "qty", "reason", "reference", "comment", "expected_value", "key"))
	name = company(fields["company"])
	identity = _request(name, fields, "writeoff")
	store = _store(name, fields["store"], lock=True)
	if (result := _previous(identity)) is not None:
		return result
	_active(store)
	sku = _item(fields["sku"], name, lock=True).name
	qty = _qty(fields["qty"])
	reason = WRITE_OFF.get(_text(fields["reason"]))
	if not reason:
		_fail("invalid_reason", "Выберите причину списания.")
	reference = fields["reference"]
	basis = _basis(store, sku, reference)
	value = _shortage(store, sku, qty)
	if value != _money(fields["expected_value"]):
		_fail("valuation_changed", "Стоимость списания изменилась. Повторите проверку.", 409)
	document = _entry(store, name, [(sku, qty, None)], "writeoff",
		f"{reason}. {reference}. {_text(fields['comment'], 500)}", basis=basis)
	if _posted_value([document]) != -value:
		_fail("valuation_changed", "Стоимость списания изменилась. Повторите проверку.", 409)
	return _remember(identity, {"documents": [document], "value": value})


def _category(value):
	category = frappe.db.get_value("Item Group", _text(value), ["lft", "rgt"], as_dict=True)
	if not category:
		_fail("invalid_category", "Категория не найдена.")
	group = frappe.qb.DocType("Item Group")
	return (frappe.qb.from_(group).select(group.name).where(
		(group.lft >= category.lft) & (group.rgt <= category.rgt)))


@_endpoint("GET")
def options(**fields):
	_fields(fields, ("company",))
	allowed = companies()
	selected = company(fields["company"]) if fields["company"] else allowed[0]
	return {"companies": allowed, "company": selected,
		"stores": frappe.get_all(STORE, filters={"company": selected},
			fields=["name", "store_name", "active"], order_by="store_name"),
		"categories": frappe.get_all("Item Group", pluck="name", order_by="name"),
		"currency": frappe.db.get_value("Company", selected, "default_currency"), "reasons": WRITE_OFF}


@_endpoint("POST", retry=True)
def create_count(**fields):
	_fields(fields, ("company", "store", "scope", "category", "skus", "key"))
	name = company(fields["company"])
	identity = _request(name, fields, "create_count")
	store = _store(name, fields["store"], lock=True)
	if (result := _previous(identity)) is not None:
		return result
	_active(store)
	scope = _text(fields["scope"])
	category = fields["category"]
	skus = fields["skus"]
	if scope not in ("full", "category", "selected") or bool(category) != (scope == "category"):
		_fail("invalid_scope", "Выберите полную, категорийную инвентаризацию или список артикулов.")
	if not isinstance(skus, list) or len(skus) > MAX_COUNT or bool(skus) != (scope == "selected"):
		_fail("invalid_scope", "Проверьте список артикулов для выбранной области.")
	bin_doc = frappe.qb.DocType("Bin")
	item = frappe.qb.DocType("Item")
	query = (frappe.qb.from_(bin_doc).join(item).on(item.name == bin_doc.item_code)
		.select(bin_doc.item_code, bin_doc.actual_qty)
		.where((bin_doc.warehouse == store.warehouse) & (bin_doc.actual_qty != 0)))
	selected = {_item(sku, name).name for sku in skus}
	if selected:
		query = query.where(bin_doc.item_code.isin(selected))
	if category:
		query = query.where(item.item_group.isin(_category(category)))
	quantities = {row.item_code: row.actual_qty for row in query.limit(MAX_COUNT + 1).for_update().run(as_dict=True)}
	if len(quantities) > MAX_COUNT:
		_fail("count_limit", "Разделите инвентаризацию по категориям.")
	rows = {sku: {"expected": quantities.get(sku, 0), "actual": None, "comment": "", "rate": None}
		for sku in sorted(set(quantities) | selected)}
	doc = frappe.get_doc({"doctype": COUNT, "company": name, "store": store.name, "scope": scope,
		"category": category, "snapshot_at": now_datetime(), "revision": 1, "state": "draft",
		"count_json": json.dumps(rows)})
	doc.insert(ignore_permissions=True)
	return _remember(identity, {"name": doc.name})


def _count(name, count, *, lock=False):
	row = frappe.db.get_value(COUNT, {"name": _text(count), "company": name}, "name", for_update=lock)
	if not row:
		_fail("forbidden", "Инвентаризация недоступна.", 403)
	return frappe.get_doc(COUNT, row, for_update=lock)


def _revision(doc, revision):
	if doc.state != "draft" or type(revision) is not int or doc.revision != revision:
		_fail("stale_draft", "Черновик изменён или завершён. Откройте его заново.", 409)


def _stale(doc, store, skus, *, lock=True):
	if not skus:
		return set()
	sle = frappe.qb.DocType(LEDGER)
	query = (frappe.qb.from_(sle).select(sle.item_code).where((sle.warehouse == store.warehouse)
		& sle.item_code.isin(list(skus)) & ((sle.creation >= doc.snapshot_at) | (sle.modified >= doc.snapshot_at))))
	if lock:
		query = query.for_update()
	return {sku for sku, in query.run()}


@_endpoint("POST", retry=True)
def update_count(**fields):
	_fields(fields, ("company", "count", "revision", "rows", "add", "scan"))
	name = company(fields["company"])
	doc = _count(name, fields["count"])
	store = _location(name, doc.store)
	doc = _count(name, doc.name, lock=True)
	_revision(doc, fields["revision"])
	rows = json.loads(doc.count_json)
	add, scan = fields["add"], fields["scan"]
	if add and scan:
		_fail("invalid_fields", "Выберите ручное добавление или сканирование.")
	if scan:
		from retail_management.barcodes import registered_parent

		add = registered_parent(_text(scan))
		if not add:
			_fail("unknown_barcode", "Штрихкод не найден в каталоге.")
	if add:
		item = _item(add, name)
		if doc.category:
			if item.item_group not in {group for group, in _category(doc.category).run()}:
				_fail("out_of_scope", "Товар находится вне категории этой инвентаризации.")
		if add not in rows:
			if len(rows) >= MAX_COUNT:
				_fail("count_limit", "Достигнут предел строк инвентаризации.")
			if _stale(doc, store, {add}):
				_fail("stock_changed", "По товару были движения. Создайте новый срез для повторного подсчёта.", 409)
			rows[add] = {"expected": _balance(store, add).actual_qty, "actual": None, "comment": "", "rate": None}
	updates = fields["rows"]
	if not isinstance(updates, dict) or not updates.keys() <= rows.keys():
		_fail("invalid_rows", "Некоторые товары отсутствуют в черновике.")
	for sku, data in updates.items():
		if not isinstance(data, dict) or set(data) != {"actual", "comment", "rate"}:
			_fail("invalid_rows", "Проверьте данные подсчёта.")
		actual = data["actual"]
		if actual is not None and (type(actual) is not int or not 0 <= actual <= 1_000_000):
			_fail("invalid_qty", "Введите целое количество от 0 до 1 000 000 или оставьте поле пустым.")
		rate = _rate(data["rate"]) if data["rate"] is not None else None
		comment = _text(data["comment"], 300) if data["comment"] else ""
		rows[sku].update(actual=actual, rate=rate, comment=comment)
	if scan:
		rows[add]["actual"] = _qty((rows[add]["actual"] or 0) + 1)
	doc.count_json = json.dumps(rows)
	doc.revision += 1
	doc.differences = sum(row["actual"] is not None and row["actual"] != row["expected"] for row in rows.values())
	doc.save(ignore_permissions=True)
	return {"revision": doc.revision, "sku": add}


def _review(doc, store, rows):
	counted = {sku for sku, row in rows.items() if row["actual"] is not None}
	stale = _stale(doc, store, counted)
	bin_doc = frappe.qb.DocType("Bin")
	balances = {row.item_code: row for row in (
		frappe.qb.from_(bin_doc).select(bin_doc.item_code, bin_doc.actual_qty, bin_doc.stock_value)
		.where((bin_doc.warehouse == store.warehouse) & bin_doc.item_code.isin(sorted(counted)))
		.orderby(bin_doc.item_code).for_update().run(as_dict=True)
	)} if counted else {}
	for sku in sorted(counted):
		row = rows[sku]
		diff = row["actual"] - row["expected"]
		row["difference"] = diff
		row["value"] = None
		balance = balances.get(sku, frappe._dict(actual_qty=0, stock_value=0))
		if sku in stale or balance.actual_qty != row["expected"]:
			stale.add(sku)
			continue
		if diff < 0:
			_item(sku, doc.company, lock=True)
			row["value"] = -_shortage(store, sku, -diff, bin_row=balance)
		elif not diff or row["rate"]:
			row["value"] = flt(diff * (row["rate"] or 0), 2)
	return sorted(stale)


@_endpoint("POST", retry=True)
def review(**fields):
	_fields(fields, ("company", "count", "revision"))
	name = company(fields["company"])
	doc = _count(name, fields["count"])
	store = _location(name, doc.store)
	doc = _count(name, doc.name, lock=True)
	_revision(doc, fields["revision"])
	rows = json.loads(doc.count_json)
	stale = _review(doc, store, rows)
	return {"rows": rows, "stale": stale}


@_endpoint("POST", retry=True)
def confirm(**fields):
	_fields(fields, ("company", "count", "revision", "key"))
	name = company(fields["company"])
	identity = _request(name, fields, "confirm")
	doc = _count(name, fields["count"])
	store = _store(name, doc.store, lock=True)
	if (result := _previous(identity)) is not None:
		return result
	_active(store)
	doc = _count(name, doc.name, lock=True)
	_revision(doc, fields["revision"])
	rows = json.loads(doc.count_json)
	if not any(row["actual"] is not None for row in rows.values()):
		_fail("empty_count", "Введите фактическое количество хотя бы одного артикула.")
	if stale := _review(doc, store, rows):
		_fail("stock_changed", "После среза склад изменился. Пересчитайте товары: " + ", ".join(stale[:15]), 409)
	documents = []
	for sku in sorted(rows):
		row = rows[sku]
		diff = row.get("difference")
		if not diff:
			continue
		if row["value"] is None:
			_fail("missing_cost", "Подтвердите учётную стоимость излишка для " + sku)
		if not row["comment"]:
			_fail("missing_basis", "Укажите основание расхождения для " + sku)
		basis = _basis(store, sku, row["comment"]) if diff < 0 else None
		document = _entry(store, name, [(sku, abs(diff), row["rate"])], "shortage" if diff < 0 else "surplus",
			f"{doc.name}. {row['comment']}", basis=basis)
		if _posted_value([document]) != row["value"]:
			_fail("valuation_changed", "Стоимость корректировки изменилась. Повторите проверку.", 409)
		row["document"] = document
		documents.append(document)
	doc.state = "completed"
	doc.confirmed_by = frappe.session.user
	doc.confirmed_at = now_datetime()
	doc.count_json = json.dumps(rows)
	doc.documents_json = json.dumps(documents)
	doc.save(ignore_permissions=True)
	return _remember(identity, {"name": doc.name, "documents": documents})


@_endpoint("GET")
def count_detail(**fields):
	_fields(fields, ("company", "count"))
	doc = _count(company(fields["company"]), fields["count"])
	rows = json.loads(doc.count_json)
	items = frappe.get_all("Item", filters={"name": ["in", list(rows)]}, fields=catalog.ITEM_FIELDS)
	for item in catalog._enrich(items, [], None):
		rows[item.name]["item"] = {key: item[key] for key in ("item_name", "photo", "size", "color")}
	return {"name": doc.name, "store": doc.store, "snapshot_at": doc.snapshot_at, "state": doc.state,
		"revision": doc.revision, "rows": rows, "confirmed_by": doc.confirmed_by, "confirmed_at": doc.confirmed_at,
		"documents": json.loads(doc.documents_json or "[]")}
