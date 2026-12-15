"""Company-scoped inventory reports, backed by ERPNext Bin and Stock Ledger."""

from datetime import date

import frappe
from frappe.query_builder import Criterion, Order
from frappe.query_builder.functions import IfNull, Lower
from frappe.utils import flt, getdate, today
from erpnext.stock.report.stock_ageing.stock_ageing import (
	FIFOSlots, get_report_fifo_queue, get_slot_qty,
)

from retail_management import catalog, inventory
from retail_management.cashier import _endpoint, _fail, _fields, _hash, _posting_permissions, _text
from retail_management.catalog_schema import ALIASES, ARCHIVED, LEGACY
from retail_management.inventory_schema import KIND, ORIGINAL_DATE
from retail_management.purchases import _qty, _store
from retail_management.store_model import STORE
from retail_management.stores import _retail_prices

PAGE = 40
FILTERS = ("company", "store", "category", "model", "size", "color", "sku", "query", "availability", "page")
BANDS = ("0–30", "31–60", "61–90", "91–180", "181+", "unknown")


def _page(value):
	if not str(value).isascii() or not str(value).isdigit() or len(str(value)) > 6 or int(value) < 1:
		_fail("invalid_page", "Неверный номер страницы.")
	return int(value)


def _stores(company, store):
	if store:
		_store(company, store)
	return frappe.get_all(STORE, filters={"company": company, **({"name": store} if store else {})},
		fields=["name", "warehouse", "store_name", "pos_template"], order_by="store_name")


def _products(fields, *, active=False):
	item = frappe.qb.DocType("Item")
	query = (frappe.qb.from_(item).where((item.has_variants == 0) & (item.is_stock_item == 1)))
	if active:
		query = query.where((item.disabled == 0) & (IfNull(item[ARCHIVED], 0) == 0))
	if value := fields.get("category"):
		query = query.where(item.item_group.isin(inventory._category(value)))
	if value := fields.get("model"):
		model = _text(value)
		query = query.where((item.variant_of == model) | (item.name == model))
	if value := fields.get("sku"):
		query = query.where(item.name == _text(value))
	for key, aliases in zip(("size", "color"), ALIASES, strict=True):
		if value := fields.get(key):
			attr = frappe.qb.DocType("Item Variant Attribute")
			query = query.where(item.name.isin(frappe.qb.from_(attr).select(attr.parent)
				.where((attr.parenttype == "Item") & attr.attribute.isin(aliases)
					& (attr.attribute_value == _text(value)))))
	if value := fields.get("query"):
		term = _text(value)
		mask = "%" + term.lower().replace("%", "").replace("_", "") + "%"
		from retail_management.barcodes import registered_parent

		barcode_sku = registered_parent(term) or ""
		query = query.where(Criterion.any([Lower(item.name).like(mask), Lower(item.item_name).like(mask),
			Lower(item[LEGACY]).like(mask), (item.name == barcode_sku)]))
	return query, item


def _stock(fields, stores):
	items, item = _products(fields)
	point = frappe.qb.DocType(STORE)
	bin_doc = frappe.qb.DocType("Bin")
	minimum = frappe.qb.DocType(inventory.MINIMUM)
	qty = IfNull(bin_doc.actual_qty, 0)
	query = (items.join(point).on(point.name.isin([store.name for store in stores]))
		.left_join(bin_doc).on((bin_doc.warehouse == point.warehouse) & (bin_doc.item_code == item.name))
		.left_join(minimum).on((minimum.store == point.name) & (minimum.sku == item.name))
		.where((bin_doc.name.notnull()) | (minimum.name.notnull())))
	availability = fields["availability"]
	if availability == "in":
		query = query.where(qty > 0)
	elif availability == "zero":
		query = query.where(qty == 0)
	elif availability == "low":
		query = query.where((minimum.minimum > 0) & (qty < minimum.minimum))
	elif availability:
		_fail("invalid_filter", "Выберите допустимый фильтр наличия.")
	return query.select(*(item[key] for key in catalog.ITEM_FIELDS), point.name.as_("store"),
		point.warehouse, qty.as_("actual_qty"), IfNull(bin_doc.stock_value, 0).as_("stock_value"),
		IfNull(bin_doc.reserved_stock, 0).as_("reserved_stock"), minimum.minimum).orderby(item.name, point.name)


