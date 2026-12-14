import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

ARCHIVED = "retail_supplier_archived"
ROLE = "Retail Purchase Manager"


def install():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
	if not frappe.db.exists("Custom Field", {"dt": "Supplier", "fieldname": ARCHIVED}):
		create_custom_fields({"Supplier": [{"fieldname": ARCHIVED, "fieldtype": "Check",
			"label": "Архив поставщиков", "insert_after": "disabled", "default": "0", "read_only": 1}]})


def verify_supplier(doc, method=None):
	if not doc.supplier or doc.get("is_return") or not frappe.get_meta("Supplier").has_field(ARCHIVED):
		return
	if doc.doctype == "Purchase Invoice" and all(row.purchase_receipt for row in doc.items):
		return
	if frappe.db.get_value("Supplier", doc.supplier, ARCHIVED, for_update=True):
		frappe.throw("Поставщик архивирован. Активируйте его для новой закупки.")
