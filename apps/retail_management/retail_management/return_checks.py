"""Stage 11 end-to-end checks on an isolated synthetic MariaDB site."""

import json
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.utils import add_days, nowdate

from retail_management import pos_checks, returns
from retail_management.acceptance import accounts, approved
from retail_management.checks import STORES, account_net
from retail_management.demo import CASHIERS, COMPANY, MODES, OWNER, PRICE_LIST, require_demo
from retail_management.purchase_checks import _bin, _key, _parallel, _variants
from retail_management.staff_checks import _cookie, _rpc, _session
from retail_management.store_model import STORE

ORIGIN = "http://127.0.0.1:8314"


def _pass(number, description):
	print(f"PASS {number:02d} {description}", flush=True)


def _build(owner):
	tag = _key()[:7]
	_, skus = _variants(owner, ORIGIN, "Возвраты " + tag, ("42", "44", "46", "48", "50", "52"))
	_, extras = _variants(owner, ORIGIN, "Обмен " + tag, ("42", "44", "46", "48", "50", "52"), "Бордовый")
	prices = [3900, 2800, 1900, 5000, 4500, 5000, 3900, 3500, 3900, 4500, 2000, 3900]
	for sku, price in zip([*skus, *extras], prices, strict=True):
		pos_checks._price(owner, sku, price)
	for sku in (*skus[:4], skus[-1], *extras[2:]):
		pos_checks._provision(sku, 30, rate=2000 if sku == skus[3] else 1500)
	for sku in (skus[4], extras[0]):
		pos_checks._provision(sku, 1, rate=1500)
		pos_checks._provision(sku, 1, rate=1700, time="06:01:00")
	pos_checks._provision(extras[1], 4, STORES[1])
	return [*skus, *extras]


def _select(invoice, sku, qty, condition="resell"):
	return [{"row": row["row"], "qty": qty, "condition": condition} for row in invoice["lines"] if row["sku"] == sku]


def _fields(sale, items=()):
	return {"sale": sale, "items": list(items), "reason": "Не подошёл размер", "key": _key()}


def _payout(credit, shift="", mode="", reference="", reason=""):
	return {"credit": credit, "mode": mode, "shift": shift, "reference": reference, "payment_reason": reason, "key": _key()}


def _stored_credit(sale):
	frappe.db.rollback()
	return frappe.get_all("Sales Invoice", filters={"return_against": sale, "docstatus": 1},
		fields=["name", "grand_total", "outstanding_amount", "owner"])


def _ledger(invoice, amount, cost):
	frappe.db.rollback()
	doc = frappe.get_doc("Sales Invoice", invoice)
	assert frappe.db.count("GL Entry", {"voucher_no": invoice, "is_cancelled": 0}) >= 4
	assert round(sum(account_net(invoice, name) for name in {row.income_account for row in doc.items}), 2) == -amount
	assert round(sum(account_net(invoice, name) for name in {row.expense_account for row in doc.items}), 2) == cost
	assert returns.ledger_amounts([invoice])[invoice] == -cost