def _prices(rows, stores, currency):
	if not rows:
		return
	profiles = frappe.get_all("POS Profile", filters={"name": ["in", [store.pos_template for store in stores]]},
		fields=["name", "selling_price_list"])
	rates = _retail_prices([frappe._dict(item_code=row.name, stock_uom=row.stock_uom) for row in rows],
		profiles, currency)
	by_template = {row.name: row.selling_price_list for row in profiles}
	by_store = {row.name: by_template.get(row.pos_template) for row in stores}
	for row in rows:
		row.selling_rate = rates.get((by_store[row.store], row.name))
		row.selling_value = flt(row.actual_qty * row.selling_rate, 2) if row.selling_rate is not None else None


def _summary(query, stores, currency):
	def empty():
		return frappe._dict(qty=0, sku=0, cost=0, retail=0, priced=0, unpriced=0, absent=0, low=0)

	per_store = {store.name: empty() for store in stores}
	totals = empty()
	unique = set()
	# Bounded memory even for large catalogues. One transaction gives list and summary the same view.
	offset = 0
	while chunk := query.offset(offset).limit(500).run(as_dict=True):
		_prices(chunk, stores, currency)
		for row in chunk:
			for cell in (totals, per_store[row.store]):
				cell.qty += row.actual_qty
				cell.cost += row.stock_value
				cell.retail += row.selling_value or 0
				cell.priced += row.actual_qty > 0 and row.selling_rate is not None
				cell.unpriced += row.actual_qty > 0 and row.selling_rate is None
				cell.absent += row.actual_qty == 0
				cell.low += row.minimum is not None and 0 < row.actual_qty < row.minimum
			if row.actual_qty > 0:
				unique.add(row.name)
				per_store[row.store].sku += 1
		offset += len(chunk)
	totals.sku = len(unique)
	for cell in (totals, *per_store.values()):
		cell.cost = flt(cell.cost, 2)
		cell.retail = None if not cell.pop("priced") and cell.unpriced else flt(cell.retail, 2)
	return {"business": totals, "stores": per_store}


@_endpoint("GET")
def balances(**fields):
	_fields(fields, FILTERS)
	company = inventory.company(fields["company"])
	stores = _stores(company, fields["store"])
	page = _page(fields["page"])
	currency = frappe.db.get_value("Company", company, "default_currency")
	if not stores:
		return {"rows": [], "next": False, "summary": None, "currency": currency}
	query = _stock(fields, stores)
	rows = query.offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True)
	visible = rows[:PAGE]
	_prices(visible, stores, currency)
	store_names = {store.name: store.store_name for store in stores}
	for row in catalog._enrich(visible, [], None):
		row.store_name = store_names[row.store]
		row.average_stock_cost = flt(row.stock_value / row.actual_qty, 2) if row.actual_qty else None
		row.available = max(0, row.actual_qty - row.reserved_stock)
		row.pop("qty", None)
		row.pop("cost", None)
		row.pop("price", None)
	# Show the actual business total also when one store is selected.
	summary_stores = _stores(company, "") if fields["store"] else stores
	summary = _summary(_stock(fields, summary_stores), summary_stores, currency)
	return {"rows": visible, "next": len(rows) > PAGE, "summary": summary, "currency": currency}


@_endpoint("GET")
def products(**fields):
	_fields(fields, ("company", "query"))
	inventory.company(fields["company"])
	query, item = _products(fields, active=True)
	rows = query.select(item.name, item.item_name).orderby(item.name).limit(PAGE).run(as_dict=True)
	return {"rows": rows}


