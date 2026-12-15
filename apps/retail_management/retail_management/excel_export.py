"""Company-scoped XLSX projections using the established report sources."""

from collections import defaultdict

import frappe
from frappe.query_builder import Order

from retail_management import (
	barcodes,
	catalog,
	dashboard,
	excel_files,
	excel_import,
	finance,
	inventory_views,
	purchase_views,
)
from retail_management.cashier import _endpoint, _fail, _fields
from retail_management.catalog_schema import ALIASES, ARCHIVED, LEGACY, SEASON
from retail_management.excel_schema import CODE
from retail_management.store_model import STORE

REPORTS = {
	"catalog": "Каталог", "inventory": "Текущие остатки", "purchases": "Закупки", "suppliers": "Поставщики",
	"sales": "Продажи", "returns": "Возвраты", "expenses": "Расходы", "finance": "Финансовые итоги",
	"stores": "Сравнение магазинов", "products": "Товарная аналитика",
	"ageing": "Возраст запасов", "movements": "История движений",
}


def _catalog(company, fields, points):
	query, item = inventory_views._products(fields)
	if fields["store"]:
		bin_doc = frappe.qb.DocType("Bin")
		query = query.where(item.name.isin(frappe.qb.from_(bin_doc).select(bin_doc.item_code)
			.where(bin_doc.warehouse.isin([r.warehouse for r in points]))))
	rows = query.select(*(item[key] for key in catalog.ITEM_FIELDS)).orderby(item.name).run(as_dict=True)
	codes = [row.name for row in rows]
	attributes = catalog._attributes(codes)
	by_code = barcodes.grouped(codes)
	aliases = defaultdict(list)
	for line in frappe.get_all(CODE, filters={"company": company, "kind": "Item", "target": ["in", codes]},
		fields=["source_code", "target"], order_by="source_code"):
		aliases[line.target].append(line.source_code)
	labels = dict(frappe.get_all("Item", filters={"name": ["in", list({row.variant_of for row in rows if row.variant_of})]},
		fields=["name", "item_name"], as_list=True))
	for row in rows:
		size, color = (next((attributes[row.name][key] for key in keys if key in attributes[row.name]), None)
			for keys in ALIASES)
		yield (row.name, row.item_name, row.item_group, row.variant_of or "", labels.get(row.variant_of, ""), size, color,
			"; ".join(barcode["code"] for barcode in by_code.get(row.name, [])), row[LEGACY],
			"; ".join(aliases[row.name]), row.brand, row[SEASON], "Архив" if row[ARCHIVED] or row.disabled else "Активен")


def _purchase(company, fields):
	query, doc, store = purchase_views._receipts(company, fields)
	billing = purchase_views._payment_stats(company)
	return query.left_join(billing).on(billing.purchase_receipt == doc.name).where(doc.docstatus == 1).select(
		doc.name, doc.posting_date, store.store_name, doc.supplier_name, doc.total_qty, doc.base_net_total,
		doc.base_grand_total, billing.billed, billing.paid, billing.due, doc.is_return, doc.currency,
	).orderby(doc.posting_date, doc.name).run()


def _supplier(company):
	names = set()
	for doctype in ("Purchase Receipt", "Purchase Invoice"):
		names.update(frappe.get_all(doctype, filters={"company": company, "docstatus": 1}, pluck="supplier", distinct=True))
	names.update(frappe.get_all(CODE, filters={"company": company, "kind": "Supplier"}, pluck="target"))
	fields = ["name", "supplier_name", "supplier_group", "supplier_primary_contact", "supplier_primary_address"]
	rows = frappe.get_all("Supplier", filters={"name": ["in", list(names)], "is_internal_supplier": 0},
		fields=fields, order_by="supplier_name, name")
	contacts = {row.name: row for row in frappe.get_all("Contact",
		filters={"name": ["in", [r.supplier_primary_contact for r in rows if r.supplier_primary_contact]]},
		fields=["name", "full_name", "phone", "email_id"])}
	addresses = {row.name: row for row in frappe.get_all("Address",
		filters={"name": ["in", [r.supplier_primary_address for r in rows if r.supplier_primary_address]]},
		fields=["name", "city", "address_line1"])}
	for row in rows:
		person = contacts.get(row.supplier_primary_contact, {})
		address = addresses.get(row.supplier_primary_address, {})
		yield (row.name, row.supplier_name, row.supplier_group, person.get("full_name"), person.get("phone"),
			person.get("email_id"), address.get("city"), address.get("address_line1"))


def _movements(company, start, end, points, fields):
	items, item = inventory_views._products(fields)
	sle = frappe.qb.DocType("Stock Ledger Entry")
	labels = {row.warehouse: row.store_name for row in points}
	if not labels:
		return
	rows = (frappe.qb.from_(sle).join(item).on(item.name == sle.item_code)
		.select(sle.item_code, item.item_name, sle.warehouse, sle.posting_datetime, sle.actual_qty,
			sle.qty_after_transaction, sle.stock_value_difference, sle.voucher_type, sle.voucher_no, sle.is_cancelled)
		.where((sle.company == company) & sle.posting_date[start:end] & sle.warehouse.isin(list(labels))
			& sle.item_code.isin(items.select(item.name)))
		.orderby(sle.posting_datetime, sle.creation, sle.name, order=Order.desc).run(as_dict=True))
	metadata = inventory_views._metadata(rows, company)
	for row in rows:
		doc = metadata.get((row.voucher_type, row.voucher_no), frappe._dict())
		yield (row.posting_datetime, labels[row.warehouse], row.item_code, row.item_name,
			inventory_views._kind(row, doc), row.voucher_no, row.actual_qty, row.qty_after_transaction,
			row.stock_value_difference, doc.owner)


