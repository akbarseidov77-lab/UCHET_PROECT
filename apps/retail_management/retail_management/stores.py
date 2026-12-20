"""Company-scoped outlet operations backed by ERPNext documents."""

import re
from collections import defaultdict
from urllib.parse import quote

import frappe
from frappe.query_builder import Order
from frappe.query_builder.functions import IfNull, Lower, Sum
from frappe.utils import flt, getdate, now_datetime
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_payments, get_session_invoices
from erpnext.stock.get_item_details import (
	apply_item_price_order, apply_item_price_party_filter, get_prices_fitting_packing_unit,
)

from retail_management import staff
from retail_management.cashier import _close_opening, _endpoint, _fail, _fields, _hash, _posting_permissions, _text
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.localization import OWNER_ROLE
from retail_management.staff_schema import OUTLET_FIELD
from retail_management.store_model import FIELDS, MANAGER, STORE

REQUEST = "Retail Transfer Request"


def _administrator():
	user = frappe.session.user
	if user == "Administrator":
		return True
	roles = frappe.get_roles()
	return (user != "Guest" and "System Manager" in roles and CASHIER_ROLE not in roles
		and bool(frappe.db.get_value("User", user, "enabled")))


def _companies():
	if _administrator():
		return frappe.get_all("Company", pluck="name")
	return staff._companies()


def _can_manage():
	return _administrator() or (OWNER_ROLE in frappe.get_roles() and MANAGER in frappe.get_roles())


def _manage():
	companies = _companies()
	if not _can_manage():
		_fail("forbidden", "Требуется разрешение на управление торговыми точками.", 403)
	return companies


def _get_store(name, companies):
	store = frappe.db.get_value(STORE, _text(name), FIELDS, as_dict=True)
	if not store or store.company not in companies:
		_fail("forbidden", "Торговая точка недоступна.", 403)
	return store


def _lock_stores(*stores):
	for name in sorted({store.warehouse for store in stores}):
		frappe.db.get_value("Warehouse", name, "name", for_update=True)
	return [frappe.db.get_value(STORE, store.name, FIELDS, as_dict=True, for_update=True) for store in stores]


def _store_profiles(store_names):
	return frappe.get_all("POS Profile",
		filters={"name": ["in", store_names]}, pluck="name") + frappe.get_all(
		"POS Profile", filters={OUTLET_FIELD: ["in", store_names]}, pluck="name")


def _people(profiles):
	assignment = frappe.qb.DocType("POS Profile User")
	user = frappe.qb.DocType("User")
	role = frappe.qb.DocType("Has Role")
	return (frappe.qb.from_(user).join(assignment).on(assignment.user == user.name)
		.join(role).on((role.parent == user.name) & (role.parenttype == "User") & (role.role == CASHIER_ROLE))
		.select(user.name.as_("user"), user.full_name, user.enabled, assignment.parent.as_("profile"))
		.where((assignment.parenttype == "POS Profile") & assignment.parent.isin(profiles))
		.orderby(user.full_name).distinct().run(as_dict=True)) if profiles else []


def _shifts(profiles):
	return frappe.get_all("POS Opening Entry",
		filters={"pos_profile": ["in", profiles], "status": "Open", "docstatus": 1},
		fields=["name", "user", "pos_profile", "period_start_date"], order_by="period_start_date desc")


