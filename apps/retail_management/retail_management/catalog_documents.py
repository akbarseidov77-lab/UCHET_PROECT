"""Protect retail archive and identifier semantics in native document entry points."""

import frappe

from retail_management.catalog_schema import ARCHIVED
from retail_management.barcode_schema import INTERNAL

HISTORY = (
	"Stock Ledger Entry", "Sales Invoice Item", "POS Invoice Item", "Purchase Receipt Item",
	"Purchase Invoice Item", "Stock Entry Detail", "Delivery Note Item", "Purchase Order Item",
)


def protect_sku(doc, method=None, old=None, new=None, merge=False):
	if (frappe.get_meta("Item Barcode").has_field(INTERNAL)
		and frappe.db.exists("Item Barcode", {"parenttype": "Item", "parent": doc.name, INTERNAL: 1})):
		frappe.throw("Артикул имеет постоянный внутренний штрихкод. Используйте архив.")
	if any(frappe.db.exists(doctype, {"item_code": doc.name}) for doctype in HISTORY):
		frappe.throw("Артикул связан с учётными документами. Сохраните карточку и её идентификатор.")


def verify_available(doc, method=None):
	if not frappe.get_meta("Item").has_field(ARCHIVED):
		return
	codes = {row.item_code for row in doc.items}
	for code in sorted(codes):
		item = frappe.db.get_value("Item", code, ["name", ARCHIVED], as_dict=True, for_update=True)
		return_issue = doc.doctype == "Stock Entry" and doc.flags.get("retail_adjustment") and doc.retail_customer_return
		if item and item.get(ARCHIVED) and not (doc.get("is_return") or return_issue):
			frappe.throw(f"Артикул {code} архивирован.")
		# Mark the posting in the same transaction without changing the catalog modification date.
		# A concurrent archive cannot then use a prior stock snapshot on repeatable-read databases.
		if item:
			frappe.db.set_value("Item", code, ARCHIVED, item.get(ARCHIVED) or 0, update_modified=False)
