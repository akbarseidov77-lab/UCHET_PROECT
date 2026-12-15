"""Supplier directory using native Supplier, Contact and Address."""

import frappe
from frappe.query_builder.functions import Lower, Sum
from frappe.utils import validate_email_address

from retail_management import purchase_access
from retail_management.cashier import _endpoint, _fail, _fields, _text
from retail_management.catalog import _input
from retail_management.purchase_schema import ARCHIVED

PAGE = 30
FIELDS = ("name", "supplier_name", "supplier_type", "supplier_group", "tax_id", "supplier_details",
	"supplier_primary_contact", "supplier_primary_address", ARCHIVED, "disabled", "creation")


def _supplier(name, *, lock=False):
	record = frappe.db.get_value("Supplier", _text(name), FIELDS, as_dict=True, for_update=lock)
	if not record:
		_fail("not_found", "Поставщик не найден.", 404)
	return record


@_endpoint("GET")
def listing(**fields):
	_fields(fields, ("company", "query", "status", "page"))
	company = purchase_access.company(fields["company"])
	page = str(fields["page"])
	if not page.isascii() or not page.isdigit() or not 1 <= int(page) <= 100000:
		_fail("invalid_page", "Неверный номер страницы.")
	page = int(page)
	supplier = frappe.qb.DocType("Supplier")
	query = frappe.qb.from_(supplier).select(*(supplier[field] for field in FIELDS)).where(
		supplier.is_internal_supplier == 0)
	if fields["query"]:
		mask = "%" + _input(fields["query"], 140).lower().replace("%", "").replace("_", "") + "%"
		query = query.where(Lower(supplier.supplier_name).like(mask) | Lower(supplier.name).like(mask))
	if fields["status"] == "active":
		query = query.where((supplier[ARCHIVED] == 0) & (supplier.disabled == 0))
	elif fields["status"] == "archived":
		query = query.where((supplier[ARCHIVED] == 1) | (supplier.disabled == 1))
	elif fields["status"]:
		_fail("invalid_status", "Выберите допустимый статус.")
	rows = query.orderby(supplier.supplier_name, supplier.name).offset((page - 1) * PAGE).limit(PAGE + 1).run(as_dict=True)
	numbers = _balances(company, [row.name for row in rows[:PAGE]])
	contacts = frappe.get_all("Contact", filters={"name": ["in", [row.supplier_primary_contact for row in rows
		if row.supplier_primary_contact]]}, fields=["name", "full_name", "phone", "email_id"])
	addresses = frappe.get_all("Address", filters={"name": ["in", [row.supplier_primary_address for row in rows
		if row.supplier_primary_address]]}, fields=["name", "city"])
	by_contact = {row.name: row for row in contacts}
	by_address = {row.name: row.city for row in addresses}
	for row in rows:
		contact = by_contact.get(row.supplier_primary_contact, {})
		row.update(phone=contact.get("phone"), email=contact.get("email_id"),
			city=by_address.get(row.supplier_primary_address), outstanding=numbers.get(row.name, 0),
			archived=bool(row.get(ARCHIVED) or row.disabled))
	return {"rows": rows[:PAGE], "page": page, "next": len(rows) > PAGE,
		"currency": frappe.db.get_value("Company", company, "default_currency")}


def _balances(company, names):
	if not names:
		return {}
	invoice = frappe.qb.DocType("Purchase Invoice")
	currency = frappe.db.get_value("Company", company, "default_currency")
	rows = (frappe.qb.from_(invoice).select(invoice.supplier, Sum(invoice.outstanding_amount).as_("outstanding"))
		.where((invoice.docstatus == 1) & (invoice.company == company) & invoice.supplier.isin(names)
			& (invoice.party_account_currency == currency)).groupby(invoice.supplier).run(as_dict=True))
	return {row.supplier: row.outstanding for row in rows}


@_endpoint("GET")
def detail(**fields):
	_fields(fields, ("company", "supplier", "store", "from_date", "to_date"))
	company = purchase_access.company(fields["company"])
	row = _supplier(fields["supplier"])
	contact = frappe.db.get_value("Contact", row.supplier_primary_contact,
		["first_name", "phone", "email_id"], as_dict=True) if row.supplier_primary_contact else {}
	address = frappe.db.get_value("Address", row.supplier_primary_address,
		["city", "address_line1"], as_dict=True) if row.supplier_primary_address else {}
	from retail_management.purchase_views import supplier_summary

	return {"supplier": row, "contact": contact or {}, "address": address or {},
		"summary": supplier_summary(company, row.name, fields),
		"outstanding": _balances(company, [row.name]).get(row.name, 0),
		"currency": frappe.db.get_value("Company", company, "default_currency")}


