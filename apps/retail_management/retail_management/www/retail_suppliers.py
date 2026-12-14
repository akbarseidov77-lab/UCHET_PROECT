from retail_management.purchase_pages import page

no_cache = True
sitemap = False


def get_context(context):
	page(context, "/retail-suppliers", "Поставщики")
