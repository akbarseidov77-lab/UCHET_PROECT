"""Stage 15.5 integration checks for the synthetic Frappe site."""

from contextlib import ExitStack
from datetime import date, timedelta

import frappe

from retail_management import attendance, pos_checks
from retail_management import dashboard as owner_dashboard
from retail_management.acceptance import accounts, approved
from retail_management.checks import STORES, SUPPLIER, account_net, balance, submit
from retail_management.demo import COMPANY, MODES, ensure, require_demo
from retail_management.finance_checks import migration_snapshot
from retail_management.history_archive import DOCTYPE
from retail_management.purchase_checks import _key, _parallel, _variants
from retail_management.staff_checks import _rpc
from retail_management.store_model import STORE

ORIGIN = "http://127.0.0.1:8326"


def run():
	require_demo()
	assert frappe.conf.get("retail_history_archive") == "local"
	pos_checks.ORIGIN = ORIGIN
	today = date.fromisoformat(frappe.utils.nowdate())
	yesterday, opening, last_month = (str(today - timedelta(days=days)) for days in (1, 3, 31))
	s1, s2 = (frappe.db.get_value(STORE, {"warehouse": wh}, "name") for wh in STORES)
	tag = _key()[:8]
	with accounts() as passwords, ExitStack() as stack:
		owner, clerk, _, _ = pos_checks._sessions(stack, passwords)
		_, (sku, other) = _variants(owner, ORIGIN, "Проверка истории " + tag, ("42", "44"))
		for code in (sku, other):
			pos_checks._price(owner, code, 2500)
		_rpc(owner, ORIGIN, "catalog.barcodes", {"sku": sku, "codes": ["155" + tag]})
		ensure("Supplier", {"supplier_name": SUPPLIER}, supplier_type="Company")
		for product, qty, rate, clock in ((sku, 1, 800, "08:00:00"), (sku, 3, 900, "08:01:00"),
			(other, 2, 1000, "08:02:00")):
			submit("Purchase Receipt", company=COMPANY, supplier=SUPPLIER, set_posting_time=1,
				posting_date=opening, posting_time=clock, currency="RUB",
				items=[{"item_code": product, "warehouse": STORES[0], "qty": qty, "rate": rate}])
		frappe.db.commit()
		pos_checks._cleanup_shift(clerk)
		pos_checks._raw(clerk, "open_shift", {"opening": 1500})
		try:
			_scenarios(owner, clerk, sku, other, s1, s2, today, yesterday, last_month, tag)
		finally:
			frappe.db.rollback()
			pos_checks._cleanup_shift(clerk)