@_endpoint("GET")
def listing(**fields):
	_fields(fields)
	companies = _companies()
	rows = frappe.get_all(STORE, filters={"company": ["in", companies]}, fields=FIELDS, order_by="store_name, name")
	bin_doc = frappe.qb.DocType("Bin")

	quantities = ((frappe.qb.from_(bin_doc).select(bin_doc.warehouse, Sum(bin_doc.actual_qty).as_("qty"))
		.where(bin_doc.warehouse.isin([row.warehouse for row in rows]))
		.groupby(bin_doc.warehouse).run(as_dict=True)) if rows else [])
	quantities = {row.warehouse: row.qty for row in quantities}
	templates = {row.pos_template for row in rows}
	profiles = frappe.get_all("POS Profile", or_filters={"name": ["in", templates], OUTLET_FIELD: ["in", templates]},
		fields=["name", OUTLET_FIELD]) if templates else []
	templates_by_profile = {row.name: row.get(OUTLET_FIELD) or row.name for row in profiles}
	employees, shifts = defaultdict(set), defaultdict(int)
	for person in _people(list(templates_by_profile)):
		employees[templates_by_profile[person.profile]].add(person.user)
	for shift in _shifts(list(templates_by_profile)):
		shifts[templates_by_profile[shift.pos_profile]] += 1
	for row in rows:
		row.update(qty=quantities.get(row.warehouse, 0), employees=len(employees[row.pos_template]),
			open_shifts=shifts[row.pos_template])
	return {"stores": rows, "companies": companies, "can_manage": _can_manage()}


@_endpoint("POST", retry=True)
def create(**fields):
	_fields(fields, ("company", "store_name", "store_code", "address"))
	companies = _manage()
	company = _text(fields["company"])
	label = _text(fields["store_name"], 80)
	code = _text(fields["store_code"], 32).upper()
	address = _text(fields["address"], 500)
	if company not in companies:
		_fail("forbidden", "Организация недоступна.", 403)
	if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{0,31}", code):
		_fail("invalid_code", "Используйте латинские буквы, цифры, дефис или подчёркивание в коде точки.")
	frappe.db.get_value("Company", company, "name", for_update=True)
	name = "RS-" + _hash([company, code])[:24]
	if prior := frappe.db.get_value(STORE, name, FIELDS, as_dict=True, for_update=True):
		if (prior.store_name, prior.address) != (label, address):
			_fail("key_conflict", "Этот код уже используется другой торговой точкой.", 409)
		return {"store": name}
	template_name = frappe.db.get_value(STORE, {"company": company}, "pos_template",
		order_by="creation asc, name asc")
	if not template_name:
		_fail("configuration", "Администратор должен настроить первый базовый профиль кассы организации.", 409)
	template = frappe.get_doc("POS Profile", template_name)
	root = frappe.db.get_value("Cost Center",
		{"company": company, "is_group": 1, "parent_cost_center": ["is", "not set"]})
	if not root or template.company != company or template.disabled or not template.update_stock:
		_fail("configuration", "Проверьте базовый профиль и дерево центров затрат организации.", 409)
	with _posting_permissions():
		# The code is immutable and distinguishes outlets even when their display names coincide.
		suffix = f" [{code}]"
		warehouse = frappe.get_doc({"doctype": "Warehouse", "warehouse_name": label + suffix,
			"company": company}).insert()
		center = frappe.get_doc({"doctype": "Cost Center", "cost_center_name": label + suffix,
			"parent_cost_center": root, "company": company}).insert()
		profile = frappe.copy_doc(template)
		profile.update({"name": name, "warehouse": warehouse.name, "cost_center": center.name,
			"write_off_cost_center": center.name, "applicable_for_users": []})
		profile.flags.name_set = True
		profile.insert()
	doc = frappe.get_doc({"doctype": STORE, "name": name, "store_name": label, "store_code": code,
		"company": company, "address": address, "warehouse": warehouse.name, "cost_center": center.name,
		"pos_template": profile.name, "active": 1})
	doc.flags.name_set = True
	doc.insert(ignore_permissions=True)
	return {"store": name}


