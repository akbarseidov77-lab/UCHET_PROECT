app_name = "retail_management"
app_title = "Retail Management"
app_publisher = "UCHET_PROECT"
app_description = "Clothing retail configuration and extensions"
app_version = "0.1.0"
app_license = "GPL-3.0"
required_apps = ["erpnext"]
after_install = "retail_management.staff_schema.after_install"
after_migrate = "retail_management.staff_schema.install"
auth_hooks = ["retail_management.cashier_access.enforce_http_boundary"]
role_home_page = {
	"Retail Pilot Cashier": "/retail-cashier",
	"Retail Store Owner": "/retail-owner",
}

doc_events = {
	"POS Opening Entry": {"before_submit": "retail_management.store_documents.verify_posting"},
	"POS Invoice": {"before_submit": "retail_management.store_documents.verify_posting"},
	"Sales Invoice": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": "retail_management.store_documents.verify_posting",
	},
	"Stock Entry": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": "retail_management.store_documents.verify_posting",
		"on_trash": "retail_management.store_documents.retain_transfer",
	},
	"Purchase Receipt": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": "retail_management.store_documents.verify_posting",
	},
	"Purchase Invoice": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": "retail_management.store_documents.verify_posting",
	},
	"Delivery Note": {"before_submit": "retail_management.store_documents.verify_posting"},
	"Stock Reconciliation": {"before_submit": "retail_management.store_documents.verify_posting"},
}
