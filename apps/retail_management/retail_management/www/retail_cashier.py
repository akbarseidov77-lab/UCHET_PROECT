from retail_management.portal import cashier_page

no_cache = True
sitemap = False


def get_context(context):
	cashier_page(context)
