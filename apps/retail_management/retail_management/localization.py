import frappe

OWNER_ROLE = "Retail Store Owner"

SETTINGS = {
	"language": "ru",
	"time_zone": "Europe/Moscow",
	"currency": "RUB",
	"date_format": "dd.mm.yyyy",
	"time_format": "HH:mm",
	"number_format": "# ###,##",
	"use_number_format_from_currency": 0,
	"currency_precision": "2",
}


def apply():
	"""Set the project locale during explicit demo provisioning."""
	settings = frappe.get_single("System Settings")
	settings.update(SETTINGS)
	settings.save()
	if frappe.db.exists("Currency", "RUB"):
		currency = frappe.get_doc("Currency", "RUB")
		currency.symbol = "₽"
		currency.save()