def _scenarios(owner, clerk, sku, other, s1, s2, today, yesterday, last_month, tag):
	def api(method, data=None, *, query=None, client=owner, status=200):
		return _rpc(client, ORIGIN, "historical_sales." + method, data, query=query, code=status)

	def data(mode, items, **overrides):
		return {**{"company": COMPANY, "store": s1, "date": yesterday, "time": "15:00", "mode": mode,
			"payment": MODES[0], "reference": "Учебный-" + _key(), "reason": "Пропущен учебный документ",
			"comment": "", "items": items}, **overrides}

	def line(code, qty=1, price=2000, discount=0, cost=None):
		return {"sku": code, "qty": qty, "price": price, "discount": discount, "cost": cost}

	def request(payload, **kwargs):
		quote = api("preview", payload, **kwargs)
		return {**payload, "key": _key(), "quote": quote["quote"], "confirmed": True}, quote["plan"]

	def report(day, store="", origin="all"):
		return _rpc(owner, ORIGIN, "finance.report", query={"company": COMPANY, "from_date": day, "to_date": day,
			"store": store, "origin": origin})["totals"]

	shift = pos_checks._get(clerk, "shift_totals")
	stats_before = {doctype: frappe.get_all(doctype, fields=["name", "modified"], order_by="name asc")
		for doctype in (attendance.DAY, attendance.EVENT)}
	assert api("products", query={"company": COMPANY, "store": s1, "query": "155" + tag})["rows"][0]["name"] == sku
	assert api("preview", data("archive", [line(sku)], date=str(today + timedelta(days=1))),
		status=400)["error"]["code"] == "date"
	path = ORIGIN + "/api/method/retail_management.historical_sales."
	assert clerk.get(path + "options", timeout=15).status_code == 403
	assert clerk.post(path + "preview", json=data("archive", [line(sku)]), timeout=15).status_code == 403
	assert api("preview", data("ledger", [line(sku, 5)]), status=409)["error"]["code"] == "historical_stock"

	ledger, plan = request(data("ledger", [line(sku, 2, 2300, 300), line(other, price=1800)]))
	assert (plan["total"], plan["cost"], plan["margin"]) == (5800, 2700, 3100), plan
	baseline = report(yesterday, s1, "historical")
	posted = api("save", ledger)
	assert api("save", ledger) == posted
	frappe.db.rollback()
	invoice = frappe.get_doc("Sales Invoice", posted["invoice"])
	payment = frappe.get_doc("Payment Entry", posted["payment_entry"])
	assert str(invoice.posting_date) == str(payment.posting_date) == yesterday
	assert [balance(code, STORES[0]) for code in (sku, other)] == [2, 1]
	assert account_net(payment.name, payment.paid_to) == 5800
	assert not invoice.pos_profile and not invoice.is_pos
	try:
		payment.cancel()
	except frappe.ValidationError as error:
		assert "журнале исторических операций" in str(error), error
		frappe.db.rollback()
	else:
		raise AssertionError("Direct cancellation escaped the history journal")
	after = report(yesterday, s1, "historical")
	assert (after["sales"] - baseline["sales"], after["cost"] - baseline["cost"],
		after["sales_count"] - baseline["sales_count"], after["sold_qty"] - baseline["sold_qty"]) == (5800, 2700, 1, 3)
	assert api("preview", data("ledger", [line(sku)], time="14:00"), status=409)["error"]["code"] == "later_stock"
	print("PASS ledger posting, two FIFO layers, multiple items, discount, payment, date, late stock guard", flush=True)
	unchanged = migration_snapshot()
	prior = report(last_month, s2, "historical")
	archive, plan = request(data("archive", [line(sku, cost=600), line(other, discount=450)], date=last_month, store=s2))
	assert plan["cost"] is None and plan["margin"] is None
	archived = api("save", archive)
	second, _ = request(data("archive", [line(sku, cost=400)], date=last_month, store=s2, payment=MODES[1]))
	duplicate = {**second, "key": _key()}
	outcomes = _parallel((owner, owner), ORIGIN, (("historical_sales.save", second), ("historical_sales.save", duplicate)))
	assert sorted(code for code, _ in outcomes) == [200, 409], outcomes
	frappe.db.rollback()
	assert migration_snapshot() == unchanged
	stats = report(last_month, s2, "historical")
	assert stats["sales_count"] - prior["sales_count"] == 2 and stats["sales"] - prior["sales"] == 5550, stats
	assert stats["cost"] - prior["cost"] == 1000 and stats["net_cost"] is None and stats["margin"] is None
	assert report(last_month, s1, "historical")["sales"] == 0
	assert report(last_month, s2, "ordinary")["sales"] == 0
	dashboard = {"company": COMPANY, "store": s2, "from_date": last_month, "to_date": last_month, "origin": "historical"}
	business = _rpc(owner, ORIGIN, "dashboard.overview", query={**dashboard, "grain": "day"})
	assert business["trend"][0]["margin"] is None and business["totals"]["sales"] == stats["sales"], business["trend"]
	assert sum(tender["amount"] for tender in business["cash"]["tenders"]) == stats["sales"]
	assert any(row.get("operation") == archived["name"] for row in business["activity"])
	for group, name in (("name", other), ("variant_of", None), ("item_group", None)):
		products = _rpc(owner, ORIGIN, "dashboard.products", query={**dashboard,
			**dict.fromkeys(owner_dashboard.PRODUCT_FILTERS, ""), "group": group, "sort": "net_revenue",
			"direction": "desc", "page": 1})
		assert products["reconciliation"] == {"net_revenue": 0, "net_cost": None}
		assert any(row["margin"] is None for row in products["rows"] if name is None or row["name"] == name)
	assert pos_checks._get(clerk, "shift_totals") == shift
	print("PASS archive, two points and purchases, previous month, unknown COGS, unchanged registers, shift and replay",
		flush=True)

	def amend(name, revision, action, items=()):
		return {"name": name, "revision": revision, "action": action, "reason": "Синтетическая сверка",
			"items": list(items), "key": _key()}

	correction = amend(archived["name"], 1, "correct", [line(sku, cost=600)])
	assert api("amend", correction)["revision"] == 2
	assert api("amend", correction)["revision"] == 2
	assert api("amend", amend(archived["name"], 2, "cancel"))["state"] == "Cancelled"
	details = api("detail", query={"name": archived["name"]})
	assert [event["action"] for event in details["history"]] == ["cancel", "correct", "create"]
	assert api("amend", amend(posted["name"], 1, "cancel"))["state"] == "Cancelled"
	frappe.db.rollback()
	assert [balance(code, STORES[0]) for code in (sku, other)] == [4, 2]
	assert frappe.db.get_value("Sales Invoice", posted["invoice"], "docstatus") == 2
	assert frappe.db.get_value("Payment Entry", posted["payment_entry"], "docstatus") == 2
	assert frappe.db.count(DOCTYPE, {"external_ref": archive["reference"]}) == 1
	assert pos_checks._get(clerk, "shift_totals") == shift
	for doctype, rows in stats_before.items():
		assert frappe.get_all(doctype, fields=["name", "modified"], order_by="name asc") == rows
	print("PASS archival correction and audit, native cancellation and immediate stock restoration", flush=True)
	ordinary = pos_checks._base([(sku, 1)])
	sale = pos_checks._raw(clerk, "sale", approved(clerk, ORIGIN, ordinary))
	frappe.db.rollback()
	assert str(frappe.db.get_value("Sales Invoice", sale["sale"], "posting_date")) == str(today)
	assert pos_checks._get(clerk, "shift_totals")["total"] == 2500
	print("PASS ordinary POS and current shift", flush=True)


