"""Repeatable acceptance probes. Run using bench execute on the synthetic site."""

import base64
from uuid import uuid4

import frappe
from frappe.utils import flt, nowdate

from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.controllers.item_variant import create_variant
from retail_management.demo import ABBR, CASHIERS, COMPANY, MODES, PRICE_LIST, ensure, require_demo

CUSTOMER = "Розничный клиент RT2"
SUPPLIER = "Поставщик RT2"
STORES = [f"Магазин №{i} - {ABBR}" for i in (1, 2)]


def receive(code, warehouse, qty, rate, time):
	return submit(
		"Purchase Receipt", company=COMPANY, supplier=SUPPLIER, set_posting_time=1,
		posting_date=nowdate(), posting_time=time, currency="RUB",
		items=[{"item_code": code, "warehouse": warehouse, "qty": qty, "rate": rate}],
	)


def submit(doctype, **values):
	return frappe.get_doc({"doctype": doctype, **values}).insert().submit()


def sale_doc(code, rate, warehouse, time):
	profile = warehouse.removesuffix(f" - {ABBR}")
	idx = STORES.index(warehouse)
	return {
		"doctype": "Sales Invoice", "company": COMPANY, "customer": CUSTOMER, "is_pos": 1,
		"pos_profile": profile, "is_created_using_pos": 1, "update_stock": 1, "set_posting_time": 1,
		"posting_date": nowdate(), "posting_time": time, "currency": "RUB",
		"selling_price_list": PRICE_LIST,
		"items": [{"item_code": code, "warehouse": warehouse, "qty": 1, "rate": rate,
			"cost_center": STORES[idx]}],
		"payments": [{"mode_of_payment": MODES[0], "amount": rate, "default": 1,
			"account": frappe.db.get_value("Company", COMPANY, "default_cash_account")}],
	}


def balance(code, warehouse):
	return flt(frappe.db.get_value("Bin", {"item_code": code, "warehouse": warehouse}, "actual_qty"))


def movement(name):
	return frappe.db.get_value(
		"Stock Ledger Entry", {"voucher_no": name, "is_cancelled": 0},
		["actual_qty", "stock_value_difference"],
	)


def account_net(voucher, account):
	rows = frappe.get_all(
		"GL Entry", filters={"voucher_no": voucher, "account": account, "is_cancelled": 0},
		fields=["debit", "credit"],
	)
	return sum(row.debit - row.credit for row in rows)


def variant(template, size, color):
	doc = create_variant(template, {"Размер RT2": size, "Цвет RT2": color})
	doc.append("barcodes", {"barcode": f"{template}-{size}-{color}", "barcode_type": "CODE-128"})
	return doc.insert().name


def open_shift():
	profile = STORES[0].removesuffix(f" - {ABBR}")
	if frappe.db.exists("POS Opening Entry", {"pos_profile": profile, "status": "Open"}):
		return
	submit("POS Opening Entry", pos_profile=profile, company=COMPANY,
		user=frappe.db.get_value("User", {"email": CASHIERS[0]}, "name"),
		posting_date=nowdate(), period_start_date=f"{nowdate()} 07:00:00",
		balance_details=[{"mode_of_payment": MODES[0], "opening_amount": 0}])


