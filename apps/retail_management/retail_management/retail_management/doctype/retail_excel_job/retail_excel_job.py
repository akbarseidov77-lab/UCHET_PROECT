import frappe
from frappe.model.document import Document


class RetailExcelJob(Document):
	def on_trash(self):
		frappe.throw("История переноса защищена от удаления.")