def run(replay_path):
	require_demo()
	pos_checks.ORIGIN = ORIGIN
	with accounts() as passwords, ExitStack() as stack:
		owner, left, other, _ = pos_checks._sessions(stack, passwords)
		second = stack.enter_context(_session())
		_cookie(second, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		pos_checks._cleanup_shift(left)
		pos_checks._cleanup_shift(other)
		other_user = frappe.db.get_value("User", {"email": CASHIERS[1]}, "name")
		outlet = frappe.db.get_value(STORE, {"warehouse": STORES[1]}, "pos_template")
		if pos_checks._get(other, "context")["outlet"] != outlet:
			_rpc(owner, ORIGIN, "staff.move", {"user": other_user, "outlet": outlet})
			_cookie(other, ORIGIN, CASHIERS[1], passwords[CASHIERS[1]], "retail-cashier", "Рабочее место кассира")
		dress, trousers, blouse, margin, multi_fifo, drawer, fifo, away, equal, dear, cheap, season = _build(owner)
		original_shift = pos_checks._raw(left, "open_shift", {"opening": 0})["shift"]
		pos_checks._raw(other, "open_shift", {"opening": 0})

		def action(method, fields, status=200, client=owner):
			return _rpc(client, ORIGIN, method, fields, code=status)

		def detail(sale):
			return _rpc(owner, ORIGIN, "returns_views.sale", query={"sale": sale})

		def sell(lines, mode=MODES[0], client=left):
			body = approved(client, ORIGIN, pos_checks._base(lines, mode))
			return pos_checks._raw(client, "sale", body)["sale"]

		def request(lines, *, kind="percent", sku="", value=10, action_name="approve"):
			base = pos_checks._base(lines)
			quote = pos_checks._raw(left, "quote", base)
			req = action("discounts.request", {**base, "quote": quote["quote"], "reason": "Учебное согласование"},
				client=left)["request"]
			decision = {"request": req, "action": action_name, "reason": "Контроль владельца"}
			if action_name == "approve":
				decision.update(kind=kind, sku=sku, value=value)
			terms = action("discounts.decide", decision)
			return base, quote, req, terms

		first = sell([(dress, 1)])
		original = detail(first)
		before = _bin(dress, STORES[0])[0]
		preview = action("returns.preview", {"sale": first, "items": [], "reason": "Проверка"})
		credit = action("returns.create", _fields(first))
		assert preview["refund"] == credit["refund"] == 3900
		assert _bin(dress, STORES[0])[0] == before + 1
		final = detail(first)
		assert final["total"] == original["total"] == 3900 and final["credits"][0]["remaining"] == 3900
		assert original["owner"] != final["credits"][0]["owner"]
		assert _stored_credit(first)[0]["outstanding_amount"] == -3900
		_ledger(credit["credit"], -3900, -1500)
		_pass(1, "linked credit, source and historical income and stock ledgers")

		three = sell([(dress, 1), (trousers, 1), (blouse, 1)])
		card = detail(three)
		before = {sku: _bin(sku, STORES[0])[0] for sku in (dress, trousers, blouse)}
		partial = action("returns.create", _fields(three, _select(card, trousers, 1)))
		assert card["total"] == 8600 and partial["refund"] == 2800 and card["total"] - partial["refund"] == 5800
		assert {_sku: _bin(_sku, STORES[0])[0] for _sku in before} == {**before, trousers: before[trousers] + 1}
		code = "000" + _key()[:8]
		action("catalog.barcodes", {"sku": trousers, "codes": [code]})
		filtered = _rpc(owner, ORIGIN, "returns_views.sales", query={"from_date": nowdate(), "to_date": nowdate(),
			"store": card["store"], "number": three, "employee": card["owner"], "item": code,
			"status": "partial", "page": 1})
		assert [row["name"] for row in filtered["rows"]] == [three]
		assert any(row["net_revenue"] == round(row["sales"] - row["returns"], 2)
			for row in _rpc(owner, ORIGIN, "returns_views.financial",
				query={"from_date": nowdate(), "to_date": nowdate(), "store": card["store"]}))
		_pass(2, "partial 8600 minus 2800, stock isolation, filters and financial period")

		several = sell([(trousers, 3)])
		for qty in (1, 2):
			assert action("returns.create", _fields(several, _select(detail(several), trousers, qty)))["refund"] == 2800 * qty
		action("returns.create", _fields(several), 409)
		assert sum(row["grand_total"] for row in _stored_credit(several)) == -8400
		_pass(3, "three units across two documents; excessive return rejected")

		historical = sell([(dress, 1)])
		pos_checks._price(owner, dress, 4500)
		assert action("returns.create", _fields(historical))["refund"] == 3900
		pos_checks._price(owner, dress, 3900)
		pos_checks._price(owner, dress, 3900.03)
		rounded = sell([(dress, 3)])
		original_total = detail(rounded)["total"]
		amounts = [
			action("returns.create", _fields(rounded, _select(detail(rounded), dress, 1)))["refund"]
			for _ in range(3)
		]
		assert round(sum(amounts), 2) == original_total
		pos_checks._price(owner, dress, 3900)
		_pass(4, "historical 3900 after repricing and the original rounded payment across partial credits")

		base, _, _, _ = request([(dress, 1)], sku=dress)
		sold = pos_checks._raw(left, "sale", approved(left, ORIGIN, base))
		assert sold["total"] == 3510 and sold["discount"] == 390
		assert action("returns.create", _fields(sold["sale"]))["refund"] == 3510
		_pass(5, "original 10-percent discount retained on credit")

		one = sell([(fifo, 1)])
		pos_checks._price(owner, fifo, 3500)
		two = sell([(fifo, 1)])
		last = action("returns.create", _fields(two))
		assert last["refund"] == 3500 and last["cost"] == 1700 and _bin(fifo, STORES[0]) == (1, 1700)
		_ledger(one, 3900, 1500)
		_ledger(two, 3500, 1700)
		_ledger(last["credit"], -3500, -1700)
		assert 3900 + 3500 - last["refund"] - (1500 + 1700 - last["cost"]) == 2400
		_pass(6, "FIFO from two sales, net revenue 3900, COGS 1500, margin 2400")

		both = sell([(multi_fifo, 2)])
		_ledger(both, 9000, 3200)
		for _ in range(2):
			restored = action("returns.create", _fields(both, _select(detail(both), multi_fifo, 1)))
			assert restored["cost"] == 1600
			_ledger(restored["credit"], -4500, -1600)
		assert _bin(multi_fifo, STORES[0]) == (2, 3200)
		_pass(7, "multilayer sale: native average 1600 per unit across SLE and GL")

		unfit = sell([(equal, 2)])
		balance = _bin(equal, STORES[0])
		damaged = action("returns.create", _fields(unfit, _select(detail(unfit), equal, 1, "damaged")))
		_ledger(damaged["credit"], -3900, -1500)
		issue = frappe.get_doc("Stock Entry", damaged["write_off"])
		assert issue.retail_customer_return == damaged["credit"] and issue.items[0].s_warehouse != STORES[0]
		assert _bin(equal, issue.items[0].s_warehouse) == (0, 0)
		assert account_net(issue.name, issue.items[0].expense_account) == 1500
		review = action("returns.create", _fields(unfit, _select(detail(unfit), equal, 1, "review")))
		frappe.db.rollback()
		review_wh = frappe.get_doc("Sales Invoice", review["credit"]).items[0].warehouse
		assert _bin(equal, review_wh) == (1, 1500) and _bin(equal, STORES[0]) == balance
		_pass(8, "quarantine, linked material issue, one loss, review stock isolated")

		second_sale = sell([(away, 1)], client=other)
		before = _bin(away, STORES[0])
		regional = action("returns.create", _fields(second_sale))
		assert regional["warehouse"] == STORES[1] and _bin(away, STORES[0]) == before and _bin(away, STORES[1])[0] == 4
		_pass(9, "original outlet warehouse only")

		for mode in MODES:
			purchase = sell([(trousers, 1)], mode)
			credit_name = action("returns.create", _fields(purchase))["credit"]
			payment = action("returns.pay", _payout(credit_name, original_shift, reference="Учебный платёж"))
			assert payment["mode"] == mode and payment["amount"] == 2800
			frappe.db.rollback()
			native = frappe.get_doc("Payment Entry", payment["payment"])
			assert account_net(native.name, native.paid_from) == -2800 and native.references[0].allocated_amount == -2800
			assert _stored_credit(purchase)[0]["outstanding_amount"] == 0
		_pass(10, "cash, card and SBP native payout accounts")

		payout = _payout(credit["credit"])
		assert detail(first)["credits"][0]["remaining"] == 3900
		action("returns.pay", {**payout, "mode": MODES[1], "reference": "Тест"}, 400)
		result = action("returns.pay", payout)
		assert result["shift"] is None and action("returns.pay", payout) == result
		action("returns.pay", {**payout, "key": _key()}, 409)
		_pass(11, "deferred payout, document settlement, duplicate rejected")

		previous_day = sell([(dress, 1)])
		pos_checks._cleanup_shift(left)
		frappe.db.rollback()
		closing = frappe.db.get_value("POS Opening Entry", original_shift, "pos_closing_entry")
		snapshot = frappe.get_doc("POS Closing Entry", closing).as_dict()
		current = pos_checks._raw(left, "open_shift", {"opening": 2000})["shift"]
		assert current != original_shift
		previous_credit = action("returns.create", _fields(previous_day))["credit"]
		action("returns.pay", _payout(previous_credit, original_shift), 409)
		assert sell([(drawer, 3)])
		action("returns.pay", _payout(previous_credit, current))
		frappe.db.rollback()
		assert frappe.get_doc("POS Closing Entry", closing).as_dict() == snapshot
		_pass(12, "old closing preserved; payout linked to current shift")
		summary = pos_checks._get(left, "closing_preview")
		cash = next(row for row in summary["payments"] if row["cash"])
		assert (cash["opening"], cash["sales"], cash["refunds"], cash["expected"]) == (2000, 15000, 3900, 13100)
		pos_checks._cleanup_shift(left)
		frappe.db.rollback()
		closed = frappe.db.get_value("POS Opening Entry", current, "pos_closing_entry")
		assert frappe.db.get_value("POS Closing Entry Detail", {"parent": closed, "mode_of_payment": MODES[0]},
			["expected_amount", "difference"]) == (13100, 0)
		_pass(13, "submitted POS closing preserves 13100 expected cash")
		current = pos_checks._raw(left, "open_shift", {"opening": 8000})["shift"]

		for sku, delta in ((dear, 600), (equal, 0), (cheap, -1900)):
			source = sell([(dress, 1)])
			balance = _bin(sku, STORES[0])[0]
			fields = {**_fields(source), "replacement": [{"sku": sku, "qty": 1}]}
			quote = action("returns.exchange_preview", {key: value for key, value in fields.items() if key != "key"})
			assert quote["delta"] == delta
			args = {**fields, "mode": "", "shift": current, "reference": "", "payment_reason": "",
				"confirmed_delta": delta}
			swapped = action("returns.exchange", args)
			assert swapped["delta"] == delta and action("returns.exchange", args) == swapped
			assert _bin(sku, STORES[0])[0] == balance - 1
			assert not detail(source)["credits"][0]["remaining"]
			frappe.db.rollback()
			original = frappe.get_doc("Journal Entry", swapped["offset"])
			assert len(original.accounts) == 2 and all(row.party_type == "Customer" for row in original.accounts)
			assert [row.reference_name for row in original.accounts] == [swapped["credit"], swapped["replacement"]]
			_ledger(swapped["replacement"], 3900 + delta, 1500)
			if delta:
				assert swapped["payment"]["amount"] == abs(delta)
				assert swapped["payment"]["kind"] == ("Receive" if delta > 0 else "Pay")
			else:
				assert swapped["payment"] is None
			if delta == 600:
				_pass(14, "3900 credit, 4500 replacement, only 600 received")
		_pass(15, "equal exchange has no payment; negative exchange pays only the difference")

		base, _, req, _ = request([(margin, 1)], sku=margin)
		quote = pos_checks._raw(left, "quote", base)
		assert quote["total"] == 4500 and quote["before_discount"] == 5000
		terms = approved(left, ORIGIN, base)
		discounted = pos_checks._raw(left, "sale", terms)
		assert discounted["total"] - detail(discounted["sale"])["lines"][0]["cost"] == 2500
		_ledger(discounted["sale"], 4500, 2000)
		_pass(16, "10 percent, 4500 payable, 2000 COGS, 2500 margin")

		for sku, value, expected in ((trousers, 80.03, 10219.97), ("", 120.01, 10179.99)):
			base_fixed, _, _, _ = request([(trousers, 3), (blouse, 1)], kind="fixed", sku=sku, value=value)
			fixed = pos_checks._raw(left, "sale", approved(left, ORIGIN, base_fixed))
			assert fixed["total"] == expected and abs(sum(row["amount"] for row in fixed["items"]) - expected) < .00001, fixed
			card = detail(fixed["sale"])
			refunds = [action("returns.create", _fields(fixed["sale"], _select(card, trousers, qty)))["refund"]
				for qty in (1, 2)]
			refunds.append(action("returns.create", _fields(fixed["sale"], _select(card, blouse, 1)))["refund"])
			assert round(sum(refunds), 2) == expected, refunds
		_pass(17, "fixed item and basket discounts allocate exact kopecks across partial credits")

		status = _rpc(left, ORIGIN, "discounts.status", query={"key": terms["key"]})
		assert status["state"] == "Used" and status["request"] == req
		_pass(18, "cashier request, independent owner approval, single redemption")
		pos_checks._raw(left, "sale", {**terms, "discount": 50}, 400)
		pos_checks._raw(left, "quote", {**base, "items": [{"sku": margin, "qty": 1, "price": 1}]}, 400)
		_pass(19, "API rejects cashier price and discount inputs")

		cart, _, _, _ = request([(blouse, 1)])
		pos_checks._raw(left, "quote", {**cart, "items": [{"sku": blouse, "qty": 2}]}, 409)
		pos_checks._price(owner, blouse, 1999)
		pos_checks._raw(left, "quote", cart, 409)
		pos_checks._price(owner, blouse, 1900)
		campaign = {"company": COMPANY, "price_list": PRICE_LIST, "sku": season, "price": 3500,
			"start": nowdate(), "end": add_days(nowdate(), 1), "reason": "Учебная акция"}
		action("discounts.seasonal", campaign)
		assert pos_checks._raw(left, "quote", pos_checks._base([(season, 1)]))["total"] == 3500
		action("discounts.seasonal", campaign, 409)
		pos_checks._price(owner, season, 3975)
		assert pos_checks._raw(left, "quote", pos_checks._base([(season, 1)]))["total"] == 3500
		_pass(20, "approval rejects basket and price drift; seasonal precedence and overlap")

		assert pos_checks._raw(left, "sale", terms) == discounted
		pos_checks._raw(left, "sale", {**terms, "key": _key()}, 409)
		plain = sell([(margin, 1)])
		assert detail(plain)["total"] == 5000
		_pass(21, "original sale replay only; new logical sale returns to regular price")

		single = sell([(dress, 1)])
		outcomes = _parallel((owner, second), ORIGIN, (("returns.create", _fields(single)), ("returns.create", _fields(single))))
		assert sorted(code for code, _ in outcomes) == [200, 409] and len(_stored_credit(single)) == 1
		_pass(22, "concurrent credits cannot exceed original quantity")

		race_credit = _stored_credit(single)[0]["name"]
		summary = pos_checks._get(left, "closing_preview")
		counted = {row["name"]: row["expected"] for row in summary["payments"]}
		pay = _payout(race_credit, current)
		outcomes = _parallel((owner, left), ORIGIN, (("returns.pay", pay),
			("cashier.close_shift", {"shift": current, "counted": counted})))
		assert outcomes[1][0] == 200 and outcomes[0][0] in (200, 409), outcomes
		frappe.db.rollback()
		closing = frappe.db.get_value("POS Opening Entry", current, "pos_closing_entry")
		expected = frappe.db.get_value("POS Closing Entry Detail", {"parent": closing, "mode_of_payment": MODES[0]},
			"expected_amount")
		assert expected == counted[MODES[0]] - (3900 if outcomes[0][0] == 200 else 0)
		_pass(23, "closing captures posted payout or rejects payout in closed shift")

		pos_checks._raw(left, "open_shift", {"opening": 5000})
		replay_create = _fields(sell([(dress, 1)]))
		with owner.post(ORIGIN + "/api/method/retail_management.returns.create", json=replay_create,
			timeout=35, stream=True) as discarded:
			assert discarded.status_code == 200
		posted = action("returns.create", replay_create)
		replay_pay = _payout(posted["credit"])
		with owner.post(ORIGIN + "/api/method/retail_management.returns.pay", json=replay_pay,
			timeout=35, stream=True) as discarded:
			assert discarded.status_code == 200
		payment = action("returns.pay", replay_pay)
		Path(replay_path).write_text(json.dumps([replay_create, posted, replay_pay, payment], ensure_ascii=False))

		fault_sale = sell([(dress, 1)])
		fault = _fields(fault_sale)
		frappe.db.rollback()
		stock = _bin(dress, STORES[0])
		frappe.set_user(frappe.db.get_value("User", {"email": OWNER}, "name"))
		try:
			with patch.object(returns, "_remember", side_effect=RuntimeError("synthetic adjustment failure")):
				assert returns.create(**fault)["error"]["code"] == "operation_failed"
		finally:
			frappe.set_user("Administrator")
			frappe.local.response.pop("http_status_code", None)
		assert not _stored_credit(fault_sale) and _bin(dress, STORES[0]) == stock
		assert action("returns.create", fault)["refund"] == 3900
		_pass(25, "error after native submit rolls back stock and credit; retry works")

		for target in ("/retail-returns", "/api/resource/Sales%20Invoice/" + fault_sale,
			"/api/resource/Retail%20Discount%20Request/" + req,
			"/api/method/retail_management.returns_views.sale?sale=" + fault_sale,
			"/api/method/retail_management.returns_views.financial"):
			assert left.get(ORIGIN + target, timeout=20).status_code == 403, target
		assert left.post(ORIGIN + "/api/method/retail_management.discounts.decide",
			json={"request": req, "action": "cancel", "reason": "Обход"}, timeout=20).status_code == 403
		safe = _rpc(left, ORIGIN, "cashier.receipt", query={"sale": discounted["sale"]})
		assert "cost" not in json.dumps(safe) and "margin" not in safe and "retail_discount_request" not in safe
		_pass(26, "owner-only adjustments and financial reads; safe cashier receipt")
		pos_checks._cleanup_shift(left)
		pos_checks._cleanup_shift(other)


def verify_restart(replay_path):
	require_demo()
	create, credit, pay, payment = json.loads(Path(replay_path).read_text())
	with accounts() as passwords, _session() as owner:
		_cookie(owner, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		assert _rpc(owner, ORIGIN, "returns.create", create) == credit
		assert _rpc(owner, ORIGIN, "returns.pay", pay) == payment
		assert len(_stored_credit(create["sale"])) == 1
		assert frappe.db.count("Payment Entry", {"retail_return_invoice": credit["credit"], "docstatus": 1}) == 1
	_pass(24, "lost responses, repeated return and payout after process restart, one of each")