@_endpoint("GET")
def detail(**fields):
	_fields(fields, ("store",))
	store = _get_store(fields["store"], _companies())
	profiles = _store_profiles([store.pos_template])
	shifts = _shifts(profiles)
	modes = defaultdict(set)
	if shifts:
		names = [shift.name for shift in shifts]
		for row in frappe.get_all("Payment Entry", filters={"retail_settlement_shift": ["in", names],
			"docstatus": 1}, fields=["retail_settlement_shift", "mode_of_payment"]):
			modes[row.retail_settlement_shift].add(row.mode_of_payment)
		for row in frappe.get_all("POS Opening Entry Detail", filters={"parent": ["in", names],
			"parenttype": "POS Opening Entry"}, fields=["parent", "mode_of_payment"]):
			modes[row.parent].add(row.mode_of_payment)
	for shift in shifts:
		invoices = get_session_invoices(shift.period_start_date, now_datetime(), shift.pos_profile, shift.user)
		shift.payment_modes = sorted(modes[shift.name] | {p.mode_of_payment for p in get_payments(invoices)})
	reports = []
	for name, label in (("Stock Balance", "Остатки товаров"), ("Stock Ledger", "История движения товаров")):
		report = frappe.db.get_value("Report", name, ["ref_doctype", "disabled"], as_dict=True)
		if (report and not report.disabled and frappe.has_permission(report.ref_doctype, "report")
			and frappe.get_doc("Report", name).is_permitted()):
			reports.append({"label": label, "url": f"/desk/query-report/{quote(name)}?company={quote(store.company)}"
				f"&warehouse={quote(store.warehouse)}"})
	return {"store": store, "employees": _people(profiles), "shifts": shifts, "reports": reports}


def _retail_prices(rows, profiles, currency):
	if not rows:
		return {}
	lists = {profile.selling_price_list for profile in profiles}
	eligible = frappe.get_all("Price List", filters={"name": ["in", lists], "currency": currency,
		"selling": 1, "enabled": 1}, pluck="name")
	ip = frappe.qb.DocType("Item Price")
	today = getdate()
	query = (frappe.qb.from_(ip).select(ip.item_code, ip.price_list, ip.uom, ip.packing_unit,
		ip.customer, ip.supplier, ip.price_list_rate)
		.where(ip.price_list.isin(eligible) & ip.item_code.isin({row.item_code for row in rows})
			& (IfNull(ip.batch_no, "") == "") & (IfNull(ip.valid_from, "2000-01-01") <= today)
			& (IfNull(ip.valid_upto, "2500-12-31") >= today)))
	candidates = defaultdict(list)
	for price in apply_item_price_order(apply_item_price_party_filter(query, ip, frappe._dict()), ip).run(as_dict=True):
		candidates[price.price_list, price.item_code].append(price)
	rates = {}
	uoms = {row.item_code: row.stock_uom for row in rows}
	for key, prices in candidates.items():
		uom = uoms[key[1]]
		matching = get_prices_fitting_packing_unit([price for price in prices if not price.uom or price.uom == uom], 1)
		if matching:
			rates[key] = matching[0].price_list_rate
	return rates