def browser(directory):
	"""Capture the authorized interface with a fresh synthetic assortment."""
	import json
	import subprocess
	from pathlib import Path

	from retail_management.demo import OWNER
	from retail_management.staff_checks import _cookie, _session

	require_demo()
	target = Path(directory).resolve()
	assert target.is_relative_to("/tmp") or target.is_relative_to("/workspace/scratch")
	target.mkdir(parents=True, exist_ok=True)
	with accounts() as passwords, ExitStack() as stack:
		client = stack.enter_context(_session())
		_cookie(client, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_, (first, second) = _variants(client, ORIGIN, "Футболка учебная " + _key()[:6], ("42", "44"))
		store = frappe.db.get_value(STORE, {"warehouse": STORES[0]}, "name")
		barcode = "B155" + _key()[:9]
		_rpc(client, ORIGIN, "catalog.barcodes", {"sku": first, "codes": [barcode]})
		data = {"sid": client.cookies.get("sid"), "origin": ORIGIN, "directory": str(target), "store": store,
			"date": str(date.fromisoformat(frappe.utils.nowdate()) - timedelta(days=1)), "payment": MODES[0],
			"barcode": barcode, "first": first, "second": second, "reference": "Учебный чек " + _key()[:7]}
		script = Path(__file__).resolve().parents[3] / "ops/retail/check-stage155.cjs"
		subprocess.run(["node", str(script)], input=json.dumps(data), text=True, check=True)


def adapter():
	"""Validate projection and duplicate detection using an imported synthetic row."""
	from types import SimpleNamespace
	from unittest.mock import patch

	from retail_management import cashier, finance, history_archive

	require_demo()
	sale_day = "2025-12-15"
	store = frappe.db.get_value(STORE, {"warehouse": STORES[0]}, "name")
	external = {"name": "IMPORT-SYNTHETIC-17", "owner": "УЧЕБНЫЙ ИМПОРТ", "currency": "RUB", "date": sale_day,
		"store": store, "cost_center": STORES[0], "payment": MODES[0], "items": [
			{"sku": "SYNTHETIC", "price": 2500, "qty": 2, "amount": 4400, "cost_total": 1800}]}
	provider = SimpleNamespace(
		contains=lambda company, point, ref: (company, point, ref.casefold()) == (COMPANY, store, "импорт-17"),
		rows=lambda company, start, end: [external] if company == COMPANY and str(start) <= sale_day <= str(end) else [],
	)
	with patch.object(history_archive, "_backend", return_value=provider):
		try:
			history_archive.verify_reference(COMPANY, store, "Импорт-17")
		except cashier.CashierError as error:
			assert error.code == "previous_sale"
		else:
			raise AssertionError("Imported row did not prevent a duplicate")
		result = finance.sale_rows([COMPANY], sale_day, sale_day, "historical")
		assert len(result) == 1 and result[0]["values"]["sales"] == 4400
		assert not finance.sale_rows([COMPANY], sale_day, sale_day, "ordinary")
	print("PASS synthetic imported archive profile and source-reference duplicate guard", flush=True)


def snapshot():
	"""Hash persisted business data and synthetic-file metadata for the migration rehearsal."""
	from hashlib import sha256

	require_demo()
	tables = {
		"Item": ["name", "item_name", "image", "disabled"],
		"Item Barcode": ["name", "parent", "barcode"],
		"File": ["name", "content_hash", "file_name", "attached_to_doctype", "attached_to_name"],
		"User": ["name", "enabled"],
		attendance.DAY: ["name", "creation", "modified"],
		attendance.EVENT: ["name", "creation", "modified"],
		DOCTYPE: ["name", "payload", "state", "revision"],
		"Retail Historical Event": ["name", "action", "new_payload", "old_payload"],
	}
	result = migration_snapshot()
	for doctype, fields in tables.items():
		rows = frappe.get_all(doctype, fields=fields, order_by="name asc")
		result[doctype] = {"rows": len(rows), "sha256": sha256(frappe.as_json(rows).encode()).hexdigest()}
	return result
