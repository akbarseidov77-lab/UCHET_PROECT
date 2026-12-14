from retail_management.localization import OWNER_ROLE
from retail_management.portal import authenticate

import frappe

no_cache = True
sitemap = False


def get_context(context):
	authenticate(OWNER_ROLE, "/retail-catalog")
	context.title = "Каталог товаров"
	context.csrf_token = frappe.sessions.get_csrf_token()