@_endpoint("GET")
def inventory(**fields):
	_fields(fields, ("store", "company", "category", "model", "sku", "size", "color"))
	companies = _companies()
	company = _text(fields["company"])
	if company not in companies:
		_fail("forbidden", "Организация недоступна.", 403)
	stores = frappe.get_all(STORE, filters={"company": company}, fields=FIELDS, order_by="store_name")
	if fields["store"]:
		selected = _get_store(fields["store"], [company])
		stores = [selected]
	if not stores:
		return {"rows": [], "totals": {}, "currency": frappe.db.get_value("Company", company, "default_currency")}
	bin_doc = frappe.qb.DocType("Bin")
	item = frappe.qb.DocType("Item")
	query = (frappe.qb.from_(bin_doc).join(item).on(item.name == bin_doc.item_code)
		.select(bin_doc.warehouse, bin_doc.item_code, bin_doc.actual_qty, bin_doc.stock_value,
			item.item_name, item.item_group, item.stock_uom, item.variant_of)
		.where(bin_doc.warehouse.isin([row.warehouse for row in stores]) & (bin_doc.actual_qty != 0)))
	for field, column in (("category", item.item_group), ("sku", item.item_code)):
		if fields[field]:
			query = query.where(column == _text(fields[field]))
	if fields["model"]:
		model = _text(fields["model"])
		query = query.where((item.variant_of == model) | (item.item_code == model))
	variant = frappe.qb.DocType("Item Variant Attribute")
	for field, names in (("size", ["Размер", "Размер RT2", "Size"]), ("color", ["Цвет", "Цвет RT2", "Color", "Colour"])):
		if fields[field]:
			matches = (frappe.qb.from_(variant).select(variant.parent)
				.where(variant.attribute.isin(names) & (variant.attribute_value == _text(fields[field]))))
			query = query.where(item.name.isin(matches))
	rows = query.orderby(item.item_code, bin_doc.warehouse).run(as_dict=True)
	totals = {"qty": 0, "cost": 0, "selling": 0, "unpriced": 0}
	currency = frappe.db.get_value("Company", company, "default_currency")
	profiles = frappe.get_all("POS Profile", filters={"name": ["in", [store.pos_template for store in stores]]},
		fields=["name", "selling_price_list"])
	rates = _retail_prices(rows, profiles, currency)
	prices_by_template = {profile.name: profile.selling_price_list for profile in profiles}
	by_warehouse = {store.warehouse: store for store in stores}
	for row in rows:
		store = by_warehouse[row.warehouse]
		row.store_name = store.store_name
		row.selling_rate = rates.get((prices_by_template.get(store.pos_template), row.item_code))
		row.selling_value = row.actual_qty * row.selling_rate if row.selling_rate is not None else None
		totals["qty"] += row.actual_qty
		totals["cost"] += row.stock_value
		totals["selling"] += row.selling_value or 0
		totals["unpriced"] += row.selling_rate is None
	return {"rows": rows, "totals": totals, "currency": currency}


@_endpoint("GET")
def search(**fields):
	_fields(fields, ("store", "query"))
	store = _get_store(fields["store"], _companies())
	term = _text(fields["query"], 80)
	item = frappe.qb.DocType("Item")
	barcode = frappe.qb.DocType("Item Barcode")
	bin_doc = frappe.qb.DocType("Bin")
	codes = frappe.qb.from_(barcode).select(barcode.parent).where(barcode.barcode == term)
	mask = "%" + term.lower().replace("%", "").replace("_", "") + "%"
	return (frappe.qb.from_(item).join(bin_doc).on(bin_doc.item_code == item.name)
		.select(item.item_code, item.item_name, bin_doc.actual_qty)
		.where((bin_doc.warehouse == store.warehouse) & (bin_doc.actual_qty > 0)
			& (item.disabled == 0) & (item.is_stock_item == 1) & (item.has_variants == 0)
			& (Lower(item.item_code).like(mask) | Lower(item.item_name).like(mask) | item.name.isin(codes)))
		.orderby(item.item_code).limit(30).run(as_dict=True))


