"""HTTP checks for attendance on the isolated retail_demo site served on port 8322."""

import base64
import json
from contextlib import ExitStack
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import frappe
from frappe.utils import getdate

from retail_management import attendance, attendance_report, excel_files, finance_checks, pos_checks
from retail_management.acceptance import accounts
from retail_management.demo import COMPANY, require_demo
from retail_management.purchase_checks import _key, _parallel
from retail_management.staff_checks import _rpc

ORIGIN = "http://127.0.0.1:8322"
FIXTURE = Path("/tmp/stage153-attendance.json")


def run():
	require_demo()
	pos_checks.ORIGIN = ORIGIN
	with accounts() as passwords, ExitStack() as stack:
		owner, left, right, peer = pos_checks._sessions(stack, passwords)

		def api(client, method, **data):
			return _rpc(client, ORIGIN, method, **data)

		def context(client):
			return api(client, "attendance.context")

		def open_shift(client):
			return api(client, "cashier.open_shift", data={"opening": 0})["shift"]

		for client in (left, right):
			pos_checks._cleanup_shift(client)
		options = api(owner, "attendance_report.options", query={"company": COMPANY})
		store = next(store for store in options["stores"] if store["store_name"] == "Магазин №1")
		api(owner, "register.assign", data={"outlet": "Магазин №1"})
		pos_checks._cleanup_shift(owner)
		assert not context(left)["editable"]
		left_shift = open_shift(left)
		open_shift(right)
		other_shift = open_shift(owner)
		info = context(left)
		assert info["store"] == store["name"]
		existing = api(
			owner, "attendance.day_details", query={"store": info["store"], "date": info["date"], "page": 1}
		)
		if existing["value"] != attendance.EMPTY:
			api(
				owner,
				"attendance.correct",
				data={
					"store": info["store"],
					"date": info["date"],
					"revision": existing["revision"],
					"value": attendance.EMPTY,
					"reason": "Начало повторной проверки",
					"key": _key(),
				},
			)
			info = context(left)
		frappe.db.rollback()
		original = finance_checks.migration_snapshot()

		def change(value, *, info=info, key=None):
			return {
				"date": info["date"],
				"shift": info["shift"],
				"revision": info["revision"],
				"value": value,
				"key": key or _key(),
			}

		def save(client, data, code=200):
			return api(client, "attendance.save", data=data, code=code)

		save(left, change({"visitors": -1, "fittings": None, "buyers": None}), 400)
		save(left, change({"visitors": 1, "fittings": 2, "buyers": 0}), 400)
		payload = change({"visitors": 12, "fittings": 5, "buyers": 7})
		# A fresh run verifies the real first-writer race across the owner's and cashier's POS Profiles.
		owner_payload = {**payload, "shift": other_shift, "key": _key()}
		replies = _parallel(
			[left, owner], ORIGIN, [("attendance.save", payload), ("attendance.save", owner_payload)]
		)
		assert sorted(code for code, _ in replies) == [200, 409], replies
		winner, loser, winning_body = (
			(left, owner, payload) if replies[0][0] == 200 else (owner, left, owner_payload)
		)
		assert context(loser)["value"] == payload["value"] and not context(loser)["editable"]
		assert context(winner)["value"] == payload["value"]
		assert context(right)["store"] != info["store"]
		save(winner, {**winning_body, "value": {**payload["value"], "buyers": 6}}, 409)
		save(winner, winning_body)
		save(winner, {**winning_body, "key": _key()}, 409)
		detail = api(
			owner, "attendance.day_details", query={"store": info["store"], "date": info["date"], "page": 1}
		)
		assert detail["history"][0]["shift"] in (left_shift, other_shift)
		assert detail["history"][0]["action"] == "register"
		for method in ("attendance.day_details", "attendance_report.options", "attendance_import.inspect"):
			reply = left.get(ORIGIN + "/api/method/retail_management." + method, timeout=15)
			assert reply.status_code == 403
		assert left.get(ORIGIN + "/retail-attendance", timeout=15).status_code == 403
		pos_checks._cleanup_shift(winner)
		next_state = context(loser)
		assert next_state["editable"]
		save(loser, change({"visitors": 14, "fittings": 5, "buyers": 8}, info=next_state))
		print("PASS shared totals, one writer across profiles, handover, validation and rights", flush=True)

		info = context(loser)
		correction = {
			"store": info["store"],
			"date": info["date"],
			"revision": info["revision"],
			"value": {"visitors": 10, "fittings": 4, "buyers": 6},
			"reason": "Учебная сверка",
			"key": _key(),
		}
		result = api(owner, "attendance.correct", data=correction)
		assert result["history"][0]["reason"] == correction["reason"]
		assert result["history"][0]["before"]["visitors"] == 14
		assert result["history"][0]["action"] == "correction"

		first = getdate() - timedelta(days=500)
		frappe.db.rollback()
		while frappe.db.exists(
			attendance.DAY,
			{
				"store": info["store"],
				"day": ["between", [first - timedelta(days=3), first + timedelta(days=2)]],
			},
		):
			first -= timedelta(days=6)
		second = first + timedelta(days=1)
		third = first + timedelta(days=2)
		headers = ["Дата учёта", "Вошли", "Мерили", "Оплатили"]
		columns = dict(zip(("date", *attendance.FIELDS), range(4), strict=True))

		def upload(rows):
			return {
				"file": base64.b64encode(excel_files.workbook([("Учёт", headers, rows)])).decode(),
				"store": info["store"],
				"sheet": "Учёт",
				"columns": columns,
			}

		data = upload([[first, 0, 0, 0], [second, 8, None, 2]])
		sheets = api(owner, "attendance_import.inspect", data={"file": data["file"], "store": data["store"]})[
			"sheets"
		]
		assert sheets[0]["headers"] == headers
		plan = api(owner, "attendance_import.preview", data=data)
		assert {row["state"] for row in plan["rows"]} == {"new"}
		request = {**data, "token": plan["token"]}
		assert api(owner, "attendance_import.apply", data=request) == {"inserted": 2, "unchanged": 0}
		assert api(owner, "attendance_import.apply", data=request) == {"inserted": 0, "unchanged": 2}
		conflict = upload([[second, 9, 1, 2], [third, 3, 1, 1]])
		plan = api(owner, "attendance_import.preview", data=conflict)
		assert {row["state"] for row in plan["rows"]} == {"conflict", "new"}
		api(owner, "attendance_import.apply", data={**conflict, "token": plan["token"]}, code=409)
		assert all(
			value is None
			for value in api(
				owner, "attendance.day_details", query={"store": info["store"], "date": str(third), "page": 1}
			)["value"].values()
		)
		api(owner, "attendance_import.preview", data=upload([[second, 4, 1, 2], [second, 4, 1, 2]]), code=400)
		api(owner, "attendance_import.preview", data=upload([[third, 2, 1, 3]]), code=400)
		frappe.db.rollback()
		assert finance_checks.migration_snapshot() == original
		print(
			"PASS audit, import mapping, no repeated posting, conflicts and identical stock/financial hashes",
			flush=True,
		)

		params = {
			"company": COMPANY,
			"store": info["store"],
			"start": str(first),
			"end": str(third),
			"previous_start": "",
			"previous_end": "",
		}
		report = api(owner, "attendance_report.report", query=params)
		assert report["current"]["totals"]["visitors"] == 8
		assert report["current"]["totals"]["purchase_rate"] == 25
		assert report["current"]["totals"]["fitting_rate"] is None
		assert report["previous"]["totals"]["visitors"] is None
		assert [day["visitors"] for day in report["current"]["chart"]] == [0, 8, None]
		assert report["current"]["totals"]["coverage"] == {"visitors": 2, "fittings": 1, "buyers": 2}
		assert len(report["current"]["weekdays"]) == 7
		assert len(report["current"]["stores"]) == 1
		assert (
			len(api(owner, "attendance_report.report", query={**params, "store": ""})["current"]["stores"])
			>= 2
		)
		metrics = attendance_report.summarize(
			[
				{
					"visitors": 10,
					"fittings": 6,
					"buyers": 2,
					"revenue": Decimal(1700),
					"sales": Decimal(2000),
					"checks": 2,
					"sold_qty": 3,
				},
				{
					"visitors": None,
					"fittings": None,
					"buyers": 1,
					"revenue": Decimal(400),
					"sales": Decimal(400),
					"checks": 1,
					"sold_qty": 1,
				},
			]
		)
		assert metrics["revenue_per_visitor"] == 170 and metrics["average_check"] == 800
		assert metrics["purchase_rate"] == 20 and metrics["fitting_rate"] == 60 and metrics["sold_qty"] == 4
		pos_checks._cleanup_shift(loser)
		pos_checks._cleanup_shift(right)
		FIXTURE.write_text(
			json.dumps({"store": info["store"], "date": info["date"], "key": correction["key"]})
		)
		print("PASS comparisons, rates, incomplete counts and explicit zero", flush=True)


