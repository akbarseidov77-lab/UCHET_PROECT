import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

OUTLET_FIELD = "retail_outlet_template"


def install():
	from retail_management.store_model import migrate
	from retail_management.barcode_schema import install as install_barcodes
	from retail_management.catalog_schema import install as install_catalog
	from retail_management.finance_schema import install as install_finance
	from retail_management.excel_schema import install as install_excel
	from retail_management.inventory_schema import install as install_inventory
	from retail_management.purchase_schema import install as install_purchases
	from retail_management.returns_schema import install as install_returns

	if not frappe.db.exists("Custom Field", {"dt": "POS Profile", "fieldname": OUTLET_FIELD}):
		create_custom_fields({"POS Profile": [{
			"fieldname": OUTLET_FIELD, "label": "Базовый профиль торговой точки",
			"fieldtype": "Link", "options": "POS Profile", "insert_after": "warehouse", "read_only": 1,
		}]})
	migrate()
	install_catalog()
	install_purchases()
	install_inventory()
	install_barcodes()
	install_returns()
	install_finance()
	install_excel()
	frappe.db.add_index("POS Opening Entry", ["pos_profile", "docstatus", "status"],
		index_name="retail_opening_profile_status")


def after_install():
	from retail_management.demo import install_if_enabled

	install()
	install_if_enabled()
