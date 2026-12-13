from retail_management.portal import staff_page

no_cache = True
sitemap = False


def get_context(context):
	staff_page(context)