@_endpoint("POST", retry=True)
def transfer(**fields):
	_fields(fields, ("source", "target", "items", "key"))
	companies = _companies()
	source = _get_store(fields["source"], companies)
	target = _get_store(fields["target"], companies)
	if source.company != target.company or source.warehouse == target.warehouse:
		_fail("invalid_stores", "Выберите разные торговые точки одной организации.")
	key = fields["key"]
	if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
		_fail("invalid_key", "Передайте ключ операции длиной от 16 до 80 символов.")
	items = fields["items"]
	if not isinstance(items, list) or not 1 <= len(items) <= 100:
		_fail("invalid_items", "Укажите от 1 до 100 позиций.")
	basket = {}
	for row in items:
		if not isinstance(row, dict) or set(row) != {"sku", "qty"}:
			_fail("invalid_items", "Укажите артикул и количество каждой позиции.")
		code, qty = _text(row["sku"]), row["qty"]
		if code in basket or type(qty) is not int or not 1 <= qty <= 1000000:
			_fail("invalid_items", "Укажите уникальные артикулы и целые положительные количества.")
		basket[code] = qty
	source, target = _lock_stores(source, target)
	req = _hash([frappe.session.user, source.company, key])
	fingerprint = _hash([source.name, target.name, sorted(basket.items())])
	if prior := frappe.db.get_value(REQUEST, req, ["fingerprint", "stock_entry"], as_dict=True, for_update=True):
		if prior.fingerprint != fingerprint:
			_fail("key_conflict", "Этот ключ уже использован для другого перемещения.", 409)
		return {"document": prior.stock_entry}
	if not source.active or not target.active:
		_fail("store_inactive", "Выберите работающие точки.", 409)
	if frappe.db.get_single_value("Stock Settings", "allow_negative_stock"):
		_fail("configuration", "Отключите отрицательные остатки в настройках склада.", 409)
	lines = []
	for code, qty in sorted(basket.items()):
		product = frappe.db.get_value("Item", code, ["disabled", "is_stock_item", "has_variants",
			"has_serial_no", "has_batch_no", "stock_uom"], as_dict=True)
		if not product or product.disabled or not product.is_stock_item or product.has_variants or (
			product.has_serial_no or product.has_batch_no
		):
			_fail("invalid_items", f"Артикул {code} недоступен для перемещения.")
		available = frappe.db.get_value("Bin", {"warehouse": source.warehouse, "item_code": code},
			"actual_qty", for_update=True)
		if flt(available) < qty:
			_fail("insufficient_stock", f"Недостаточно товара на складе отправителя ({code}).", 409)
		lines.append({"item_code": code, "qty": qty, "uom": product.stock_uom,
			"stock_uom": product.stock_uom, "conversion_factor": 1, "s_warehouse": source.warehouse,
			"t_warehouse": target.warehouse, "cost_center": source.cost_center})
	actor = frappe.session.user
	doc = frappe.get_doc({"doctype": "Stock Entry", "purpose": "Material Transfer",
		"stock_entry_type": "Material Transfer", "company": source.company, "from_warehouse": source.warehouse,
		"to_warehouse": target.warehouse, "items": lines, "owner": actor, "modified_by": actor,
		"creation": now_datetime(), "modified": now_datetime()})
	doc.flags.keep_user_and_timestamp = True
	with _posting_permissions():
		doc.insert().submit()
	log = frappe.get_doc({"doctype": REQUEST, "name": req, "fingerprint": fingerprint, "stock_entry": doc.name})
	log.flags.name_set = True
	log.insert(ignore_permissions=True)
	return {"document": doc.name}


@_endpoint("GET")
def history(**fields):
	_fields(fields, ("store",))
	store = _get_store(fields["store"], _companies())
	locations = frappe.get_all(STORE, filters={"company": store.company}, fields=["warehouse", "store_name"])
	names = {row.warehouse: row.store_name for row in locations}
	entry = frappe.qb.DocType("Stock Entry")
	line = frappe.qb.DocType("Stock Entry Detail")
	between = line.s_warehouse.isin(list(names)) & line.t_warehouse.isin(list(names))
	related = (line.s_warehouse == store.warehouse) | (line.t_warehouse == store.warehouse)
	selected = (frappe.qb.from_(entry).join(line).on(line.parent == entry.name)
		.select(entry.name, entry.posting_date, entry.posting_time)
		.where((entry.company == store.company) & (entry.purpose == "Material Transfer") & between & related)
		.distinct().orderby(entry.posting_date, entry.posting_time, entry.name, order=Order.desc)
		.limit(100).run(pluck=True))
	if not selected:
		return []
	rows = (frappe.qb.from_(entry).join(line).on(line.parent == entry.name)
		.select(entry.name, entry.posting_date, entry.posting_time, entry.docstatus, entry.owner,
			line.item_code, line.transfer_qty, line.s_warehouse, line.t_warehouse)
		.where(entry.name.isin(selected) & between & related)
		.orderby(entry.posting_date, entry.posting_time, entry.name, order=Order.desc)
		.orderby(line.idx).run(as_dict=True))
	documents = {}
	for row in rows:
		if row.name not in documents:
			can_read = frappe.has_permission("Stock Entry", "read", doc=row.name)
			documents[row.name] = {key: row[key] for key in ("name", "posting_date", "posting_time", "docstatus", "owner")}
			documents[row.name].update(author=frappe.utils.get_fullname(row.owner), items=[], url=f"/desk/stock-entry/{quote(row.name)}" if can_read else None)
		documents[row.name]["items"].append({"sku": row.item_code, "qty": row.transfer_qty,
			"source": names[row.s_warehouse], "target": names[row.t_warehouse]})
	return list(documents.values())