def _linked(doctype, name, supplier, values):
	if name:
		doc = frappe.get_doc(doctype, name)
		# A primary address/contact may intentionally be shared. Make an independent record for edits.
		if len(doc.links) != 1 or doc.links[0].link_doctype != "Supplier" or doc.links[0].link_name != supplier:
			name = None
	if not name:
		doc = frappe.get_doc({"doctype": doctype, "links": [{"link_doctype": "Supplier", "link_name": supplier}]})
	doc.update(values)
	return doc.save(ignore_permissions=True).name


@_endpoint("POST", retry=True, sensitive=True)
def save(**fields):
	_fields(fields, ("company", "supplier", "label", "supplier_type", "tax_id", "comment", "person",
		"phone", "email", "city", "address"))
	company = purchase_access.company(fields["company"])
	return _save_supplier(company, fields)


def _save_supplier(company, fields):
	label = _input(fields["label"], 120)
	kind = fields["supplier_type"]
	if kind not in ("Company", "Individual"):
		_fail("invalid_fields", "Выберите тип поставщика.")
	phone, email, person, city, address = [_input(fields[field], 140, optional=True)
		for field in ("phone", "email", "person", "city", "address")]
	if email and (not validate_email_address(email) or any(char.isspace() or char in ",;" for char in email)):
		_fail("invalid_email", "Укажите один корректный адрес электронной почты.")
	if bool(city) != bool(address):
		_fail("invalid_address", "Для почтового адреса укажите и город, и улицу с номером дома.")
	if fields["supplier"]:
		row = _supplier(fields["supplier"], lock=True)
		if row.disabled:
			_fail("disabled", "Поставщик отключён в ERPNext. Проверьте настройки.", 409)
		doc = frappe.get_doc("Supplier", row.name)
	else:
		if frappe.db.exists("Supplier", {"supplier_name": label}):
			_fail("duplicate_supplier", "Поставщик с таким названием уже существует.", 409)
		group = frappe.db.get_single_value("Buying Settings", "supplier_group")
		group = group or frappe.db.get_value("Supplier Group", {"is_group": 0}, "name", order_by="name")
		if not group:
			_fail("configuration", "Настройте группу поставщиков в ERPNext.", 409)
		doc = frappe.get_doc({"doctype": "Supplier", "supplier_group": group})
	doc.update({"supplier_name": label, "supplier_type": kind,
		"tax_id": _input(fields["tax_id"], 40, optional=True),
		"supplier_details": frappe.utils.sanitize_html(_input(fields["comment"], 2000, optional=True))})
	doc.save(ignore_permissions=True)
	if person or phone or email:
		contact = _linked("Contact", doc.supplier_primary_contact, doc.name, {
			"first_name": person or label, "email_ids": [{"email_id": email, "is_primary": 1}] if email else [],
			"phone_nos": [{"phone": phone, "is_primary_phone": 1}] if phone else []})
	else:
		contact = None
	if address:
		address_name = _linked("Address", doc.supplier_primary_address, doc.name, {
			"address_title": label, "address_type": "Billing", "city": city, "address_line1": address,
			"country": frappe.db.get_value("Company", company, "country")})
	else:
		address_name = None
	doc.reload()
	doc.update({"supplier_primary_contact": contact, "supplier_primary_address": address_name})
	doc.save(ignore_permissions=True)
	return {"supplier": doc.name}


@_endpoint("POST", retry=True)
def set_active(**fields):
	_fields(fields, ("company", "supplier", "active"))
	purchase_access.company(fields["company"])
	if type(fields["active"]) is not bool:
		_fail("invalid_fields", "Укажите состояние поставщика.")
	row = _supplier(fields["supplier"], lock=True)
	if row.disabled and fields["active"]:
		_fail("disabled", "Поставщик отключён штатной настройкой ERPNext.", 409)
	doc = frappe.get_doc("Supplier", row.name)
	doc.set(ARCHIVED, not fields["active"])
	doc.save(ignore_permissions=True)
	return {"active": fields["active"]}
