"""Outlet registry. Operational documents retain the original ERPNext links."""

import frappe

STORE = "Retail Store"
MANAGER = "Retail Store Manager"
FIELDS = ("name", "store_name", "store_code", "address", "active", "company",
	"warehouse", "cost_center", "pos_template", "creation")


def migrate():
	if not frappe.db.exists("Role", MANAGER):
		frappe.get_doc({"doctype": "Role", "role_name": MANAGER, "desk_access": 1}).insert(
			ignore_permissions=True
		)
	from retail_management.cashier import _hash
	from retail_management.staff_schema import OUTLET_FIELD

	profiles = frappe.get_all("POS Profile",
		filters={"warehouse": ["is", "set"], "update_stock": 1, OUTLET_FIELD: ["is", "not set"]},
		fields=["name", "company", "warehouse", "cost_center", "disabled"], order_by="name")
	by_warehouse = {}
	for profile in profiles:
		by_warehouse.setdefault(profile.warehouse, []).append(profile)
	for warehouse, candidates in by_warehouse.items():
		if len(candidates) != 1 or frappe.db.exists(STORE, {"warehouse": warehouse}):
			continue
		profile = candidates[0]
		if not frappe.db.exists("Warehouse", {"name": warehouse, "company": profile.company, "is_group": 0}):
			continue
		if not frappe.db.exists("Cost Center", {"name": profile.cost_center, "company": profile.company, "is_group": 0}):
			continue
		key = _hash([profile.company, warehouse])
		doc = frappe.get_doc({
			"doctype": STORE, "name": f"RS-{key[:24]}", "store_name": profile.name,
			"store_code": f"LEGACY-{key[:12].upper()}", "company": profile.company,
			"warehouse": warehouse, "cost_center": profile.cost_center,
			"pos_template": profile.name, "active": not profile.disabled,
		})
		doc.flags.name_set = True
		doc.insert(ignore_permissions=True)


def ensure_active(warehouse, *, lock=False):
	from retail_management.cashier import _fail

	store = frappe.db.get_value(STORE, {"warehouse": warehouse}, ["name", "active"], as_dict=True, for_update=lock)
	if store and not store.active:
		_fail("store_inactive", "Работа торговой точки приостановлена.", 409)
