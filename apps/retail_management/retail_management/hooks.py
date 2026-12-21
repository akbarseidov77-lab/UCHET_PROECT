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
	"Retail Purchase Manager": "/retail-purchases",
	"Retail Inventory Manager": "/retail-inventory",
	"Retail Label Manager": "/retail-labels",
	"Retail Finance Manager": "/retail-finance",
	"Retail Excel Manager": "/retail-excel",
}

doc_events = {
	"Item Price": {
		"before_validate": "retail_management.pos_pricing.lock_price_item",
		"on_trash": "retail_management.pos_pricing.lock_price_item",
		"before_rename": "retail_management.pos_pricing.lock_price_item",
	},
	"POS Closing Entry": {"before_validate": "retail_management.pos.lock_closing_outlet"},
	"Purchase Order": {"before_submit": "retail_management.purchase_schema.verify_supplier"},
	"Item": {"before_validate": "retail_management.barcodes.protect_codes",
		"before_rename": "retail_management.catalog_documents.protect_sku",
		"on_trash": "retail_management.catalog_documents.protect_sku"},
	"POS Opening Entry": {"before_submit": "retail_management.store_documents.verify_posting"},
	"POS Invoice": {"before_submit": ["retail_management.store_documents.verify_posting",
		"retail_management.catalog_documents.verify_available"]},
	"Sales Invoice": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": ["retail_management.store_documents.verify_posting",
			"retail_management.catalog_documents.verify_available"],
	},
	"Stock Entry": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": ["retail_management.store_documents.verify_posting",
			"retail_management.catalog_documents.verify_available"],
		"on_trash": "retail_management.store_documents.retain_transfer",
	},
	"Purchase Receipt": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": ["retail_management.store_documents.verify_posting",
			"retail_management.purchase_schema.verify_supplier",
			"retail_management.catalog_documents.verify_available"],
	},
	"Purchase Invoice": {
		"before_validate": "retail_management.store_documents.assign_cost_centers",
		"before_submit": ["retail_management.store_documents.verify_posting",
			"retail_management.purchase_schema.verify_supplier",
			"retail_management.catalog_documents.verify_available"],
	},
	"Delivery Note": {"before_submit": ["retail_management.store_documents.verify_posting",
		"retail_management.catalog_documents.verify_available"]},
	"Stock Reconciliation": {"before_submit": ["retail_management.store_documents.verify_posting",
		"retail_management.catalog_documents.verify_available"]},
}


# Take the same outlet lock for native reversals before they modify Stock Ledger Entries.
for stock_doctype in (
	"POS Invoice", "Sales Invoice", "Stock Entry", "Purchase Receipt",
	"Purchase Invoice", "Delivery Note", "Stock Reconciliation",
):
	doc_events[stock_doctype]["before_cancel"] = "retail_management.store_documents.lock_for_cancellation"

scheduler_events = {"daily": ["retail_management.pos.purge_quotes"]}

for adjustment_doctype in ("Sales Invoice", "Payment Entry", "Stock Entry", "Journal Entry"):
	events = doc_events.setdefault(adjustment_doctype, {})
	submit = events.setdefault("before_submit", [])
	submit.insert(0, "retail_management.returns_schema.authorize_links")
	cancel = events.get("before_cancel")
	events["before_cancel"] = [method for method in (
		cancel, "retail_management.returns_schema.protect_links",
	) if method]


doc_events["Stock Entry"]["before_cancel"].append("retail_management.excel_posting.guard_opening_cancel")


for historical_doctype in ("Sales Invoice", "Payment Entry"):
	doc_events[historical_doctype]["before_cancel"].append("retail_management.historical_sales.protect_cancellation")