@_endpoint("POST", retry=True)
def set_minimum(**fields):
	_fields(fields, ("company", "store", "sku", "minimum"))
	company = inventory.company(fields["company"])
	store = _store(company, fields["store"], lock=True)
	sku = inventory._item(fields["sku"], company).name
	value = fields["minimum"]
	name = _hash([store.name, sku])
	existing = frappe.db.get_value(inventory.MINIMUM, name, "name", for_update=True)
	if value is None:
		if existing:
			frappe.delete_doc(inventory.MINIMUM, name, ignore_permissions=True)
	elif existing:
		frappe.db.set_value(inventory.MINIMUM, name, "minimum", _qty(value))
	else:
		doc = frappe.get_doc({"doctype": inventory.MINIMUM, "name": name, "store": store.name,
			"sku": sku, "minimum": _qty(value)})
		doc.flags.name_set = True
		doc.insert(ignore_permissions=True)
	return {"minimum": value}


@_endpoint("GET")
def counts(**fields):
	_fields(fields, ("company", "store", "page"))
	company = inventory.company(fields["company"])
	page = _page(fields["page"])
	filters = {"company": company}
	if fields["store"]:
		filters["store"] = _store(company, fields["store"]).name
	rows = frappe.get_all(inventory.COUNT, filters=filters, fields=["name", "store", "snapshot_at",
		"owner", "state", "differences"], order_by="creation desc, name desc",
		start=(page - 1) * PAGE, page_length=PAGE + 1)
	return {"rows": rows[:PAGE], "next": len(rows) > PAGE}


VOUCHERS = {
	"Stock Entry": "stock-entry", "Stock Reconciliation": "stock-reconciliation",
	"Purchase Receipt": "purchase-receipt", "Purchase Invoice": "purchase-invoice",
	"Sales Invoice": "sales-invoice", "POS Invoice": "pos-invoice", "Delivery Note": "delivery-note",
	"Subcontracting Receipt": "subcontracting-receipt",
}


def _metadata(rows, company):
	docs = {}
	for voucher_type in {row.voucher_type for row in rows} & VOUCHERS.keys():
		columns = ["name", "owner"]
		if voucher_type == "Stock Entry":
			columns.extend(["purpose", "is_opening", KIND])
		elif voucher_type == "Stock Reconciliation":
			columns.append("purpose")
		elif frappe.get_meta(voucher_type).has_field("is_return"):
			columns.append("is_return")
		names = {row.voucher_no for row in rows if row.voucher_type == voucher_type}
		docs.update({(voucher_type, row.name): row for row in frappe.get_all(voucher_type,
			filters={"name": ["in", names], "company": company}, fields=columns)})
	return docs


def _kind(row, doc):
	if row.is_cancelled:
		return "Отменённая проводка"
	if row.voucher_type == "Stock Entry":
		kinds = {"opening": "Начальный остаток", "surplus": "Оприходование излишка",
			"shortage": "Инвентаризация · недостача", "writeoff": "Списание"}
		purposes = {"Material Transfer": "Перемещение", "Material Issue": "Выдача со склада",
			"Material Receipt": "Приход на склад"}
		return kinds.get(doc.get(KIND)) or ("Начальный остаток" if doc.is_opening == "Yes"
			else purposes.get(doc.purpose, "Складской документ"))
	if row.voucher_type == "Stock Reconciliation":
		return "Начальный остаток" if doc.purpose == "Opening Stock" else "Инвентаризация"
	if row.voucher_type in ("Purchase Receipt", "Purchase Invoice"):
		return "Возврат поставщику" if doc.is_return else "Поступление от поставщика"
	if row.voucher_type in ("Sales Invoice", "POS Invoice", "Delivery Note"):
		return "Возврат покупателя" if doc.is_return else "Продажа"
	return "Складское движение"


