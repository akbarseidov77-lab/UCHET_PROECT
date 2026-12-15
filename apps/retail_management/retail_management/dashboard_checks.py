"""Repeatable dashboard checks on a synthetic retail site."""

import csv
from contextlib import ExitStack
from datetime import timedelta
from decimal import Decimal

import frappe

from retail_management import dashboard, finance
from retail_management.acceptance import accounts
from retail_management.demo import CASHIERS, COMPANY, OWNER, require_demo
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import STORE


def run(port=8316):
	require_demo()
	origin = f"http://127.0.0.1:{int(port)}"
	end = finance.today()
	start = end.replace(day=1)
	params = {"company": COMPANY, "from_date": str(start), "to_date": str(end), "store": ""}
	product = {**dict.fromkeys(dashboard.PRODUCT_FILTERS, ""), "group": "name", "sort": "net_revenue", "direction": "desc"}
	assert dashboard.allocate(Decimal("10.01"), [1, 1, 1]) == [Decimal("3.34"), Decimal("3.33"), Decimal("3.34")]
	assert dashboard.safe_text("00123") == "'00123"
	assert dashboard.safe_text("  =1+1") == "'  =1+1"
	assert dashboard.comparison({"margin": -2}, {"margin": -1})["margin"]["percent"] is None
	assert dashboard.comparison({"margin": 2}, {"margin": 0})["margin"]["percent"] is None
	assert dashboard.comparison({"margin": 2}, {"margin": 1})["margin"]["percent"] == 100
	assert finance.totals({})["average_check"] is None
	assert finance.totals({"expenses": 50})["management_profit"] == -50
	print("PASS A0 пороги сравнений, нулевые продажи, копейки и защита выгрузок", flush=True)
	with accounts() as passwords, ExitStack() as sessions:
		owner, cashier = [sessions.enter_context(_session()) for _ in range(2)]
		_cookie(owner, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, origin, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		financial = _rpc(owner, origin, "finance.report", query=params)
		for grain in ("day", "week", "month"):
			overview = _rpc(owner, origin, "dashboard.overview", query={**params, "grain": grain})
			assert overview["totals"] == financial["totals"], grain
			for key in ("net_revenue", "net_cost", "margin", "expenses", "stock_losses", "management_profit", "sales_count"):
				assert sum(finance.number(row[key]) for row in overview["trend"]) == finance.number(overview["totals"][key]), key
		window = overview["previous"]
		previous = _rpc(owner, origin, "finance.report", query={**params,
			"from_date": window["from_date"], "to_date": window["to_date"]})
		assert all(values["previous"] == previous["totals"][key]
			for key, values in window["comparison"].items())
		print("PASS A1 сверка дашборда, финансов, сравнения и трёх интервалов", flush=True)
		point = frappe.db.get_value(STORE, {"company": COMPANY}, "name")
		outlet = {**params, "store": point}
		values = _rpc(owner, origin, "dashboard.overview", query={**outlet, "grain": "day"})
		assert values["totals"] == _rpc(owner, origin, "finance.report", query=outlet)["totals"]
		assert [r["name"] for r in values["stores"]] == [point]
		assert values["as_of"].endswith("+03:00")
		active = frappe.db.get_value(STORE, point, "active")
		try:
			frappe.db.set_value(STORE, point, "active", 0)
			frappe.db.commit()
			closed = _rpc(owner, origin, "dashboard.overview", query={**outlet, "grain": "day"})
			assert closed["totals"] == values["totals"] and not closed["stores"][0]["active"]
		finally:
			frappe.db.set_value(STORE, point, "active", active)
			frappe.db.commit()
		assert dashboard.turnover(COMPANY, start, end, set(), 100)["value"] is None
		print("PASS A2 фильтр, закрытый магазин, московское время и пустая историческая база", flush=True)
		for group in ("name", "item_group", "variant_of", "size", "color"):
			batch = _rpc(owner, origin, "dashboard.products", query={**params, **product, "group": group, "page": 1})
			assert len(batch["rows"]) <= dashboard.PAGE
			assert batch["reconciliation"] == {"net_revenue": 0, "net_cost": 0}, batch["reconciliation"]
			assert all(a["net_revenue"] >= b["net_revenue"] for a, b in zip(batch["rows"], batch["rows"][1:]))
		print("PASS A3 пять группировок товаров, сортировка, серверная страница и сверка", flush=True)
		age = _rpc(owner, origin, "dashboard.ageing", query={**params,
			**dict.fromkeys(dashboard.PRODUCT_FILTERS, ""), "page": 1})
		for row in age["rows"]:
			assert abs(sum(b["qty"] for b in row["bands"].values()) - row["actual_qty"]) < 0.0001
			assert abs(sum(b["value"] for b in row["bands"].values()) - row["stock_value"]) < 0.06
		print("PASS A4 возраст запасов сверяется с Bin", flush=True)
		for report in ("finance", "stores", "sales", "products", "inventory", "employees"):
			res = owner.get(origin + "/api/method/retail_management.dashboard.export",
				params={**params, **product, "report": report}, timeout=30)
			assert res.ok and res.content.startswith(b"\xef\xbb\xbf"), report
			rows = list(csv.reader(res.content.decode("utf-8-sig").splitlines(), delimiter=";"))
			assert len(rows) > 1 and rows[0][0], report
		print("PASS A5 шесть форм CSV и кодировка", flush=True)
		for method, query in (("options", {"company": COMPANY}),
			("overview", {**params, "grain": "month"}), ("details", {**params, "report": "sales", "page": 1}),
			("products", {**params, **product, "page": 1}), ("export", {**params, **product, "report": "finance"}),
			("employees", {**params, "page": 1})):
			reply = cashier.get(origin + "/api/method/retail_management.dashboard." + method, params=query, timeout=25)
			assert reply.status_code == 403, method
		assert cashier.get(origin + "/retail-owner", timeout=25).status_code == 403
		_rpc(owner, origin, "dashboard.overview", query={**params, "company": "Чужая компания", "grain": "day"}, code=403)
		print("PASS A6 кассир и подмена компании", flush=True)

		for path in ("/api/resource/GL%20Entry", "/printview?doctype=Sales+Invoice",
			"/api/method/frappe.desk.query_report.run?report_name=General+Ledger"):
			assert cashier.get(origin + path, timeout=25).status_code == 403
		_live_sale(owner, cashier, sessions, passwords, origin, params)


def _live_sale(owner, cashier, sessions, passwords, origin, params):
	from retail_management import pos_checks
	from retail_management.acceptance import approved
	from retail_management.purchase_checks import _key, _variants

	pos_checks.ORIGIN = origin
	other = sessions.enter_context(_session())
	_cookie(other, origin, CASHIERS[1], passwords[CASHIERS[1]], "retail-cashier", "Рабочее место кассира")
	target = pos_checks._get(cashier, "context")["outlet"]
	for client in (cashier, other):
		pos_checks._cleanup_shift(client)
	user = frappe.db.get_value("User", {"email": CASHIERS[1]}, "name")
	original = pos_checks._get(other, "context")["outlet"]
	try:
		if original != target:
			_rpc(owner, origin, "staff.move", {"user": user, "outlet": target})
			_cookie(other, origin, CASHIERS[1], passwords[CASHIERS[1]], "retail-cashier", "Рабочее место кассира")
		_, [sku] = _variants(owner, origin, "Проверка обновления " + _key()[:8], ("42",))
		pos_checks._price(owner, sku, 3900)
		warehouse = frappe.db.get_value(STORE, {"company": COMPANY, "pos_template": target}, "warehouse")
		pos_checks._provision(sku, 2, warehouse=warehouse, rate=1500)
		for client in (cashier, other):
			pos_checks._raw(client, "open_shift", {"opening": 0})

		def summary():
			return _rpc(owner, origin, "dashboard.overview", query={**params, "grain": "day"})

		def sell(client):
			return pos_checks._raw(client, "sale", approved(client, origin, pos_checks._base([(sku, 1)])))["sale"]

		before = summary()
		invoices = [sell(cashier), sell(other)]
		after = summary()
		assert after["totals"]["sales_count"] == before["totals"]["sales_count"] + 2
		assert after["totals"]["net_revenue"] == before["totals"]["net_revenue"] + 7800
		assert all(pos_checks._get(client, "context")["shift"] for client in (cashier, other))
		credit = _rpc(owner, origin, "returns.create", {"sale": invoices[0], "items": [],
			"reason": "Учебная сверка сотрудников", "key": _key()})["credit"]
		frappe.db.rollback()
		sellers = [frappe.db.get_value("Sales Invoice", invoice, "owner") for invoice in invoices]
		assert sellers[0] != sellers[1]
		frappe.set_user(frappe.db.get_value("User", {"email": OWNER}, "name"))
		try:
			rows, refunds = dashboard._employee_rows(*dashboard.scope(params))
		finally:
			frappe.set_user("Administrator")
		assert set(sellers) <= {row["name"] for row in rows}
		refund = next(row for row in refunds if row["name"] == credit)
		assert refund["seller"] == sellers[0] != refund["actor"] and refund["amount"] == 3900
		print("PASS A7 обновление до закрытия смены, два продавца одной точки и автор возврата", flush=True)
		point = frappe.db.get_value(STORE, {"company": COMPANY, "pos_template": target}, "name")
		minimum = {"company": COMPANY, "store": point, "sku": sku}
		def low():
			report = _rpc(owner, origin, "dashboard.stock_alerts", query={**params, "store": point})
			return next((row["count"] for row in report["rows"] if row["label"] == "Запас ниже минимума"), 0)
		before_low = low()
		try:
			_rpc(owner, origin, "inventory_views.set_minimum", {**minimum, "minimum": 2})
			assert low() == before_low + 1
		finally:
			_rpc(owner, origin, "inventory_views.set_minimum", {**minimum, "minimum": None})
		assert low() == before_low
		print("PASS A8 появление и исчезновение уведомления о минимальном остатке", flush=True)
	finally:
		for client in (cashier, other):
			pos_checks._cleanup_shift(client)
		if original != target:
			_rpc(owner, origin, "staff.move", {"user": user, "outlet": original})


def reconcile_sources():
	"""Compare current stock and historical valuation with the underlying records."""
	from frappe.query_builder.functions import Sum

	require_demo()
	date = finance.today()
	start = date.replace(day=1)
	points = dashboard.inventory_views._stores(COMPANY, None)
	warehouse_names = [row.warehouse for row in points]
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = frappe.qb.from_(sle).select(Sum(sle.stock_value_difference)).where(
		(sle.company == COMPANY) & (sle.is_cancelled == 0) & sle.warehouse.isin(warehouse_names))
	opening = query.where(sle.posting_date < start).run()[0][0]
	closing = query.where(sle.posting_date <= date).run()[0][0]
	money = finance.calculate(COMPANY, start, date)["totals"]
	valuation = dashboard.turnover(COMPANY, start, date, set(warehouse_names), money["net_cost"])
	assert finance.number(valuation["opening"]) == finance.number(opening)
	assert finance.number(valuation["closing"]) == finance.number(closing)
	average = (finance.number(opening) + finance.number(closing)) / 2
	if opening is not None and average > 0 and money["net_cost"] >= 0:
		assert valuation["value"] == finance.ratio(money["net_cost"], average)
	else:
		assert valuation["value"] is None

	products, _, _, snapshot = dashboard._product_report(COMPANY, start, date, None, points, {})
	bin_doc = frappe.qb.DocType("Bin")
	qty, value = (frappe.qb.from_(bin_doc).select(Sum(bin_doc.actual_qty), Sum(bin_doc.stock_value))
		.where(bin_doc.warehouse.isin(warehouse_names))).run()[0]
	assert finance.number(qty) == finance.number(snapshot["qty"])
	assert finance.money(value) == finance.money(snapshot["cost_value"])
	assert snapshot["unpriced"] > 0 and sum(row["retail_value"] for row in products) == snapshot["retail_value"]
	quarantine, all_warehouses = dashboard._quarantine(COMPANY, points)
	value = (frappe.qb.from_(bin_doc).select(Sum(bin_doc.stock_value))
		.where(bin_doc.warehouse.isin(list(all_warehouses - set(warehouse_names))))).run()[0][0]
	assert finance.money(value) == quarantine["cost"]
	assert dashboard.turnover(COMPANY, start, date, {"Несуществующий склад"}, 100)["value"] is None
	debts = dashboard._debts(COMPANY, None)
	assert dashboard._details(COMPANY, start - timedelta(days=1), start - timedelta(days=1), None, "debts") == debts
	print({"opening": opening, "closing": closing, "turnover": valuation["value"],
		"stock": snapshot["qty"], "unpriced": snapshot["unpriced"], "quarantine": quarantine["cost"]}, flush=True)
	print("PASS A9 текущий Bin, розничная оценка, карантин, историческая стоимость и актуальность долга", flush=True)


def reconcile_landed_cost():
	"""Catch double counting of a freight invoice and its posted capitalization."""
	from retail_management.finance_checks import late_capitalization

	require_demo()
	date = finance.today()
	before = dashboard._period_data(COMPANY, date, date, None)["totals"]
	late_capitalization()
	frappe.db.rollback()
	after = dashboard._period_data(COMPANY, date, date, None)["totals"]
	assert after["net_revenue"] - before["net_revenue"] == 15600
	assert after["net_cost"] - before["net_cost"] == 6800
	assert after["expenses"] == before["expenses"]
	assert after["management_profit"] - before["management_profit"] == 8800
	print("PASS A10 дашборд обновил себестоимость после LCV без повторного расхода", flush=True)


def reconcile_history(port=8316):
	"""Check a historical credit, grouped product exports and tender reconciliation."""
	require_demo()
	end = finance.today()
	origin = f"http://127.0.0.1:{int(port)}"
	doc = frappe.qb.DocType("Sales Invoice")
	original = frappe.qb.DocType("Sales Invoice").as_("original")
	rows = (frappe.qb.from_(doc).join(original).on(doc.return_against == original.name)
		.select(doc.name, doc.posting_date, original.name.as_("sale"), original.posting_date.as_("sale_date"))
		.where((doc.company == COMPANY) & (doc.docstatus == 1) & (doc.is_return == 1)
			& (doc.posting_date >= end.replace(day=1)) & (original.posting_date < end.replace(day=1)))
		.run(as_dict=True))
	assert rows, "Используйте синтетическую копию со сценарием возврата из другого месяца."
	credit = rows[0]
	other_company = frappe.db.get_value("Company", {"name": ["!=", COMPANY]}, "name")
	with accounts() as passwords, _session() as owner:
		_cookie(owner, origin, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		def params(start, finish):
			return {"company": COMPANY, "from_date": str(start), "to_date": str(finish), "store": ""}
		for date, voucher, other_name in ((credit.posting_date, credit.name, credit.sale),
			(credit.sale_date, credit.sale, credit.name)):
			values = params(date, date)
			financial = _rpc(owner, origin, "finance.report", query=values)
			visible = {row["name"] for row in financial["details"] if row["doctype"] == "Sales Invoice"}
			assert voucher in visible and other_name not in visible
			overview = _rpc(owner, origin, "dashboard.overview", query={**values, "grain": "day"})
			assert overview["totals"] == financial["totals"]
		values = params(end.replace(day=1), end)
		overview = _rpc(owner, origin, "dashboard.overview", query={**values, "grain": "day"})
		financial = _rpc(owner, origin, "finance.report", query=values)
		assert finance.money(sum(row["amount"] for row in overview["cash"]["modes"] if row["direction"] == "in")) == (
			finance.money(sum(row["amount"] for row in financial["cash"]["rows"] if row["amount"] > 0)))
		for group in ("item_group", "variant_of"):
			response = owner.get(origin + "/api/method/retail_management.dashboard.export", params={
				**values, **dict.fromkeys(dashboard.PRODUCT_FILTERS, ""), "group": group,
				"sort": "margin", "direction": "desc", "report": "products",
			}, timeout=25)
			assert response.ok
			items = list(csv.DictReader(response.content.decode("utf-8-sig").splitlines(), delimiter=";"))
			assert sum(finance.number(row["Чистая выручка"]) for row in items) == finance.number(financial["totals"]["net_revenue"])
			assert sum(finance.number(row["Чистая себестоимость"]) for row in items) == finance.number(financial["totals"]["net_cost"])
			margins = [finance.number(row["Валовая прибыль"]) for row in items]
			assert margins == sorted(margins, reverse=True)
		if other_company:
			_rpc(owner, origin, "dashboard.overview", query={**values, "company": other_company, "grain": "day"}, code=403)
	print("PASS A11 возврат в другом месяце, сверка наличных потоков и товарных групп в CSV", flush=True)