def restart():
	require_demo()
	pos_checks.ORIGIN = ORIGIN
	request = json.loads(FIXTURE.read_text())
	with accounts() as passwords, ExitStack() as stack:
		owner, left, _, _ = pos_checks._sessions(stack, passwords)
		value = _rpc(left, ORIGIN, "attendance.context")
		record = _rpc(
			owner,
			ORIGIN,
			"attendance.day_details",
			query={"store": request["store"], "date": request["date"], "page": 1},
		)
		assert value["value"] == record["value"] == {"visitors": 10, "fittings": 4, "buyers": 6}
		assert record["history"][0]["action"] == "correction"
		print("PASS persistence across new session and HTTP process restart")


def browser():
	"""Launch Chromium against real Frappe sessions with test-only workbook and credentials."""
	import subprocess

	from retail_management.demo import CASHIERS, OWNER
	from retail_management.staff_checks import _cookie, _session
	from retail_management.usability_checks import REPLAY

	require_demo()
	request = json.loads(FIXTURE.read_text())
	_, _, codes, _ = json.loads(REPLAY.read_text())
	with accounts() as passwords:

		def login(email, route, title):
			with _session() as client:
				_cookie(client, ORIGIN, email, passwords[email], route, title)
				return client.cookies.get("sid")

		day = getdate() - timedelta(days=20)
		while frappe.db.exists(attendance.DAY, {"store": request["store"], "day": day}):
			day -= timedelta(days=1)
		book = excel_files.workbook(
			[("Тест", ["Дата", "Посетители", "Примерки", "Покупатели"], [[day, 0, 0, 0]])]
		)
		data = {
			"owner": login(OWNER, "retail-owner", "Управление магазином"),
			"cashier": login(CASHIERS[0], "retail-cashier", "Рабочее место кассира"),
			"sku": codes[0]["code"],
			"store": request["store"],
			"book": base64.b64encode(book).decode(),
		}
		script = Path(__file__).resolve().parents[3] / "ops/retail/check-attendance.cjs"
		subprocess.run(["node", str(script)], input=json.dumps(data), text=True, check=True)
