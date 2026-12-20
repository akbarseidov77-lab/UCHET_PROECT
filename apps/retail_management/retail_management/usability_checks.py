"""Run only on an isolated retail_demo site served on port 8322."""
import json
from contextlib import ExitStack
from pathlib import Path

import frappe

from retail_management import pos_checks as pos
from retail_management.acceptance import accounts, approved
from retail_management.checks import STORES, account_net
from retail_management.demo import COMPANY, MODES, require_demo
from retail_management.purchase_checks import _bin, _key, _parallel, _variants
from retail_management.register import TRANSFER
from retail_management.staff_checks import _rpc
from retail_management.store_model import STORE

ORIGIN = "http://127.0.0.1:8322"
REPLAY = Path("/tmp/stage152-replay.json")


def run():
	require_demo()
	pos.ORIGIN = ORIGIN
	with accounts() as passwords, ExitStack() as stack:
		owner, left, right, peer = pos._sessions(stack, passwords)
		for client in (left, right):
			pos._cleanup_shift(client)
		outlet = frappe.db.get_value(STORE, {"warehouse": STORES[0]}, "pos_template")
		_rpc(owner, ORIGIN, "register.assign", {"outlet": outlet})
		pos._cleanup_shift(owner)
		settings = _rpc(owner, ORIGIN, "register.options")
		bank = next((a["name"] for a in settings["accounts"] if a["company"] == COMPANY), None)
		if not bank:
			parent = frappe.db.get_value("Account", {"company": COMPANY, "root_type": "Asset", "is_group": 1})
			bank = frappe.get_doc({"doctype": "Account", "account_name": "Учебный банк " + _key()[:6],
				"company": COMPANY, "parent_account": parent, "account_type": "Bank"}).insert().name
			frappe.db.commit()
		config = {"company": COMPANY, "limit": 10, "account": bank}
		_rpc(owner, ORIGIN, "register.configure", config)
		assert left.get(ORIGIN + "/api/method/retail_management.register.options").status_code == 403
		model, skus = _variants(owner, ORIGIN, "Платье Лето " + _key()[:5], ("42", "44", "46", "48"))
		for sku, price in zip(skus, (1600, 1600, 1800, 1200), strict=True):
			pos._price(owner, sku, price)
			pos._provision(sku, 15, rate=800)
		data = {"company": COMPANY, "selection": {"scope": "selected", "value": "", "skus": skus}}
		plan = _rpc(owner, ORIGIN, "barcodes.plan", data)
		codes = _rpc(owner, ORIGIN, "barcodes.generate", {**data, "key": _key(), "token": plan["token"]})
		first = skus[0]
		barcode = next(r["code"] for r in codes["rows"] if r["sku"] == first)
		assert pos._get(left, "lookup", query=barcode)["sku"] == first
		shift = pos._raw(left, "open_shift", {"opening": 5000})["shift"]
		prices = [{"sku": first, "price": 1300, "reason": "Согласовано по телефону"}]
		body = {**pos._base([(first, 2), (skus[1], 1)]), "prices": prices}
		pos._raw(left, "quote", body, 409)
		_rpc(owner, ORIGIN, "register.configure", {**config, "limit": 100, "account": ""})
		pos._raw(left, "quote", {**body, "prices": [{**prices[0], "price": -1}]}, 400)
		signed = approved(left, ORIGIN, body)
		pos._raw(left, "sale", {**signed, "prices": [{**prices[0], "price": 1200}]}, 409)
		sale = pos._raw(left, "sale", signed)
		assert sale["total"] == 4200 and pos._get(left, "lookup", query=barcode)["price"] == 1600
		frappe.db.rollback()
		invoice = frappe.get_doc("Sales Invoice", sale["sale"])
		assert account_net(invoice.name, invoice.items[0].expense_account) == 2400
		assert -account_net(invoice.name, invoice.items[0].income_account) == 4200
		assert _rpc(owner, ORIGIN, "register.changes", query={"page": 1})[0]["changes"][0]["qty"] == 2
		print("PASS manual price, permissions, audit, GL margin 1800", flush=True)
		for text in (invoice.name, barcode, "Лето", first):
			found = _rpc(left, ORIGIN, "adjustments.find", query={"text": text, "date": str(invoice.posting_date), "page": 1})
			assert any(r["name"] == invoice.name for r in found["rows"])
		pos._raw(right, "open_shift", {"opening": 0})
		_rpc(right, ORIGIN, "adjustments.lines", query={"sale": invoice.name}, code=403)
		pos._cleanup_shift(right)

		def prepare(name, qty=1, condition="resell", replacement=None, mode=MODES[0]):
			rows = _rpc(left, ORIGIN, "adjustments.lines", query={"sale": name})["rows"]
			row = next(r for r in rows if r["sku"] == first)
			fields = {"sale": name, "shift": shift, "items": [{"row": row["row"], "qty": qty, "condition": condition}],
				"reason": "Не подошёл размер", "replacement": [{"sku": replacement, "qty": 1}] if replacement else []}
			result = _rpc(left, ORIGIN, "adjustments.preview", fields)
			assert set(result) == {"total", "delta", "refund"}
			return {**fields, "mode": mode, "payment_reason": "", "reference": _key(),
				"key": _key(), "confirmed_delta": result["delta"]}

		request = prepare(invoice.name, condition="defect")
		assert request["confirmed_delta"] == -1300
		method = "adjustments.submit"
		result = _rpc(left, ORIGIN, method, request)
		assert _rpc(left, ORIGIN, method, request) == result and "cost" not in json.dumps(result)
		frappe.db.rollback()
		credit = frappe.get_doc("Sales Invoice", result["credit"])
		assert credit.owner == invoice.owner and credit.items[0].warehouse != STORES[0]
		assert _bin(first, credit.items[0].warehouse) == (1, 800)
		assert _bin(first, STORES[0]) == (13, 10400)
		decision = {"sale": invoice.name, "credit": credit.name, "row": credit.items[0].name,
			"action": "release", "key": _key()}
		movement = _rpc(owner, ORIGIN, "returns.disposition", decision)
		assert _rpc(owner, ORIGIN, "returns.disposition", decision) == movement
		_rpc(owner, ORIGIN, "returns.disposition", {**decision, "key": _key(), "action": "issue"}, code=409)
		assert _bin(first, STORES[0]) == (14, 11200)
		request = prepare(invoice.name)
		replies = _parallel([left, peer], ORIGIN, [(method, request), (method, {**request, "key": _key()})])
		assert sorted(status for status, _ in replies) == [200, 409]
		assert _bin(first, STORES[0]) == (15, 12000)
		print("PASS partial return, FIFO, quarantine, cross-store refusal, last-unit race", flush=True)
		for mode, target, delta in zip((*MODES, TRANSFER), [skus[1], skus[2], skus[3], None],
			[0, 200, -400, -1600], strict=True):
			name = _rpc(left, ORIGIN, "cashier.sale", pos._base([(first, 1)], mode))["sale"]
			request = prepare(name, replacement=target, mode=mode)
			assert request["confirmed_delta"] == delta
			result = _rpc(left, ORIGIN, method, request)
			assert _rpc(left, ORIGIN, method, request) == result
			_rpc(left, ORIGIN, method, {**request, "key": _key()}, code=409)
			assert bool(result["payment"]) == bool(delta)
			assert bool(result.get("replacement")) == bool(target)
		REPLAY.write_text(json.dumps([request, result, codes["rows"], model]))
		unfit = _rpc(left, ORIGIN, "cashier.sale", pos._base([(first, 1)]))["sale"]
		refund = _rpc(left, ORIGIN, method, prepare(unfit, condition="damaged"))
		frappe.db.rollback()
		row = frappe.get_doc("Sales Invoice", refund["credit"]).items[0]
		issue = _rpc(owner, ORIGIN, "returns.disposition", {"sale": unfit, "credit": refund["credit"],
			"row": row.name, "action": "issue", "key": _key()})
		assert _bin(first, row.warehouse) == (0, 0)
		doc = frappe.get_doc("Stock Entry", issue["movement"])
		assert account_net(doc.name, doc.items[0].expense_account) == 800
		print("PASS explicit owner release and write-off", flush=True)
		assert pos._get(left, "closing_preview")["total"] == 6200
		pos._cleanup_shift(left)
		pos._raw(owner, "open_shift", {"opening": 0})
		own = _rpc(owner, ORIGIN, "cashier.sale", pos._base([(first, 1)]))
		frappe.db.rollback()
		assert frappe.db.get_value("Sales Invoice", own["sale"], "owner") != invoice.owner
		pos._cleanup_shift(owner)
		assert _rpc(owner, ORIGIN, "register.options")["companies"]
		print("PASS four tenders, three exchange deltas, full refund, shift, owner sale", flush=True)


