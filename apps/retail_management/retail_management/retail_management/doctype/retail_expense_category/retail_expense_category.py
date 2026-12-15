import frappe
from frappe.model.document import Document


class RetailExpenseCategory(Document):
	def on_trash(self):
		frappe.throw("Архивируйте категорию, чтобы сохранить историю расходов.")