@_endpoint("GET")
def movements(**fields):
	_fields(fields, ("company", "store", "query", "page"))
	company = inventory.company(fields["company"])
	stores = _stores(company, fields["store"])
	if not stores:
		return {"rows": [], "next": False}
	page = _page(fields["page"])
	item_query, item = _products(fields)
	sle = frappe.qb.DocType(inventory.LEDGER)
	rows = (frappe.qb.from_(sle).join(item).on(item.name == sle.item_code).select(sle.item_code, item.item_name,
		sle.warehouse, sle.posting_datetime, sle.actual_qty, sle.qty_after_transaction, sle.stock_value_difference,
		sle.voucher_type, sle.voucher_no, sle.is_cancelled)
		.where((sle.company == company) & sle.warehouse.isin([store.warehouse for store in stores])
			& sle.item_code.isin(item_query.select(item.name)))
		.orderby(sle.posting_datetime, sle.creation, sle.name, order=Order.desc)
		.offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True))
	docs = _metadata(rows[:PAGE], company)
	labels = {store.warehouse: store.store_name for store in stores}
	for row in rows[:PAGE]:
		doc = docs.get((row.voucher_type, row.voucher_no), frappe._dict())
		row.kind = _kind(row, doc)
		row.owner = doc.owner
		row.store_name = labels[row.warehouse]
		row.receipt = max(row.actual_qty, 0)
		row.issue = max(-row.actual_qty, 0)
		row.has_document = bool(doc)
	return {"rows": rows[:PAGE], "next": len(rows) > PAGE}


@_endpoint("GET")
def voucher(**fields):
	_fields(fields, ("company", "type", "name"))
	company = inventory.company(fields["company"])
	kind, name = _text(fields["type"]), _text(fields["name"])
	if kind not in VOUCHERS:
		_fail("invalid_document", "Тип складского документа недоступен.")
	stores = _stores(company, "")
	entries = frappe.get_all(inventory.LEDGER, filters={"company": company,
		"warehouse": ["in", [row.warehouse for row in stores]], "voucher_type": kind, "voucher_no": name},
		fields=["voucher_type", "voucher_no", "item_code", "warehouse", "posting_datetime", "actual_qty",
			"stock_value_difference", "is_cancelled"], order_by="posting_datetime, creation, name")
	if not entries or not (doc := _metadata(entries[:1], company).get((kind, name))):
		_fail("forbidden", "Складской документ недоступен.", 403)
	remarks = frappe.db.get_value(kind, name, "remarks") if frappe.get_meta(kind).has_field("remarks") else None
	return {"name": name, "type": _kind(entries[0], doc), "owner": doc.owner, "remarks": remarks,
		"native": VOUCHERS[kind] if frappe.has_permission(kind, "read", name) else None, "rows": entries}


class UnknownAge(date):
	"""Carry the system arrival date on the normal report slot."""


class RetailAgeSlots(FIFOSlots):
	def __init__(self, filters, opening_dates, transfers, untraced):
		super().__init__(filters)
		self.opening_dates = opening_dates
		self.transfers = transfers
		self.untraced = untraced

	def _compute_incoming_stock(self, row, fifo_queue, transfer_key, serial_nos, batch_nos):
		posting = row.posting_date
		key = (row.voucher_type, row.voucher_no)
		if key in self.opening_dates and row.actual_qty > 0:
			original, recorded = self.opening_dates[key]
			row.posting_date = original or UnknownAge(recorded.year, recorded.month, recorded.day)
		if row.voucher_no in self.transfers and not self.transferred_item_details.get(transfer_key):
			# Native age queues usually pair movements within one warehouse only.
			row.posting_date = UnknownAge(posting.year, posting.month, posting.day)
		if key in self.untraced:
			row.posting_date = UnknownAge(posting.year, posting.month, posting.day)
		try:
			super()._compute_incoming_stock(row, fifo_queue, transfer_key, serial_nos, batch_nos)
		finally:
			row.posting_date = posting


