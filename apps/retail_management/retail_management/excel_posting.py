"""Post a checked transfer through the catalog and the standard Stock Entry."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

import frappe
from frappe.model.naming import make_autoname
from frappe.query_builder.functions import Sum
from frappe.utils import getdate, now_datetime

from erpnext.controllers.item_variant import create_variant
from retail_management import barcodes, catalog, finance, inventory, suppliers
from retail_management.barcode_schema import FORMAT
from retail_management.cashier import _fail, _hash, _posting_permissions
from retail_management.catalog_schema import ATTRIBUTES, LEGACY, SEASON
from retail_management.excel_files import normalized
from retail_management.excel_schema import CODE, JOB
from retail_management.inventory_schema import BASIS, KIND
from retail_management.purchases import _store
from retail_management.store_model import STORE

STOCK_BATCH = 60


def selected_stores(company, names, *, lock):
	rows = frappe.get_all(STORE, filters={"company": company, "name": ["in", list(names)]},
		fields=["name", "warehouse"], order_by="warehouse, name")
	if len(rows) != len(names):
		_fail("forbidden", "Один из магазинов недоступен.", 403)
	result = {}
	for row in rows:
		store = _store(company, row.name, lock=lock)
		inventory._active(store)
		result[row.name] = store
	return result


def _aliases(company, records, job):
	mappings = {}
	for kind, source, target in records:
		key = normalized(source)
		name = _hash([company, kind, key])
		if name in mappings and mappings[name][2] != target:
			_fail("alias_conflict", "Исходный код относится к разным документам.", 409)
		mappings[name] = (kind, key, target)
	if not mappings:
		return
	table = frappe.qb.DocType(CODE)
	old = dict((frappe.qb.from_(table).select(table.name, table.target)
		.where(table.company == company).where(table.name.isin(list(mappings))).for_update()).run())
	if any(target != mappings[name][2] for name, target in old.items()):
		_fail("alias_conflict", "Исходный код закреплён за другим документом.", 409)
	actor, moment = frappe.session.user, now_datetime()
	frappe.db.bulk_insert(CODE, ["name", "company", "kind", "source_code", "target", "job",
		"owner", "modified_by", "creation", "modified", "docstatus", "idx"], (
			(name, company, kind, key, target, job, actor, actor, moment, moment, 0, 0)
			for name, (kind, key, target) in mappings.items() if name not in old))


def _category(label):
	if frappe.db.exists("Item Group", label):
		return catalog._category(label)
	parent = frappe.db.get_value("Item Group", {"parent_item_group": ["is", "not set"], "is_group": 1})
	if not parent:
		_fail("configuration", "Настройте корневую категорию товаров.", 409)
	return catalog._save(frappe.get_doc({"doctype": "Item Group", "item_group_name": label,
		"parent_item_group": parent, "is_group": 1})).name


def _brand(brand):
	if brand and not frappe.db.exists("Brand", brand):
		frappe.get_doc({"doctype": "Brand", "brand": brand}).insert(ignore_permissions=True)
	return brand or None


def _new_model(row, category):
	return catalog._save(frappe.get_doc({"doctype": "Item", "item_code": make_autoname("MOD-.########"),
		"item_name": row["model"], "item_group": category, "stock_uom": catalog.stock_unit(), "brand": _brand(row["brand"]),
		SEASON: row["season"], "is_stock_item": 1, "has_variants": 1, "valuation_method": "FIFO",
		"attributes": [{"attribute": name} for name in ATTRIBUTES]})).name


def _catalog_rows(plan, config):
	created = []
	targets, models, categories = {}, {}, {}
	prepared_attrs = defaultdict(set)
	rows = plan["products"]
	for row in rows:
		if not row["target"].startswith("new:"):
			continue
		model_key = normalized(row["category"]), normalized(row["model"])
		if model_key not in models:
			category = categories.get(normalized(row["category"]))
			if not category:
				category = categories[normalized(row["category"])] = _category(row["category"])
			models[model_key] = row["model_id"] or _new_model(row, category)
		template = frappe.get_cached_doc("Item", models[model_key])
		for attr, key in zip(catalog._size_color(template), ("size", "color"), strict=True):
			prepared_attrs[attr].add(row[key])
	values = {attr: catalog._ensure_values(attr, sorted(labels)) for attr, labels in prepared_attrs.items()}
	for row in rows:
		target = row["target"]
		if (not target.startswith("new:") and not row["new_codes"] and not row["price"]
			and config["mode"] != "update"):
			targets[target] = target
			continue
		if target in targets:
			doc = frappe.get_doc("Item", targets[target], for_update=True)
		elif target.startswith("new:"):
			model_name = models[(normalized(row["category"]), normalized(row["model"]))]
			attrs = catalog._size_color(frappe.get_cached_doc("Item", model_name))
			with _posting_permissions():
				doc = create_variant(model_name, {attr: values[attr][row[key]]
					for attr, key in zip(attrs, ("size", "color"), strict=True)})
			doc.item_code = make_autoname("SKU-.########")
			doc.item_name = row["title"] or f"{row['model']} · {row['size']} · {row['color']}"
			doc.set(LEGACY, row["source"])
			doc.image = None
			doc.description = frappe.utils.sanitize_html(row["comment"])
			doc.brand = _brand(row["brand"]) or doc.brand
			doc.set(SEASON, row["season"] or doc.get(SEASON))
		else:
			doc = frappe.get_doc("Item", target, for_update=True)
		is_new = doc.is_new()
		if not is_new and config["mode"] == "update":
			for key, value in (("item_name", row["title"]), ("brand", _brand(row["brand"])),
				(SEASON, row["season"]), ("description", frappe.utils.sanitize_html(row["comment"]))):
				if value:
					doc.set(key, value)
		old = {barcode.barcode for barcode in doc.barcodes}
		for code in row["new_codes"]:
			if code not in old:
				doc.append("barcodes", {"barcode": code, FORMAT: barcodes.format_of(frappe._dict(barcode=code))})
		if is_new or old != {barcode.barcode for barcode in doc.barcodes} or config["mode"] == "update":
			catalog._save(doc)
		if row["price"]:
			catalog._set_price(doc, config["price_list"], float(row["price"]))
		targets[target] = doc.name
		if is_new:
			created.append(doc.name)
	return targets, created


def _supplier_rows(company, rows):
	result = []
	for row in rows:
		target = row["target"] or suppliers._save_supplier(company, {
			"supplier": "", "label": row["title"], "supplier_type": "Company", "tax_id": "", "comment": row["comment"],
			"person": row["person"], "phone": row["phone"], "email": "", "city": row["city"], "address": row["address"],
		})["supplier"]
		result.append({"source": row["source"], "name": target, "created": not row["target"]})
	return result


def _stock_rows(company, groups, stores, targets, config, job):
	if not groups:
		return [], {}
	from erpnext import is_perpetual_inventory_enabled

	if not is_perpetual_inventory_enabled(company):
		_fail("configuration", "Для сверки включите постоянный учёт запасов в организации.", 409)
	pairs = set()
	waves = defaultdict(list)
	expected = {}
	for group in groups:
		store = stores[group["store"]]
		sku = targets.get(group["sku"], group["sku"])
		pair = store.warehouse, sku
		if pair in pairs or frappe.db.get_value(inventory.LEDGER, {"warehouse": pair[0], "item_code": pair[1]},
			"name", for_update=True):
			_fail("opening_exists", "По артикулу уже есть начальный ввод или другое движение на этом складе.", 409)
		pairs.add(pair)
		inventory._item(sku, company, lock=True)
		expected[pair] = group["layers"]
		for level, layer in enumerate(group["layers"]):
			waves[level, store.name, layer["original_date"]].append((sku, layer["qty"], float(layer["cost"])))
	posting = getdate(config["date"])
	start = now_datetime() - timedelta(seconds=55)
	if start.date() != now_datetime().date():
		_fail("posting_date", "Повторите проведение через минуту после полуночи.", 409)
	documents = []
	for (level, store_name, original), lines in sorted(waves.items()):
		for offset in range(0, len(lines), STOCK_BATCH):
			documents.append(inventory._entry(stores[store_name], company, lines[offset:offset + STOCK_BATCH], "opening",
				f"Перенос начальных остатков {job}. Слой {level + 1}", date=posting,
				original=original or None, basis=job, moment=start + timedelta(seconds=level)))
	return documents, expected


def _reconcile(company, documents, expected):
	if not documents:
		return {"qty": 0, "cost": 0, "qty_difference": 0, "cost_difference": 0, "stores": []}
	sle = frappe.qb.DocType(inventory.LEDGER)
	entries = (frappe.qb.from_(sle).select(sle.warehouse, sle.item_code, sle.actual_qty, sle.stock_value_difference)
		.where((sle.company == company) & (sle.is_cancelled == 0) & (sle.voucher_type == "Stock Entry")
			& sle.voucher_no.isin(documents)).orderby(sle.posting_datetime, sle.creation, sle.name).run())
	observed = defaultdict(list)
	for warehouse, sku, qty, cost in entries:
		observed[warehouse, sku].append((finance.number(qty), finance.money(cost)))
	bin_rows = frappe.get_all("Bin", filters={"warehouse": ["in", list({p[0] for p in expected})],
		"item_code": ["in", list({p[1] for p in expected})]}, fields=["warehouse", "item_code", "actual_qty", "stock_value"])
	balances = {(r.warehouse, r.item_code): (finance.number(r.actual_qty), finance.money(r.stock_value)) for r in bin_rows}
	by_warehouse = defaultdict(lambda: [0, Decimal(0)])
	for pair, layers in expected.items():
		wanted = [(r["qty"], finance.money(r["qty"] * Decimal(r["cost"]))) for r in layers]
		qty, value = sum(x[0] for x in wanted), sum(x[1] for x in wanted)
		if observed[pair] != wanted or balances.get(pair) != (qty, value):
			_fail("reconciliation", "Складские слои или остатки не сошлись. Проведение отменено.", 409)
		cell = by_warehouse[pair[0]]
		cell[0] += qty
		cell[1] += value
	qty = sum(x[0] for x in by_warehouse.values())
	value = sum(x[1] for x in by_warehouse.values())
	gl = frappe.qb.DocType("GL Entry")
	account = frappe.qb.DocType("Account")
	totals = (frappe.qb.from_(gl).join(account).on(account.name == gl.account)
		.select(account.account_type, Sum(gl.debit - gl.credit))
		.where((gl.company == company) & (gl.is_cancelled == 0) & (gl.voucher_type == "Stock Entry")
			& gl.voucher_no.isin(documents)).groupby(account.account_type).run())
	current = {kind: finance.money(amount) for kind, amount in totals if finance.money(amount)}
	if current != {"Stock": value, "Temporary": -value}:
		_fail("reconciliation", "Бухгалтерские проводки начального ввода не сошлись. Проведение отменено.", 409)
	return {"qty": qty, "cost": value, "qty_difference": 0, "cost_difference": 0,
		"accounting_value": current["Stock"], "stores": [
			{"warehouse": warehouse, "qty": cell[0], "cost": cell[1]} for warehouse, cell in sorted(by_warehouse.items())]}


def apply(company, plan, stores, config, job, *, lock_after_catalog=False):
	targets, created = _catalog_rows(plan, config)
	vendors = _supplier_rows(company, plan["suppliers"])
	if lock_after_catalog:
		# All stock pairs contain new, uncommitted variants. Lock the outlets
		# before posting and recheck them against the reviewed configuration.
		locked = selected_stores(company, stores, lock=True)
		if locked != stores:
			_fail("preview_stale", "Настройки торговой точки изменились. Проверьте файл заново.", 409)
		stores = locked
	documents, expected = _stock_rows(company, plan["stock"], stores, targets, config, job)
	report = _reconcile(company, documents, expected)
	records = [("Item", row["source"], targets[row["target"]]) for row in plan["products"]]
	records.extend(("Supplier", row["source"], row["name"]) for row in vendors)
	records.extend(("Item", layer["source"], targets.get(row["sku"], row["sku"]))
		for row in plan["stock"] for layer in row["layers"] if layer["source"])
	_aliases(company, records, job)
	return {"status": "Завершён", "stock_entries": documents, "items_created": created, "suppliers": vendors,
		"reconciliation": report, "summary": plan["summary"]}



def guard_opening_cancel(doc, method=None):
	"""Allow native cancellation before subsequent activity on the imported pair."""
	job = doc.get(BASIS)
	if doc.get(KIND) != "opening" or not job or not frappe.db.exists(JOB, {"name": job, "company": doc.company}):
		return
	entries = frappe.get_all("Stock Entry", filters={"company": doc.company, BASIS: job}, pluck="name")
	sle = frappe.qb.DocType(inventory.LEDGER)
	for row in doc.items:
		movement = (frappe.qb.from_(sle).select(sle.name)
			.where((sle.company == doc.company) & (sle.warehouse == row.t_warehouse)
				& (sle.item_code == row.item_code) & (sle.is_cancelled == 0)
				& ((sle.voucher_type != "Stock Entry") | sle.voucher_no.notin(entries)))
			.limit(1).for_update().run())
		if movement:
			frappe.throw("После ввода были складские операции. Исправьте остаток через инвентаризацию.")
