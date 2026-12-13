from retail_management.portal import owner_page

no_cache = True
sitemap = False


def get_context(context):
	owner_page(context)
