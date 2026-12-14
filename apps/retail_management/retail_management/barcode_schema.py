"""Barcode metadata and role for retail label operations."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

ROLE = "Retail Label Manager"
INTERNAL = "retail_internal_code"
PREFERRED = "retail_preferred_code"
FORMAT = "retail_barcode_format"


def install():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
	fields = [
		{"fieldname": INTERNAL, "fieldtype": "Check", "label": "Внутренний код магазина",
			"read_only": 1, "no_copy": 1, "insert_after": "barcode_type"},
		{"fieldname": FORMAT, "fieldtype": "Select", "label": "Формат для печати",
			"options": "\nCode 128\nEAN-13\nEAN-8\nUPC-A\nUPC-E", "no_copy": 1, "insert_after": INTERNAL},
		{"fieldname": PREFERRED, "fieldtype": "Check", "label": "Предпочтительный для печати",
			"no_copy": 1, "insert_after": FORMAT},
	]
	missing = [field for field in fields if not frappe.get_meta("Item Barcode").has_field(field["fieldname"])]
	if missing:
		create_custom_fields({"Item Barcode": missing})