def _report(report, company, start, end, store, points, fields):
	if report == "catalog":
		return ["Артикул", "Название", "Категория", "Код модели", "Модель", "Размер", "Цвет", "Штрихкоды",
			"Прежний артикул", "Соответствия импорта", "Бренд", "Сезон", "Статус"], _catalog(company, fields, points)
	if report == "purchases":
		return ["Поступление", "Дата", "Магазин", "Поставщик", "Количество", "Без налогов в валюте компании",
			"Итого в валюте компании", "Выставлено", "Оплачено", "Долг", "Возврат", "Валюта документа"], _purchase(company, fields)
	if report == "suppliers":
		return ["Код поставщика", "Поставщик", "Группа", "Контактное лицо", "Телефон", "Электронная почта", "Город", "Адрес"], _supplier(company)
	if report in ("sales", "returns"):
		rows = dashboard._details(company, start, end, store, "sales")
		return ["Документ", "Дата", "Точка", "Продажи после скидок", "Возвраты", "Себестоимость",
			"Восстановленная стоимость"], ((r["name"], r["date"], r["store"], r.get("sales"), r.get("returns"),
				r.get("cost"), r.get("restored")) for r in rows if ("returns" in r) == (report == "returns"))
	if report == "expenses":
		rows = dashboard._details(company, start, end, store, "all")
		return ["Документ", "Дата", "Точка", "Счёт", "Категория", "Операционный расход", "Налог"], (
			(r["name"], r["date"], r["store"], r.get("account"), r.get("category"), r.get("expenses"), r.get("taxes"))
			for r in rows if "expenses" in r or "taxes" in r)
	if report == "inventory":
		query = inventory_views._stock({**fields, "availability": ""}, points) if points else None

		def data():
			offset = 0
			while query is not None and (rows := query.offset(offset).limit(500).run(as_dict=True)):
				inventory_views._prices(rows, points, frappe.get_cached_value("Company", company, "default_currency"))
				for row in rows:
					yield (row.store, row.name, row.item_name, row.item_group, row.actual_qty, row.stock_value,
						row.selling_rate, row.selling_value, row.minimum)
				offset += len(rows)

		return ["Точка", "Артикул", "Название", "Категория", "Количество", "Складская стоимость",
			"Розничная цена", "Розничная оценка", "Минимум"], data()
	if report == "ageing":
		rows, _ = dashboard.age_rows(company, points, fields) if points else ([], {})
		bands = inventory_views.BANDS
		return ["Точка", "Артикул", "Название", *[f"{'Неизвестно' if key == 'unknown' else key} · {unit}"
			for key in bands for unit in ("шт.", "стоимость")]], (
			(row.store_name, row.name, row.item_name, *(row.bands[band][field]
				for band in bands for field in ("qty", "value"))) for row in rows)
	if report == "movements":
		return ["Дата", "Точка", "Артикул", "Название", "Операция", "Документ", "Изменение количества",
			"Остаток", "Изменение стоимости", "Автор"], _movements(company, start, end, points, fields)
	rows, keys = dashboard.export_rows(company, start, end, store, points, fields)
	return [dashboard.METRICS[key] for key in keys], ([row.get(key) for key in keys] for row in rows)


@_endpoint("GET", sensitive=True)
def export(**fields):
	_fields(fields, (*dashboard.FILTERS, *dashboard.PRODUCT_FILTERS, "report", "group", "sort", "direction"))
	company = excel_import.company(fields["company"])
	report = fields["report"]
	if report not in REPORTS:
		_fail("invalid_report", "Выберите отчёт.")
	start, end = dashboard.returns_views._period(fields["from_date"], fields["to_date"])
	store = fields["store"] or None
	points = inventory_views._stores(company, store)
	if report not in ("catalog", "inventory", "products", "ageing", "movements") and any(
		fields[key] for key in dashboard.PRODUCT_FILTERS
	):
		_fail("invalid_filter", "Товарные фильтры доступны для товарных и складских отчётов.")
	labels = dict(frappe.get_all(STORE, filters={"company": company}, fields=["name", "store_name"], as_list=True))
	headers, rows = _report(report, company, start, end, store, points, fields)
	currency = frappe.get_cached_value("Company", company, "default_currency")
	sheets = [
		("Параметры", ["Параметр", "Значение"], [
			("Отчёт", REPORTS[report]), ("Организация", company), ("Валюта компании", currency),
			("Торговая точка", labels.get(store, "Все точки")), ("Начало отчётного периода", start),
			("Конец отчётного периода", end), ("Сформировано, мск", dashboard.stamp()),
			("Актуальность остатков и задолженности", finance.today()),
			("Складские остатки", "Текущие на момент выгрузки"), ("Категория", fields["category"]),
			("Модель", fields["model"]), ("Артикул", fields["sku"]), ("Размер", fields["size"]),
			("Цвет", fields["color"]), ("Поиск", fields["query"]),
		]),
		(REPORTS[report], headers, rows),
	]
	if report in ("finance", "stores"):
		sheets.append(("Текущая задолженность", ["Документ", "Вид", "Точка", "Контрагент",
			"Срок оплаты", "Остаток", "Валюта"], ((r.name, r.kind, labels.get(r.store, ""), r.party,
				r.due_date, r.amount, r.currency) for r in dashboard._debts(company, store))))
	if report == "products":
		_, reconciliation, _ = dashboard._product_payload(company, start, end, store, points, fields)
		if reconciliation is not None:
			sheets.append(("Строка сверки", ["Показатель", "Разница"], [
				("Чистая выручка", reconciliation["net_revenue"]), ("Чистая себестоимость", reconciliation["net_cost"])]))
	excel_import.download(f"retail-{report}.xlsx", excel_files.workbook(sheets))