def restart():
	require_demo()
	pos.ORIGIN = ORIGIN
	request, expected, _, _ = json.loads(REPLAY.read_text())
	with accounts() as passwords, ExitStack() as stack:
		_, left, _, _ = pos._sessions(stack, passwords)
		assert _rpc(left, ORIGIN, "adjustments.submit", request) == expected
		assert frappe.db.count("Payment Entry", {"retail_return_invoice": expected["credit"], "docstatus": 1}) == 1
		print("PASS persistent replay after close and restart")


def browser():
	"""Give the local Chromium test transient sessions via stdin only."""
	import subprocess

	from retail_management.catalog_checks import _photo
	from retail_management.demo import CASHIERS, OWNER
	from retail_management.staff_checks import _cookie, _session

	require_demo()
	_, _, codes, model = json.loads(REPLAY.read_text())
	with accounts() as passwords:
		def login(email, route, title):
			with _session() as client:
				_cookie(client, ORIGIN, email, passwords[email], route, title)
				return client.cookies.get("sid")

		data = {"owner": login(OWNER, "retail-owner", "Управление магазином"),
			"cashier": login(CASHIERS[0], "retail-cashier", "Рабочее место кассира"),
			"photos": [_photo("navy"), _photo("maroon")], "codes": codes, "model": model}
		script = Path(__file__).resolve().parents[3] / "ops/retail/check-usability.cjs"
		subprocess.run(["node", str(script)], input=json.dumps(data), text=True, check=True)
