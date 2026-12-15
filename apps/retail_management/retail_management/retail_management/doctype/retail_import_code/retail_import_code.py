import frappe
from frappe.model.document import Document


class RetailImportCode(Document):
	def on_trash(self):
		frappe.throw("История переноса защищена от удаления.")
