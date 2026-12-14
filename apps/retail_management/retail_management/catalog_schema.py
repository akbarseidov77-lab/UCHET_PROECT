"""Supported custom fields and standard variant dictionaries."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

ARCHIVED = "retail_catalog_archived"
SEASON = "retail_season"
LEGACY = "retail_legacy_sku"
ATTRIBUTES = ("Размер", "Цвет")
ALIASES = (("Размер", "Размер RT2", "Size"), ("Цвет", "Цвет RT2", "Color", "Colour"))
SIZES = ("40", "42", "44", "46", "48", "50", "XS", "S", "M", "L", "XL", "XXL", "Универсальный")
COLORS = ("Чёрный", "Белый", "Бордовый", "Синий")
CATEGORIES = ("Платья", "Брюки", "Блузки", "Рубашки", "Юбки", "Джинсы", "Костюмы", "Футболки",
	"Свитеры", "Кардиганы", "Верхняя одежда", "Аксессуары")


def install():
	fields = {
		"Item": [
			{"fieldname": ARCHIVED, "fieldtype": "Check", "label": "Архив каталога",
				"insert_after": "disabled", "default": "0", "read_only": 1},
			{"fieldname": SEASON, "fieldtype": "Data", "label": "Сезон", "insert_after": "brand"},
			{"fieldname": LEGACY, "fieldtype": "Data", "label": "Прежний артикул", "insert_after": "item_code"},
		],
		"Item Group": [{"fieldname": ARCHIVED, "fieldtype": "Check", "label": "Архив каталога",
			"insert_after": "is_group", "default": "0", "read_only": 1}],
	}
	missing = {doctype: [field for field in rows if not frappe.db.exists("Custom Field",
		{"dt": doctype, "fieldname": field["fieldname"]})] for doctype, rows in fields.items()}
	create_custom_fields({doctype: rows for doctype, rows in missing.items() if rows})
	for name, values in zip(ATTRIBUTES, (SIZES, COLORS), strict=True):
		if not frappe.db.exists("Item Attribute", name):
			frappe.get_doc({"doctype": "Item Attribute", "attribute_name": name,
				"item_attribute_values": [{"attribute_value": value, "abbr": f"R{index:04d}"}
					for index, value in enumerate(values, 1)]}).insert(ignore_permissions=True)
	if frappe.conf.get("retail_demo") == 1:
		root = frappe.db.get_value("Item Group", {"parent_item_group": ["is", "not set"]})
		if root:
			for name in CATEGORIES:
				if not frappe.db.exists("Item Group", name):
					frappe.get_doc({"doctype": "Item Group", "item_group_name": name,
						"parent_item_group": root, "is_group": 1}).insert(ignore_permissions=True)
