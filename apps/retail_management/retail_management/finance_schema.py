import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from retail_management.finance import ROLE


def install():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc(doctype="Role", role_name=ROLE, desk_access=0).insert(ignore_permissions=True)
	spec = {
		"Purchase Invoice": [
			("retail_expense_category", "Категория расхода", "Link", "Retail Expense Category"),
			("retail_expense_kind", "Классификация расхода", "Data", None),
			("retail_finance_common", "Общий расход", "Check", None),
		],
		"Journal Entry": [("retail_finance_operation", "Вид денежной операции", "Data", None)],
	}
	missing = {}
	for dt, fields in spec.items():
		missing[dt] = [
			{"fieldname": name, "label": label, "fieldtype": kind, "options": options,
				"read_only": 1, "no_copy": 1, "print_hide": 1}
			for name, label, kind, options in fields
			if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": name})
		]
	create_custom_fields({dt: fields for dt, fields in missing.items() if fields})
