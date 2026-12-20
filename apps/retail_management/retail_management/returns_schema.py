"""Native document links for owner-authorized retail adjustments."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def install():
	def field(name, label, kind="Data", options=None):
		return {"fieldname": "retail_" + name, "fieldtype": kind, "label": label,
			"options": options, "read_only": 1, "no_copy": 1}

	schema = {
		"Company": [field("price_limit", "Максимальная скидка кассира (%)", "Percent")],
		"Sales Invoice": [
			field("manual_prices", "Изменения цен в кассе", "Long Text"),
			field("return_store", "Точка возврата", "Link", "Retail Store"),
			field("return_reason", "Причина возврата", "Small Text"),
			field("return_mode", "Исходный способ оплаты", "Link", "Mode of Payment"),
			field("exchange_return", "Возврат при обмене", "Link", "Sales Invoice"),
			field("discount_request", "Согласование скидки", "Link", "Retail Discount Request"),
		],
		"Sales Invoice Item": [field("return_condition", "Состояние товара")],
		"Payment Entry": [
			field("settlement_shift", "Смена расчёта", "Link", "POS Opening Entry"),
			field("payment_basis", "Основание выплаты", "Small Text"),
			field("return_invoice", "Возврат покупателя", "Link", "Sales Invoice"),
		],
		"Stock Entry": [field("credit_line", "Строка возврата из карантина"),
			field("customer_return", "Возврат покупателя", "Link", "Sales Invoice")],
		"Journal Entry": [field("customer_return", "Возврат покупателя", "Link", "Sales Invoice")],
		"Warehouse": [
			field("quarantine_store", "Точка карантина", "Link", "Retail Store"),
			field("quarantine_kind", "Вид карантина"),
		],
		"Item Price": [
			field("seasonal_basis", "Основание временной цены", "Small Text"),
			field("seasonal_company", "Организация временной цены", "Link", "Company"),
		],
	}
	new = {doctype: [item for item in items if not frappe.db.exists(
		"Custom Field", {"dt": doctype, "fieldname": item["fieldname"]}
	)] for doctype, items in schema.items()}
	create_custom_fields({doctype: items for doctype, items in new.items() if items})


def protect_links(doc, method=None):
	fields = ("retail_manual_prices", "retail_return_store", "retail_return_invoice", "retail_exchange_return",
		"retail_customer_return", "retail_discount_request")
	if any(doc.get(field) for field in fields):
		frappe.throw("Документ связан с возвратом, обменом или согласованной скидкой.")
	if doc.doctype == "Sales Invoice" and frappe.db.exists(
		"Sales Invoice", {"return_against": doc.name, "docstatus": 1}
	):
		frappe.throw("У продажи есть проведённый возврат.")


def authorize_links(doc, method=None):
	if doc.flags.get("retail_adjustment") or doc.flags.get("retail_discount"):
		return
	fields = ("retail_manual_prices", "retail_return_store", "retail_return_invoice", "retail_exchange_return",
		"retail_customer_return", "retail_discount_request", "retail_settlement_shift")
	if any(doc.get(field) for field in fields):
		frappe.throw("Проводите розничные корректировки из рабочего места владельца.")
