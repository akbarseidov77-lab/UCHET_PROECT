"""Server pricing for base-unit retail sales, using ERPNext's precedence and packs."""

from collections import defaultdict

import frappe
from frappe.query_builder.functions import IfNull
from frappe.utils import flt, getdate
from erpnext.stock.get_item_details import (
	apply_item_price_order,
	apply_item_price_party_filter,
	get_prices_fitting_packing_unit,
)


def rates(profile, items, quantities, *, lock=False):
	if not items:
		return {}
	ip = frappe.qb.DocType("Item Price")
	today = getdate()
	query = (frappe.qb.from_(ip)
		.select(ip.item_code, ip.price_list_rate, ip.uom, ip.packing_unit, ip.retail_seasonal_company, ip.retail_seasonal_basis)
		.where((ip.price_list == profile.selling_price_list)
			& ip.item_code.isin(sorted(items))
			& ((IfNull(ip.retail_seasonal_basis, "") == "") | (ip.retail_seasonal_company == profile.company))
			& (IfNull(ip.batch_no, "") == "")
			& (IfNull(ip.valid_from, "2000-01-01") <= today)
			& (IfNull(ip.valid_upto, "2500-12-31") >= today)))
	query = apply_item_price_order(apply_item_price_party_filter(query, ip,
		frappe._dict(customer=profile.customer)), ip)
	candidates = defaultdict(list)
	for row in (query.for_update() if lock else query).run(as_dict=True):
		if not row.uom or row.uom == items[row.item_code].stock_uom:
			candidates[row.item_code].append(row)
	result = {}
	for sku, qty in quantities.items():
		prices = candidates[sku]
		seasonal = [row for row in prices if row.retail_seasonal_basis and row.retail_seasonal_company == profile.company]
		if matched := get_prices_fitting_packing_unit(seasonal or prices, qty):
			if flt(matched[0].price_list_rate) > 0:
				result[sku] = matched[0].price_list_rate
	return result


def lock_price_item(doc, method=None, *args, **kwargs):
	# Item locks are shared with checkout and catalog edits, including insertion of a new price.
	items = {doc.item_code}
	if not doc.is_new():
		items.add(frappe.db.get_value("Item Price", doc.name, "item_code"))
	for code in sorted(filter(None, items)):
		frappe.db.get_value("Item", code, "name", for_update=True)
