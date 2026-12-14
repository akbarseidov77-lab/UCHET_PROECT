"""Connect native ERPNext document entry points to registered outlets."""

import frappe

from retail_management.store_model import STORE


def _locations(doc):
	rows = doc.get("items") or []
	if doc.doctype == "Stock Entry":
		return {warehouse for row in rows for warehouse in (row.s_warehouse, row.t_warehouse) if warehouse}
	if doc.doctype == "POS Opening Entry":
		warehouse = frappe.db.get_value("POS Profile", doc.pos_profile, "warehouse")
		return {warehouse} if warehouse else set()
	warehouses = {row.warehouse for row in rows if row.get("warehouse")}
	if doc.get("retail_return_store"):
		warehouses.add(frappe.db.get_value(STORE, doc.retail_return_store, "warehouse"))
	if doc.get("pos_profile"):
		warehouse = frappe.db.get_value("POS Profile", doc.pos_profile, "warehouse")
		if warehouse:
			warehouses.add(warehouse)
	return warehouses


def _registered(doc, *, lock=False):
	keys = _locations(doc)
	if not keys:
		return {}
	fields = ["warehouse", "cost_center", "active"]
	rows = frappe.get_all(STORE, filters={"warehouse": ["in", list(keys)], "company": doc.company}, fields=fields)
	if lock:
		for row in sorted(rows, key=lambda row: row.warehouse):
			frappe.db.get_value("Warehouse", row.warehouse, "name", for_update=True)
		rows = [frappe.db.get_value(STORE, {"warehouse": row.warehouse}, fields, as_dict=True,
			for_update=True) for row in rows]
	return {row.warehouse: row for row in rows}


def verify_posting(doc, method=None):
	if doc.doctype in ("Sales Invoice", "Purchase Invoice") and not doc.update_stock and not doc.get("pos_profile"):
		return
	stores = _registered(doc, lock=True)
	if not doc.get("is_return") and any(not store.active for store in stores.values()):
		frappe.throw("Работа торговой точки приостановлена.")


def lock_for_cancellation(doc, method=None):
	if doc.doctype not in ("Sales Invoice", "Purchase Invoice") or doc.update_stock:
		_registered(doc, lock=True)


def assign_cost_centers(doc, method=None):
	if doc.doctype == "Stock Entry" and doc.purpose not in ("Material Receipt", "Material Issue"):
		return
	if doc.doctype == "Sales Invoice" and doc.is_return:
		if doc.return_against:
			_validate_return(doc)
		return
	stores = _registered(doc)
	for row in doc.items:
		warehouse = (row.s_warehouse or row.t_warehouse) if doc.doctype == "Stock Entry" else row.warehouse
		if warehouse in stores:
			row.cost_center = stores[warehouse].cost_center


def retain_transfer(doc, method=None):
	if doc.purpose == "Material Transfer" and doc.docstatus and _registered(doc):
		frappe.throw("История межмагазинного перемещения сохраняется. Используйте отмену и корректировку.")


def _validate_return(doc):
	original = frappe.get_all("Sales Invoice Item", filters={"parent": doc.return_against},
		fields=["name", "item_code", "warehouse", "cost_center"])
	outlets = set(frappe.get_all(STORE, filters={"company": doc.company,
		"warehouse": ["in", [row.warehouse for row in original if row.warehouse]]}, pluck="warehouse"))
	if not outlets:
		return
	by_id = {row.name: row for row in original}
	quarantine = {}
	if doc.flags.get("retail_adjustment") and doc.retail_return_store:
		quarantine = {row.name: row.retail_quarantine_kind for row in frappe.get_all("Warehouse",
			filters={"company": doc.company, "retail_quarantine_store": doc.retail_return_store, "disabled": 0},
			fields=["name", "retail_quarantine_kind"])}
	for row in doc.items:
		source = by_id.get(row.sales_invoice_item)
		expected = {"review": "review", "damaged": "issue", "defect": "issue"}.get(row.retail_return_condition)
		if (not source or (row.item_code, row.cost_center) != (source.item_code, source.cost_center)
			or (row.warehouse != source.warehouse and (not expected or quarantine.get(row.warehouse) != expected))):
			frappe.throw("Возврат должен сохранить склад и центр затрат строки исходной продажи.")
