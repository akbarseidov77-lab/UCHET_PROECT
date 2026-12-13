import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

OUTLET_FIELD = "retail_outlet_template"


def install():
	if not frappe.db.exists("Custom Field", {"dt": "POS Profile", "fieldname": OUTLET_FIELD}):
		create_custom_fields({"POS Profile": [{
			"fieldname": OUTLET_FIELD, "label": "Базовый профиль торговой точки",
			"fieldtype": "Link", "options": "POS Profile", "insert_after": "warehouse", "read_only": 1,
		}]})


def after_install():
	from retail_management.demo import install_if_enabled

	install()
	install_if_enabled()
