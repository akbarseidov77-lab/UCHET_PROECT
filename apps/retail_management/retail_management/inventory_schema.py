import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

ROLE = "Retail Inventory Manager"
KIND = "retail_inventory_kind"
ORIGINAL_DATE = "retail_original_receipt_date"
BASIS = "retail_loss_reference"


def install():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
	fields = (
		(KIND, "Вид складской операции", "Data"),
		(ORIGINAL_DATE, "Первоначальное поступление", "Date"),
		(BASIS, "Основание потери", "Data"),
	)
	missing = [{"fieldname": fieldname, "label": label, "fieldtype": fieldtype,
		"insert_after": "remarks", "read_only": 1, "no_copy": 1}
		for fieldname, label, fieldtype in fields if not frappe.get_meta("Stock Entry").has_field(fieldname)]
	if missing:
		create_custom_fields({"Stock Entry": missing})
