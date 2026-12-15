import frappe

ROLE = "Retail Excel Manager"
JOB = "Retail Excel Job"
CODE = "Retail Import Code"


def install():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 0}).insert(ignore_permissions=True)
	frappe.db.add_index(JOB, ["company", "semantic_hash", "status"], index_name="retail_excel_semantic")
	frappe.db.add_index(CODE, ["company", "kind", "source_code"], index_name="retail_excel_codes")
