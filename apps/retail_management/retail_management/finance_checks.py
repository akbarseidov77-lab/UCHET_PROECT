"""Stage 12 integration checks against ERPNext on a synthetic MariaDB site."""

import json
from contextlib import ExitStack
from decimal import Decimal
from unittest.mock import patch

import frappe
from frappe.utils import nowdate

from retail_management import finance, finance_operations, pos_checks
from retail_management.acceptance import accounts, approved
from retail_management.checks import STORES
from retail_management.demo import CASHIERS, COMPANY, MODES, OWNER, ensure, require_demo
from retail_management.purchase_checks import _bin, _key, _parallel, _variants
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import STORE

ORIGIN = "http://127.0.0.1:8314"


def _pass(number, summary):
	print(f"PASS {number:02d} {summary}", flush=True)


def fixtures():
	require_demo()
	tag = _key()[:8]
	supplier = ensure("Supplier", {"supplier_name": "Учебные услуги " + tag}, supplier_type="Company")
	item = ensure("Item", {"item_code": "Учебная услуга " + tag}, item_group="Services",
		stock_uom="Nos", is_stock_item=0, is_purchase_item=1)
	return supplier.name, item.name


def run():
	require_demo()
	pos_checks.ORIGIN = ORIGIN
	date = nowdate()
	company = frappe.get_doc("Company", COMPANY)
	centers = [frappe.db.get_value(STORE, {"warehouse": name}, "name") for name in STORES]
	tag = _key()[:8]

	def make_account(label, root, kind=None):
		parent = frappe.db.get_value("Account", {"company": COMPANY, "root_type": root, "is_group": 1,
			"parent_account": ["is", "set"]}, "name") or frappe.db.get_value("Account",
			{"company": COMPANY, "root_type": root, "is_group": 1}, "name")
		assert parent, root
		return frappe.get_doc({"doctype": "Account", "account_name": label + " " + tag,
			"company": COMPANY, "parent_account": parent, "account_type": kind}).insert().name

	account = make_account("Расходы", "Expense")
	equity = make_account("Вложения", "Equity")
	bank = make_account("Расчётный счёт", "Asset", "Bank")
	cash = company.default_cash_account
	assert cash
	supplier, item = fixtures()
	clearing = make_account("Закупочные затраты", "Asset", "Current Asset")
	frappe.db.commit()

	with accounts() as passwords, ExitStack() as stack:
		owner, second, cashier, other = [stack.enter_context(_session()) for _ in range(4)]
		for client in (owner, second):
			_cookie(client, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		for client, email in zip((cashier, other), CASHIERS, strict=True):
			_cookie(client, ORIGIN, email, passwords[email], "retail-cashier", "Рабочее место кассира")
		def request(operation, data, *, key=None):
			return {"company": COMPANY, "operation": operation, "data": data, "key": key or _key()}

		def submit(operation, data, *, code=200):
			return _rpc(owner, ORIGIN, "finance_operations.post", request(operation, data), code=code)

		def report(store=""):
			data = _rpc(owner, ORIGIN, "finance.report",
				query={"company": COMPANY, "from_date": date, "to_date": date, "store": store})
			# Keep exact cents even when a prior partial refund crossed a float exponent boundary.
			return json.loads(json.dumps(data), parse_float=Decimal)

		def category(kind, expense_account):
			return submit("category", {"name": "", "title": kind + " " + tag, "account": expense_account,
				"kind": kind, "archived": False})["name"]

		operating, capital = category("Operating", account), category("Capitalizable", clearing)
		def expense(amount, store="", kind=operating):
			return {"category": kind, "store": store, "amount": amount, "supplier": supplier,
				"item": item, "basis": "Синтетический счёт " + tag, "date": date, "due_date": ""}

		def recognize(amount, store="", kind=operating):
			data = expense(amount, store, kind)
			preview = _rpc(owner, ORIGIN, "finance_operations.preview",
				{"company": COMPANY, "operation": "expense", "data": data})
			assert preview["amount"] == amount
			name = submit("expense", data)["name"]
			submit("submit_expense", {"invoice": name})
			return name

		def pay(name, amount, *, code=200):
			return submit("pay_expense", {"invoice": name, "payment": {
				"amount": amount, "mode": MODES[0], "reference": "", "date": date}}, code=code)

		def journal(operation, source, target, amount):
			return submit(operation, {"source": source, "target": target, "amount": amount, "date": date,
				"basis": "Синтетическая операция", "store": "", "fee": 0, "fee_account": ""})

		initial = report()
		invoice = recognize(10000)
		recognized = report()
		assert recognized["totals"]["management_profit"] == initial["totals"]["management_profit"] - 10000
		assert recognized["cash"]["totals"] == initial["cash"]["totals"]
		pay(invoice, 10000)
		paid = report()
		assert paid["totals"] == recognized["totals"]
		assert paid["cash"]["totals"]["closing"] == recognized["cash"]["totals"]["closing"] - 10000
		assert not any(row["name"] == invoice for row in paid["debts"])
		_pass(6, "признание и оплата расхода в разных документах без повторного уменьшения прибыли")

		partial = recognize(30000, centers[0])
		pay(partial, 10000)
		assert next(row["amount"] for row in report()["debts"] if row["name"] == partial) == 20000
		last_payment = {"invoice": partial, "payment": {"amount": 20000, "mode": MODES[0],
			"reference": "", "date": date}}
		payment_pair = _parallel([owner, second], ORIGIN,
			[("finance_operations.post", request("pay_expense", last_payment)) for _ in range(2)])
		assert sorted(status for status, _ in payment_pair) == [200, 409], payment_pair
		pay(partial, 1, code=409)
		assert not any(row["name"] == partial for row in report()["debts"])
		_pass(7, "два частичных платежа и запрет переплаты")

		before = report()
		journal("contribution", equity, cash, 100000)
		journal("withdrawal", cash, equity, 20000)
		after = report()
		assert before["totals"] == after["totals"]
		assert after["cash"]["totals"]["closing"] - before["cash"]["totals"]["closing"] == 80000
		_pass(18, "вложение 100 000 и изъятие 20 000")
		move = request("transfer", {"source": cash, "target": bank, "amount": 10000, "date": date,
			"basis": "Синтетический перевод", "store": "", "fee": 0, "fee_account": ""})
		transfer_pair = _parallel([owner, second], ORIGIN, [("finance_operations.post", move)] * 2)
		assert [status for status, _ in transfer_pair] == [200, 200] and transfer_pair[0][1] == transfer_pair[1][1]
		transferred = report()
		assert transferred["cash"]["totals"] == after["cash"]["totals"]
		assert transferred["totals"] == after["totals"]
		_pass(19, "перевод между денежными счетами")

		if not after["totals"]["sales_count"]:
			assert after["totals"]["average_check"] is None and after["totals"]["margin_percent"] is None
			assert after["totals"]["management_profit"] < 0
			_pass(22, "период с расходами и нулевой выручкой")
		assert recognized["common"]["expenses"] - initial["common"]["expenses"] == 10000
		assert recognized["stores"][0]["expenses"] == initial["stores"][0]["expenses"]
		_pass(23, "общий расход не распределяется по точкам")

		payload = request("expense", expense(50))
		pair = _parallel([owner, second], ORIGIN, [("finance_operations.post", payload)] * 2)
		assert [status for status, _ in pair] == [200, 200], pair
		assert pair[0][1] == pair[1][1]
		assert _rpc(owner, ORIGIN, "finance_operations.post", payload) == pair[0][1]
		_pass(24, "гонка двух запросов и повтор черновика расхода")

		frappe.db.rollback()
		frappe.set_user(OWNER)
		try:
			body = request("expense", expense(1234))
			result = finance_operations.post(**body)
			assert result.get("name"), result
			frappe.db.commit()
			before = frappe.db.count("GL Entry", {"voucher_no": result["name"]})
			with patch.object(finance_operations, "_remember", side_effect=RuntimeError("synthetic rollback")):
				finance_operations.post(**request("submit_expense", {"invoice": result["name"]}))
			assert frappe.db.get_value("Purchase Invoice", result["name"], "docstatus") == 0
			assert frappe.db.count("GL Entry", {"voucher_no": result["name"]}) == before
		finally:
			frappe.db.rollback()
			frappe.set_user("Administrator")
		_pass(25, "сбой после проводок откатывает проведение и GL")

		profit_before = report()
		_, skus = _variants(owner, ORIGIN, "Финансы " + tag, ("42", "44", "46"))
		for sku, rate in zip(skus, (3900, 3500, 3900), strict=True):
			pos_checks._price(owner, sku, rate)
		pos_checks._provision(skus[0], 1, rate=1500)
		pos_checks._provision(skus[1], 1, rate=1700)
		pos_checks._cleanup_shift(cashier)
		pos_checks._raw(cashier, "open_shift", {"opening": 0})

		def sell(sku, qty=1):
			data = approved(cashier, ORIGIN, pos_checks._base([(sku, qty)], MODES[0]))
			return pos_checks._raw(cashier, "sale", data)["sale"]

		first, second_sale = sell(skus[0]), sell(skus[1])
		sold = report()
		assert sold["totals"]["net_revenue"] - profit_before["totals"]["net_revenue"] == 7400
		assert sold["totals"]["net_cost"] - profit_before["totals"]["net_cost"] == 3200
		assert sold["totals"]["margin"] - profit_before["totals"]["margin"] == 4200
		assert not any(row["name"] in {first, second_sale} for row in sold["cogs_differences"])
		_pass(1, "два складских слоя, две продажи и сверка SLE/GL")
		credit = _rpc(owner, ORIGIN, "returns.create", {"sale": second_sale, "items": [],
			"reason": "Учебный возврат", "key": _key()})["credit"]
		recognize(500, centers[0])
		returned = report()
		assert returned["totals"]["net_revenue"] - profit_before["totals"]["net_revenue"] == 3900
		assert returned["totals"]["net_cost"] - profit_before["totals"]["net_cost"] == 1500
		assert returned["totals"]["management_profit"] - profit_before["totals"]["management_profit"] == 1900
		assert _bin(skus[1], STORES[0]) == (1, 1700)
		_pass(2, "возврат, восстановление себестоимости и расход")
		assert next(row["amount"] for row in returned["debts"] if row["name"] == credit) == -3500
		_rpc(owner, ORIGIN, "returns.pay", {"credit": credit, "mode": MODES[0], "shift": "",
			"reference": "", "payment_reason": "", "key": _key()})
		refunded = report()
		assert refunded["totals"] == returned["totals"]
		assert refunded["cash"]["totals"]["closing"] - returned["cash"]["totals"]["closing"] == -3500
		_pass(21, "отложенная выплата погашает обязательство и уменьшает деньги")

		receipt_payload = {"company": COMPANY, "supplier": supplier, "store": centers[0], "receipt": "",
			"version": "", "date": date, "delivery_note": "", "action": "receive", "bill": None, "payment": None,
			"items": [{"sku": skus[2], "qty": 10, "price": 1500}], "key": _key()}
		receipt = _rpc(owner, ORIGIN, "purchases.save_receipt", receipt_payload)["receipt"]
		assert _bin(skus[2], STORES[0]) == (10, 15000)
		delivery = recognize(2000, centers[0], capital)
		allocation = {"receipt": receipt, "invoice": delivery, "amount": 2000, "method": "Qty", "date": date}
		pre = _rpc(owner, ORIGIN, "finance_operations.preview",
			{"company": COMPANY, "operation": "landed_cost", "data": allocation})
		assert pre["lines"][0]["total"] == 17000
		capital_pair = _parallel([owner, second], ORIGIN,
			[("finance_operations.post", request("landed_cost", allocation)) for _ in range(2)])
		assert sorted(status for status, _ in capital_pair) == [200, 409], capital_pair
		lcv = next(result for status, result in capital_pair if status == 200)
		assert lcv["lines"][0]["total"] == 17000
		assert _bin(skus[2], STORES[0]) == (10, 17000)
		before_landed_sale = report()
		sell(skus[2], 4)
		after_landed_sale = report()
		assert after_landed_sale["totals"]["net_cost"] - before_landed_sale["totals"]["net_cost"] == 6800
		assert after_landed_sale["totals"]["expenses"] == refunded["totals"]["expenses"]
		assert _bin(skus[2], STORES[0]) == (6, 10200)
		_pass(14, "капитализация доставки до реализации, стоимость проданных товаров и остатка")
		submit("landed_cost", allocation, code=409)
		_pass(16, "отказ повторной капитализации")

		for method, query in (
			("finance.report", {"company": COMPANY, "store": "", "from_date": date, "to_date": date}),
			("finance_operations.options", {"company": COMPANY}),
			("finance_operations.detail", {"company": COMPANY, "doctype": "Purchase Invoice", "name": delivery}),
			("finance.export", {"company": COMPANY, "store": "", "from_date": date, "to_date": date}),
		):
			reply = cashier.get(f"{ORIGIN}/api/method/retail_management.{method}", params=query, timeout=25)
			assert reply.status_code == 403 and "outstanding_amount" not in reply.text, method
		_rpc(owner, ORIGIN, "finance_operations.options", query={"company": "Чужая организация"}, code=403)
		_pass(27, "кассиру недоступны финансовые API и экспорт, чужая организация отклоняется")

		# Use independent SKUs and compare each scenario to its own current baseline.
		_, items = _variants(owner, ORIGIN, "Дополнительные сценарии " + tag, ("42", "44", "46", "48", "50", "52"))
		for sku, price in zip(items, [3900, 3500, 3900, 3900, 4500, 5000], strict=True):
			pos_checks._price(owner, sku, price)
		pos_checks._cleanup_shift(other)
		other_context = pos_checks._get(other, "context")
		outlet = frappe.db.get_value(STORE, centers[1], "pos_template")
		if other_context["outlet"] != outlet:
			_rpc(owner, ORIGIN, "staff.move", {"user": frappe.db.get_value("User", {"email": CASHIERS[1]}, "name"), "outlet": outlet})
		pos_checks._raw(other, "open_shift", {"opening": 0})
		baseline = report()
		pos_checks._provision(items[0], 1, rate=1500)
		pos_checks._provision(items[1], 1, warehouse=STORES[1], rate=1700)
		sell(items[0])
		data = approved(other, ORIGIN, pos_checks._base([(items[1], 1)], MODES[0]))
		pos_checks._raw(other, "sale", data)
		recognize(500, centers[0])
		recognize(400, centers[1])
		recognize(300)
		compared = report()
		for center, expected in zip(centers, (1900, 1400), strict=True):
			old = next(x for x in baseline["stores"] if x["name"] == center)
			new = next(x for x in compared["stores"] if x["name"] == center)
			assert new["management_profit"] - old["management_profit"] == expected
		assert compared["totals"]["management_profit"] - baseline["totals"]["management_profit"] == 3000
		assert compared["totals"]["net_revenue"] - baseline["totals"]["net_revenue"] == 7400
		assert compared["totals"]["sales_count"] - baseline["totals"]["sales_count"] == 2
		_pass(3, "две торговые точки, общие затраты и взвешенный оборот")

		def receive(sku):
			return _rpc(owner, ORIGIN, "purchases.save_receipt", {**receipt_payload, "key": _key(),
				"items": [{"sku": sku, "qty": 10, "price": 1500}]})["receipt"]

		baseline = report()
		purchased = receive(items[2])
		purchase_invoice = _rpc(owner, ORIGIN, "purchases.invoice", {"company": COMPANY, "receipt": purchased,
			"number": tag, "date": date, "key": _key()})["invoice"]
		_rpc(owner, ORIGIN, "purchases.pay", {"company": COMPANY, "receipt": purchased, "invoice": purchase_invoice,
			"payment": {"amount": 15000, "mode": MODES[0], "reference": "", "date": date}, "key": _key()})
		received = report()
		assert _bin(items[2], STORES[0]) == (10, 15000)
		assert received["totals"]["management_profit"] == baseline["totals"]["management_profit"]
		assert received["cash"]["totals"]["closing"] - baseline["cash"]["totals"]["closing"] == -15000
		_pass(4, "закупка и оплата увеличивают запас и уменьшают деньги")
		sell(items[2], 2)
		sold = report()
		assert sold["totals"]["net_revenue"] - received["totals"]["net_revenue"] == 7800
		assert sold["totals"]["net_cost"] - received["totals"]["net_cost"] == 3000
		assert sold["totals"]["margin"] - received["totals"]["margin"] == 4800
		assert _bin(items[2], STORES[0]) == (8, 12000)
		_pass(5, "частичная реализация запасов")

		pos_checks._provision(items[3], 1, rate=1500)
		sale = sell(items[3])
		baseline = report()
		_rpc(owner, ORIGIN, "returns.create", {"sale": sale, "reason": "Повреждение",
			"items": [{"row": _rpc(owner, ORIGIN, "returns_views.sale",
				query={"sale": sale})["lines"][0]["row"], "qty": 1, "condition": "damaged"}], "key": _key()})
		damaged = report()
		assert damaged["totals"]["net_cost"] - baseline["totals"]["net_cost"] == -1500
		assert damaged["totals"]["stock_losses"] == baseline["totals"]["stock_losses"]
		_pass(12, "возврат брака восстанавливает себестоимость и не создаёт потерь до решения владельца")

		baseline = report()

		# Emulate confirmed card clearing balance, without a live payment service.
		frappe.db.rollback()
		doc = frappe.get_doc({"doctype": "Journal Entry", "voucher_type": "Journal Entry", "company": COMPANY,
			"posting_date": date, "accounts": [
				{"account": clearing, "debit_in_account_currency": 10000},
				{"account": equity, "credit_in_account_currency": 10000},
			]})
		doc.insert().submit()
		frappe.db.commit()
		submit("acquiring", {"source": clearing, "target": bank, "amount": 10000, "date": date,
			"basis": "Учебное перечисление эквайринга", "store": "", "fee": 200, "fee_account": account})
		settled = report()
		assert settled["cash"]["totals"]["closing"] - baseline["cash"]["totals"]["closing"] == 9800
		assert settled["totals"]["expenses"] - baseline["totals"]["expenses"] == 200
		assert settled["totals"]["net_revenue"] == baseline["totals"]["net_revenue"]
		_pass(17, "зачисление эквайринга и комиссия без повторной выручки")

		from retail_management import returns
		native = _rpc(owner, ORIGIN, "returns_views.financial",
			query={"from_date": date, "to_date": date, "store": centers[0]})
		point = report(centers[0])
		assert sum(Decimal(str(row["net_revenue"])) for row in native) == point["totals"]["net_revenue"]
		assert sum(Decimal(str(row["net_cost"])) for row in native) == point["totals"]["net_cost"]
		frappe.db.rollback()
		for detail in (x for x in point["details"] if "sales" in x or "returns" in x):
			expected = detail.get("restored", 0) - detail.get("cost", 0)
			assert returns.ledger_amounts([detail["name"]]).get(detail["name"], 0) == expected
		_pass(26, "единый расчёт возвратов и финансов, фильтр точки и сверка с SLE")


def migration_snapshot():
	"""Print business-field hashes of the synthetic demo documents, excluding mutable metadata."""
	from hashlib import sha256

	require_demo()
	fields = {
		"Sales Invoice": ["company", "docstatus", "posting_date", "grand_total", "outstanding_amount",
			"is_return", "return_against"],
		"Sales Invoice Item": ["parent", "item_code", "qty", "rate", "net_amount", "warehouse", "cost_center"],
		"Purchase Invoice": ["company", "docstatus", "posting_date", "grand_total", "outstanding_amount"],
		"Purchase Receipt": ["company", "docstatus", "posting_date", "base_net_total"],
		"Item Price": ["item_code", "price_list", "price_list_rate", "valid_from", "valid_upto"],
		"Payment Entry": ["company", "docstatus", "posting_date", "payment_type", "paid_amount", "received_amount"],
		"Stock Entry": ["company", "docstatus", "posting_date", "purpose", "total_outgoing_value"],
		"Stock Ledger Entry": ["warehouse", "posting_date", "voucher_no", "actual_qty", "stock_value_difference", "is_cancelled"],
		"GL Entry": ["voucher_no", "account", "posting_date", "debit", "credit", "is_cancelled", "cost_center"],
		"Payment Ledger Entry": ["voucher_no", "against_voucher_no", "account", "amount", "delinked"],
	}
	result = {}
	for doctype, selected in fields.items():
		rows = frappe.get_all(doctype, fields=["name", *selected], order_by="name asc")
		result[doctype] = {"rows": len(rows), "sha256": sha256(frappe.as_json(rows).encode()).hexdigest()}
	return result


def late_capitalization(case="partial"):
	"""Repost the valuation of an already partially sold receipt through ERPNext."""
	from erpnext.stock.doctype.repost_item_valuation.repost_item_valuation import repost

	require_demo()
	pos_checks.ORIGIN = ORIGIN
	date = nowdate()
	supplier, item = fixtures()
	tag = _key()[:8]
	center = frappe.db.get_value(STORE, {"warehouse": STORES[0]}, "name")
	parent = frappe.db.get_value("Account", {"company": COMPANY, "root_type": "Asset", "is_group": 1,
		"account_name": "Current Assets"}, "name")
	if not parent:
		parent = frappe.db.get_value("Account", {"company": COMPANY, "root_type": "Asset", "is_group": 1}, "name")
	account = frappe.get_doc({"doctype": "Account", "account_name": "Капитализация после продажи " + tag,
		"company": COMPANY, "parent_account": parent, "account_type": "Current Asset"}).insert().name
	frappe.db.commit()
	with accounts() as passwords, ExitStack() as stack:
		owner, cashier = [stack.enter_context(_session()) for _ in range(2)]
		_cookie(owner, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, ORIGIN, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		pos_checks._cleanup_shift(cashier)
		pos_checks._raw(cashier, "open_shift", {"opening": 0})

		def post(operation, data):
			return _rpc(owner, ORIGIN, "finance_operations.post",
				{"company": COMPANY, "operation": operation, "data": data, "key": _key()})

		_, [sku] = _variants(owner, ORIGIN, "Поздняя капитализация " + tag, ("42",))
		pos_checks._price(owner, sku, 3900)
		receipt = _rpc(owner, ORIGIN, "purchases.save_receipt", {
			"company": COMPANY, "supplier": supplier, "store": center, "receipt": "", "version": "",
			"date": date, "delivery_note": "", "action": "receive", "bill": None, "payment": None,
			"items": [{"sku": sku, "qty": 10, "price": 1500}], "key": _key(),
		})["receipt"]
		sold_qty = 10 if case == "full" else 4
		sale = pos_checks._raw(cashier, "sale", approved(cashier, ORIGIN, pos_checks._base([(sku, sold_qty)])))["sale"]
		remaining = 10 - sold_qty
		assert _bin(sku, STORES[0]) == (remaining, remaining * 1500)
		credit = None
		if case == "returned_and_moved":
			sale_line = _rpc(owner, ORIGIN, "returns_views.sale", query={"sale": sale})["lines"][0]
			credit = _rpc(owner, ORIGIN, "returns.create", {"sale": sale, "reason": "Учебный возврат",
				"items": [{"row": sale_line["row"], "qty": 1, "condition": "resell"}], "key": _key()})["credit"]
			target = frappe.db.get_value(STORE, {"warehouse": STORES[1]}, "name")
			_rpc(owner, ORIGIN, "stores.transfer", {"source": center, "target": target,
				"items": [{"sku": sku, "qty": 2}], "key": _key()})
			remaining -= 1
		category = post("category", {"name": "", "title": "Доставка " + tag,
			"account": account, "kind": "Capitalizable", "archived": False})["name"]
		source = post("expense", {"category": category, "store": center, "supplier": supplier,
			"item": item, "amount": 2000, "date": date, "due_date": date, "basis": "Учебная доставка"})["name"]
		post("submit_expense", {"invoice": source})
		post("landed_cost", {"invoice": source, "receipt": receipt, "amount": 2000, "method": "Amount", "date": date})

		frappe.db.rollback()
		for name in frappe.get_all("Repost Item Valuation", filters={"company": COMPANY, "docstatus": 1,
			"status": "Queued", "item_code": sku, "warehouse": STORES[0]}, pluck="name"):
			repost(frappe.get_doc("Repost Item Valuation", name))
		from retail_management.return_checks import _ledger

		_ledger(sale, 3900 * sold_qty, 1700 * sold_qty)
		assert _bin(sku, STORES[0]) == (remaining, remaining * 1700), _bin(sku, STORES[0])
		if credit:
			_ledger(credit, -3900, -1700)
			assert _bin(sku, STORES[1]) == (2, 3400), _bin(sku, STORES[1])
		_pass(15, f"штатный Repost Item Valuation и совпадение GL/SLE ({case})")


def period_and_stock():
	"""Previous-month sale, current credit, opening inventory and a posted write-off."""
	from frappe.utils import add_days, getdate

	from retail_management.checks import sale_doc
	from retail_management.inventory import _entry
	from retail_management.purchases import _store

	require_demo()
	pos_checks.ORIGIN = ORIGIN
	today = getdate()
	prior = add_days(today.replace(day=1), -1)
	date = today.isoformat()
	prior_date = prior.isoformat()
	center = frappe.db.get_value(STORE, {"warehouse": STORES[0]}, "name")
	supplier, _ = fixtures()
	tag = _key()[:8]
	if not frappe.db.exists("Fiscal Year", {"year_start_date": ["<=", prior], "year_end_date": [">=", prior]}):
		ensure("Fiscal Year", {"year": f"Stage 12 {prior.year}"}, year_start_date=f"{prior.year}-01-01",
			year_end_date=f"{prior.year}-12-31")
	frappe.db.commit()
	with accounts() as passwords, _session() as owner:
		_cookie(owner, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")

		def report(day):
			return _rpc(owner, ORIGIN, "finance.report",
				query={"company": COMPANY, "from_date": day, "to_date": day, "store": center})["totals"]

		_, [sold, opening_sku, excess] = _variants(owner, ORIGIN, "Периоды " + tag, ("42", "44", "46"))
		start = report(prior_date)
		current = report(date)
		frappe.db.rollback()
		receipt = frappe.get_doc({"doctype": "Purchase Receipt", "company": COMPANY, "supplier": supplier,
			"set_posting_time": 1, "posting_date": prior, "posting_time": "08:00:00", "currency": "RUB",
			"items": [{"item_code": sold, "warehouse": STORES[0], "qty": 1, "rate": 1500}]})
		receipt.insert().submit()
		values = sale_doc(sold, 3900, STORES[0], "09:00:00")
		profile = frappe.copy_doc(frappe.get_doc("POS Profile", values["pos_profile"]))
		profile.name = "Учебная историческая касса " + tag
		profile.flags.name_set = True
		owner_name = frappe.db.get_value("User", {"email": OWNER}, "name")
		profile.set("applicable_for_users", [{"user": owner_name, "default": 0}])
		profile.insert()
		opening = frappe.get_doc({"doctype": "POS Opening Entry", "company": COMPANY, "pos_profile": profile.name,
			"user": owner_name, "posting_date": prior, "period_start_date": f"{prior} 07:00:00",
			"balance_details": [{"mode_of_payment": MODES[0], "opening_amount": 0}]}).insert().submit()
		values.update(posting_date=prior, pos_profile=profile.name)
		sale = frappe.get_doc(values).insert().submit()
		assert opening.docstatus == 1
		frappe.db.commit()
		posted = report(prior_date)
		assert posted["net_revenue"] - start["net_revenue"] == 3900
		assert posted["net_cost"] - start["net_cost"] == 1500
		_rpc(owner, ORIGIN, "returns.create",
			{"sale": sale.name, "items": [], "reason": "Учебный возврат в другом месяце", "key": _key()})
		credit = report(date)
		assert report(prior_date) == posted
		assert credit["net_revenue"] - current["net_revenue"] == -3900
		assert credit["net_cost"] - current["net_cost"] == -1500
		_pass(9, "продажа и возврат в разных календарных месяцах")

		_rpc(owner, ORIGIN, "inventory.opening", {"company": COMPANY, "store": center, "sku": opening_sku,
			"date": date, "layers": [{"qty": 1, "rate": 1500, "original_date": ""}],
			"comment": "Учебные начальные остатки", "key": _key()})
		opened = report(date)
		assert opened["management_profit"] == credit["management_profit"]
		assert _bin(opening_sku, STORES[0]) == (1, 1500)
		_rpc(owner, ORIGIN, "inventory.writeoff", {"company": COMPANY, "store": center, "sku": opening_sku,
			"qty": 1, "reason": "damage", "reference": tag, "comment": "Учебное списание",
			"expected_value": 1500, "key": _key()})
		written_off = report(date)
		assert written_off["stock_losses"] - opened["stock_losses"] == 1500
		assert written_off["management_profit"] - opened["management_profit"] == -1500
		assert written_off["net_revenue"] == opened["net_revenue"]
		_pass(11, "списание по учётной стоимости")
		frappe.db.rollback()
		_entry(_store(COMPANY, center), COMPANY, [(excess, 1, 1500)], "surplus", "Учебный излишек")
		frappe.db.commit()
		surplus = report(date)
		assert surplus["stock_losses"] == opened["stock_losses"]
		assert surplus["net_revenue"] == opened["net_revenue"]
		_pass(13, "начальный запас и подтверждённый излишек")


def cash_reconciliation():
	"""Reconcile a dedicated account's opening, movements and closing against native GL."""
	from frappe.utils import getdate

	require_demo()
	company = frappe.get_doc("Company", COMPANY)
	date = getdate()
	tag = _key()[:8]
	parent = frappe.db.get_value("Account", company.default_cash_account, "parent_account")
	account = frappe.get_doc({"doctype": "Account", "account_name": "Сверка денежных средств " + tag,
		"company": COMPANY, "parent_account": parent, "account_type": "Cash"}).insert().name
	equity = frappe.db.get_value("Account", {"company": COMPANY, "root_type": "Equity", "is_group": 0}, "name")
	for label, amount, opening in (("Начальный остаток", 20000, 1), ("Поступления покупателей", 30000, 0),
		("Поставщики", -12000, 0), ("Аренда", -5000, 0), ("Возврат покупателю", -3000, 0),
		("Изъятие", -2000, 0)):
		doc = frappe.get_doc({"doctype": "Journal Entry", "company": COMPANY, "voucher_type": "Journal Entry",
			"is_opening": "Yes" if opening else "No", "posting_date": date,
			"user_remark": "Учебная сверка. " + label, "accounts": [
				{"account": account, "debit_in_account_currency": max(amount, 0),
					"credit_in_account_currency": max(-amount, 0)},
				{"account": equity, "debit_in_account_currency": max(-amount, 0),
					"credit_in_account_currency": max(amount, 0)},
			]})
		doc.insert().submit()
	frappe.db.commit()
	row = next(row for row in finance.calculate(COMPANY, date, date)["cash"]["accounts"] if row["account"] == account)
	assert (row["opening"], row["inflow"], row["outflow"], row["closing"]) == (20000, 30000, 22000, 28000)
	gl = frappe.qb.DocType("GL Entry")
	from frappe.query_builder.functions import Sum

	native = frappe.qb.from_(gl).select(Sum(gl.debit - gl.credit)).where(
		(gl.company == COMPANY) & (gl.account == account) & (gl.is_cancelled == 0)).run()[0][0]
	assert native == row["closing"]
	_pass(20, "остаток 20 000 плюс 30 000 минус 22 000, итог 28 000 и сверка GL")


def replay_expense(path, verify=False):
	"""Preserve a synthetic request across an HTTP server restart."""
	import json
	import os
	from pathlib import Path

	require_demo()
	with accounts() as passwords, _session() as owner:
		_cookie(owner, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		if verify:
			state = json.loads(Path(path).read_text())
			reply = _rpc(owner, ORIGIN, "finance_operations.post", state["payload"])
			assert reply == state["result"], (reply, state["result"])
			assert frappe.db.count("Purchase Invoice", {"name": reply["name"]}) == 1
			_pass(24, "сохранённый ответ после перезапуска HTTP-процесса")
			return
		supplier, item = fixtures()
		frappe.db.commit()
		options = _rpc(owner, ORIGIN, "finance_operations.options", query={"company": COMPANY})
		category = next(row["name"] for row in options["categories"] if row["kind"] == "Operating" and not row["archived"])
		payload = {"company": COMPANY, "key": _key(), "operation": "expense", "data": {
			"category": category, "store": "", "supplier": supplier, "item": item, "amount": 4321,
			"date": nowdate(), "due_date": "", "basis": "Учебный повтор операции " + _key()}}
		result = _rpc(owner, ORIGIN, "finance_operations.post", payload)
		with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
			json.dump({"payload": payload, "result": result}, output)