def _drafts(warehouse):
	entry = frappe.qb.DocType("Stock Entry")
	line = frappe.qb.DocType("Stock Entry Detail")
	if (frappe.qb.from_(entry).join(line).on(line.parent == entry.name).select(entry.name)
		.where((entry.docstatus == 0) & ((line.s_warehouse == warehouse) | (line.t_warehouse == warehouse)))
		.limit(1).run()):
		return True
	for doctype, child in (("Purchase Receipt", "Purchase Receipt Item"),
		("Stock Reconciliation", "Stock Reconciliation Item"), ("Delivery Note", "Delivery Note Item"),
		("Sales Invoice", "Sales Invoice Item"), ("Purchase Invoice", "Purchase Invoice Item")):
		doc, row = frappe.qb.DocType(doctype), frappe.qb.DocType(child)
		query = (frappe.qb.from_(doc).join(row).on(row.parent == doc.name).select(doc.name)
			.where((doc.docstatus == 0) & (row.warehouse == warehouse)))
		if doctype in ("Sales Invoice", "Purchase Invoice"):
			query = query.where(doc.update_stock == 1)
		if query.limit(1).run():
			return True
	return False


@_endpoint("POST", retry=True)
def set_active(**fields):
	_fields(fields, ("store", "active"))
	if type(fields["active"]) is not bool:
		_fail("invalid_fields", "Укажите новое состояние торговой точки.")
	store, = _lock_stores(_get_store(fields["store"], _manage()))
	if bool(store.active) == fields["active"]:
		return {"active": fields["active"]}
	if not fields["active"]:
		profiles = _store_profiles([store.pos_template])
		if _shifts(profiles):
			_fail("open_shifts", "Закройте открытые кассовые смены.", 409)
		if frappe.db.exists("Bin", {"warehouse": store.warehouse, "actual_qty": ["!=", 0]}):
			_fail("stock_exists", "Переместите остатки с торговой точки.", 409)
		if _drafts(store.warehouse):
			_fail("drafts_exist", "Завершите складские черновики этой точки.", 409)
		if any(row.enabled for row in _people(profiles)):
			_fail("staff_exists", "Переведите или заблокируйте активных кассиров.", 409)
	doc = frappe.get_doc(STORE, store.name)
	doc.active = fields["active"]
	doc.save(ignore_permissions=True)
	return {"active": fields["active"]}


@_endpoint("POST", retry=True)
def settle_shift(**fields):
	_fields(fields, ("store", "shift", "counted"))
	store, = _lock_stores(_get_store(fields["store"], _manage()))
	opening = frappe.db.get_value("POS Opening Entry", _text(fields["shift"]),
		["company", "pos_profile", "user", "status", "docstatus"], as_dict=True)
	if (not opening or opening.company != store.company or opening.status != "Open" or opening.docstatus != 1
		or opening.pos_profile not in _store_profiles([store.pos_template])):
		_fail("forbidden", "Открытая смена недоступна.", 403)
	if frappe.db.get_value("User", opening.user, "enabled"):
		_fail("active_cashier", "Активный кассир закрывает свою смену самостоятельно.", 409)
	return _close_opening(fields["shift"], opening.pos_profile, fields["counted"])