def _age_slots(company, codes):
	stock_entry = frappe.qb.DocType("Stock Entry")
	sle = frappe.qb.DocType(inventory.LEDGER)
	named = (frappe.qb.from_(sle).select(sle.voucher_no).where((sle.company == company)
		& (sle.voucher_type == "Stock Entry") & sle.item_code.isin(codes) & (sle.actual_qty > 0)))
	entries = (frappe.qb.from_(stock_entry).select(stock_entry.name, stock_entry.is_opening, stock_entry.purpose,
		stock_entry[ORIGINAL_DATE], stock_entry.creation).where((stock_entry.company == company) & stock_entry.name.isin(named)
			& ((stock_entry.is_opening == "Yes") | (stock_entry.purpose == "Material Transfer"))).run(as_dict=True))
	openings = {("Stock Entry", row.name): (row[ORIGINAL_DATE], getdate(row.creation))
		for row in entries if row.is_opening == "Yes"}
	openings.update({("Stock Reconciliation", row.name): (None, getdate(row.creation))
		for row in frappe.get_all("Stock Reconciliation",
			filters={"company": company, "purpose": "Opening Stock"}, fields=["name", "creation"])})
	transfers = {row.name for row in entries if row.purpose == "Material Transfer"}
	untraced = {(kind, row) for kind in ("Sales Invoice", "POS Invoice", "Delivery Note")
		for row in frappe.get_all(kind, filters={"company": company, "is_return": 1, "docstatus": 1}, pluck="name")}
	filters = frappe._dict(company=company, item_code=codes, to_date=today(), show_warehouse_wise_stock=True)
	# Scope was checked above. The native report must see the complete company
	# history for these SKUs, including source warehouses for transfers.
	with _posting_permissions():
		return RetailAgeSlots(filters, openings, transfers, untraced).generate()


def _bands(cells, slots):
	day = getdate()
	for row in cells:
		queue = slots.get((row.name, row.warehouse), {}).get("fifo_queue", [])
		queue = get_report_fifo_queue(queue, bool(row.has_batch_no))
		valid = (queue and all(get_slot_qty(slot) > 0 and slot[1] for slot in queue)
			and flt(sum(get_slot_qty(slot) for slot in queue) - row.actual_qty, 6) == 0
			and flt(sum(slot[2] for slot in queue) - row.stock_value, 2) == 0)
		bands = {band: {"qty": 0, "value": 0} for band in BANDS}
		unknown_system = []
		known_days = []
		if valid:
			for slot in queue:
				qty, arrived, value = get_slot_qty(slot), slot[1], slot[2]
				days = max(0, (day - getdate(arrived)).days)
				if isinstance(arrived, UnknownAge):
					band = "unknown"
					unknown_system.append(days)
				else:
					known_days.append(days)
					band = next((BANDS[index] for index, end in enumerate((30, 60, 90, 180))
						if days <= end), "181+")
				bands[band]["qty"] += qty
				bands[band]["value"] += value
		else:
			bands["unknown"] = {"qty": row.actual_qty, "value": row.stock_value}
		for cell in bands.values():
			cell["value"] = flt(cell["value"], 2)
		row.bands = bands
		row.oldest_days = max(known_days) if known_days else None
		row.reconciled = bool(valid)
		row.system_days = [min(unknown_system), max(unknown_system)] if unknown_system else None
	return cells


@_endpoint("GET")
def ageing(**fields):
	_fields(fields, ("company", "store", "query", "page"))
	company = inventory.company(fields["company"])
	stores = _stores(company, fields["store"])
	page = _page(fields["page"])
	if not stores:
		return {"rows": [], "next": False}
	query = _stock({**fields, "availability": "in"}, stores)
	item = frappe.qb.DocType("Item")
	rows = query.select(item.has_batch_no).offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True)
	if not rows:
		return {"rows": [], "next": False}
	cells = rows[:PAGE]
	labels = {row.warehouse: row.store_name for row in stores}
	for row in cells:
		row.store_name = labels[row.warehouse]
	slots = _age_slots(company, list({row.name for row in cells}))
	return {"rows": _bands(cells, slots), "next": len(rows) > PAGE}