def run():
	require_demo()
	open_shift()
	tag = f"RT2-{uuid4().hex[:8]}"
	ensure("Supplier", {"supplier_name": SUPPLIER}, supplier_type="Company")
	for attr, options in (
		("Размер RT2", (("S", "S"), ("M", "M"))),
		("Цвет RT2", (("Красный", "R"), ("Синий", "B"))),
	):
		ensure("Item Attribute", {"attribute_name": attr},
			item_attribute_values=[{"attribute_value": value, "abbr": abbr} for value, abbr in options])
	sets = {}
	for index, group in enumerate(("Платья RT2", "Брюки RT2", "Блузки RT2")):
		ensure("Item Group", {"item_group_name": group}, parent_item_group=frappe.db.get_value(
			"Item Group", {"parent_item_group": ["is", "not set"], "is_group": 1}, "name"))
		template = f"{tag}-{index}"
		ensure("Item", {"item_code": template}, item_name=f"Модель {group} {tag}",
			item_group=group, has_variants=1, stock_uom="Штука", is_stock_item=1, valuation_method="FIFO",
			attributes=[{"attribute": "Размер RT2"}, {"attribute": "Цвет RT2"}])
		sets[group] = [variant(template, "S", "Красный"), variant(template, "M", "Красный"),
			variant(template, "S", "Синий")]
	code, size, color = sets["Платья RT2"]
	assert len({sku for skus in sets.values() for sku in skus}) == 9
	photo = frappe.get_doc({"doctype": "File", "file_name": f"{tag}.png",
		"attached_to_doctype": "Item", "attached_to_name": code, "is_private": 0,
		"content": base64.b64decode(
			"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jA/oAAAAASUVORK5CYII="
		)}).insert()
	frappe.get_doc("Item", code).update({"image": photo.file_url}).save()
	price = ensure("Item Price", {"item_code": code, "price_list": PRICE_LIST}, price_list_rate=3900)
	receive(size, STORES[0], 1, 1000, "08:00:00")
	receive(color, STORES[0], 3, 1000, "08:00:00")
	first = receive(code, STORES[0], 1, 1500, "08:01:00")
	second = receive(code, STORES[0], 1, 1700, "08:02:00")
	assert [(d.items[0].item_code, d.items[0].rate) for d in (first, second)] == [(code, 1500), (code, 1700)]
	a = frappe.get_doc(sale_doc(code, 3900, STORES[0], "09:01:00")).insert().submit()
	price.update({"price_list_rate": 3500}).save()
	b = frappe.get_doc(sale_doc(code, 3500, STORES[0], "09:02:00")).insert().submit()
	assert balance(code, STORES[0]) == 0
	assert balance(size, STORES[0]) == 1 and balance(color, STORES[0]) == 3
	assert movement(a.name) == (-1, -1500) and movement(b.name) == (-1, -1700)
	assert a.reload().items[0].rate == 3900 and b.items[0].rate == 3500
	assert sum(-account_net(d.name, d.items[0].income_account) for d in (a, b)) == 7400
	assert sum(account_net(d.name, d.items[0].expense_account) for d in (a, b)) == 3200
	refund = make_sales_return(b.name)
	refund.set_posting_time = 1
	refund.posting_time = "10:00:00"
	refund.insert().submit()
	assert movement(refund.name) == (1, 1700)
	assert balance(code, STORES[0]) == 1
	assert -account_net(refund.name, b.items[0].income_account) == -3500
	assert account_net(refund.name, b.items[0].expense_account) == -1700
	receive(color, STORES[1], 1, 1000, "08:00:00")
	assert [balance(color, store) for store in STORES] == [3, 1]
	transfer = submit(
		"Stock Entry", stock_entry_type="Material Transfer", company=COMPANY,
		set_posting_time=1, posting_date=nowdate(), posting_time="10:01:00",
		items=[{"item_code": color, "s_warehouse": STORES[0], "t_warehouse": STORES[1], "qty": 2}],
	)
	assert [balance(color, store) for store in STORES] == [1, 3]
	for row in frappe.get_all("GL Entry", filters={"voucher_no": transfer.name}, pluck="account"):
		assert frappe.db.get_value("Account", row, "root_type") not in ("Income", "Expense")
	frappe.db.commit()
	return {"item": code, "photo": photo.file_url, "group": "Платья RT2", "first_sale": a.name,
		"second_sale": b.name, "refund": refund.name, "transfer": transfer.name,
		"fifo_sale": [0, 7400, 3200, 4200], "fifo_return": [1, 3900, 1500, 1700, 2400],
		"transfer_balances": [1, 3], "transfer_item": color, "concurrency_item": size, "replay_item": sets["Блузки RT2"][0]}


def verify_restore(result):
	"""Verify a backup on a site whose database differs from the source."""
	from pathlib import Path

	from retail_management.demo import CASHIERS, CASHIER_ROLE

	settings = frappe.get_single("System Settings")
	assert (settings.language, settings.time_zone) == ("ru", "Europe/Moscow")
	assert frappe.db.get_value("Item", result["item"], "image") == result["photo"]
	image = Path(frappe.get_site_path("public", result["photo"].lstrip("/")))
	assert image.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
	for key in ("first_sale", "second_sale", "refund"):
		assert frappe.db.get_value("Sales Invoice", result[key], "docstatus") == 1
	assert balance(result["item"], STORES[0]) == 1
	assert [balance(result["transfer_item"], store) for store in STORES] == [1, 3]
	for index, email in enumerate(CASHIERS):
		user = frappe.db.get_value("User", {"email": email}, "name")
		assert CASHIER_ROLE in frappe.get_roles(user)
		frappe.set_user(user)
		from retail_management.cashier import context
		view = context()
		assert view["outlet"] == STORES[index].removesuffix(f" - {ABBR}")
		assert not frappe.has_permission("Warehouse", doc=STORES[1 - index])
		assert not frappe.has_permission("Item", doc=result["item"])
		frappe.set_user("Administrator")
	return {"database": "verified", "photo": "verified", "rights": "verified",
		"sales": 3, "transfer_balances": [1, 3]}


def compare_pos_invoice(item):
	"""Run the alternative before consolidation, then roll back the probe."""
	require_demo()
	try:
		frappe.get_single("POS Settings").update({"invoice_type": "POS Invoice"}).save()
		open_shift()
		before = balance(item, STORES[0])
		assert before >= 1
		payload = sale_doc(item, 3500, STORES[0], "12:01:00")
		del payload["is_created_using_pos"]
		payload["doctype"] = "POS Invoice"
		doc = frappe.get_doc(payload).insert().submit()
		assert movement(doc.name) is None
		assert balance(item, STORES[0]) == before
		assert not frappe.db.exists("GL Entry", {"voucher_no": doc.name})
		return {"pos_invoice_submitted": True, "before_close_stock": before,
			"has_stock_ledger": False, "has_general_ledger": False}
	finally:
		frappe.db.rollback()
