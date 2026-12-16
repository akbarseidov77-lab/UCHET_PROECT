"""Repeatable acceptance against a disposable Compose installation."""

import hashlib
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

import frappe
import requests
from retail_management.demo import require_demo

SITE = os.environ["RETAIL_SITE"]
CA = os.environ.get("RETAIL_ACCEPTANCE_CA", "/run/retail/ca.pem")
OUT = Path(os.environ.get("RETAIL_EVIDENCE_DIR", "/backups"))


def suite(part):
	from retail_management import (
		catalog_checks,
		checks,
		dashboard_checks,
		excel_checks,
		finance_checks,
		inventory_checks,
		label_checks,
		pos_checks,
		purchase_checks,
		return_checks,
		staff_checks,
		store_checks,
	)

	original = requests.Session.request
	url = f"https://{SITE}:8443"

	def request(session, method, address, **kwargs):
		# Existing stage tests use their own development ports. Execute the
		# identical requests through this installation's TLS reverse proxy.
		if address.startswith("http://127.0.0.1:"):
			address = url + "/" + address.split("/", 3)[-1]
		kwargs.setdefault("verify", CA)
		return original(session, method, address, **kwargs)

	cases = {
		"fifo": checks.run,
		"staff": staff_checks.run,
		"stores": store_checks.run,
		"catalog": catalog_checks.run,
		"purchases": purchase_checks.run,
		"inventory": inventory_checks.run,
		"labels": lambda: label_checks.run(str(OUT / "label-proofs")),
		"pos": lambda: pos_checks.run("/tmp/stage10-release-pos-replay.json"),
		"pos-restart": lambda: pos_checks.restart("/tmp/stage10-release-pos-replay.json"),
		"returns": lambda: return_checks.run(str(OUT / "return-replay.json")),
		"finance": finance_checks.run,
		"delivery": finance_checks.late_capitalization,
		"dashboard": dashboard_checks.run,
		"excel": excel_checks.run,
		"excel-conflicts": excel_checks.conflicts,
		"excel-permissions": excel_checks.permissions,
		"excel-parsing": excel_checks.parsing,
		"json": json_contract,
	}
	with patch.object(requests.Session, "request", request):
		result = cases[part]()
		if part == "fifo":
			assert result["fifo_sale"] == [0, 7400, 3200, 4200]
			assert result["fifo_return"] == [1, 3900, 1500, 1700, 2400]
			assert result["transfer_balances"] == [1, 3]
	print("PASS release", part, flush=True)


def json_contract():
	import meteorjson
	from frappe.utils.data import orjson_dumps
	from frappe.utils.response import json_handler

	assert find_spec("orjson") is None
	assert meteorjson.__version__ == "3.13.0"
	payload = {"date": date(2026, 1, 2), "time": datetime(2026, 1, 2, 3, 4, 5),
		"money": Decimal("3900.75"), "code": "0001234567890", "name": "Пальто", 42: True}
	encoded = orjson_dumps(payload, default=json_handler)
	assert isinstance(encoded, str) and "Пальто" in encoded
	assert frappe.parse_json(encoded) == {
		"date": "2026-01-02", "time": "2026-01-02 03:04:05", "money": 3900.75,
		"code": "0001234567890", "name": "Пальто", "42": True,
	}
	buf = meteorjson.dumps(payload["name"])
	assert isinstance(buf, bytes) and meteorjson.loads(memoryview(buf)) == payload["name"]
	try:
		meteorjson.loads(b'{"value":}')
	except meteorjson.JSONDecodeError:
		pass
	else:
		raise AssertionError("Malformed JSON was accepted")


def digest(rows):
	return hashlib.sha256(frappe.as_json(rows, indent=None).encode()).hexdigest()


def snapshot():
	from retail_management import finance
	from retail_management.demo import COMPANY
	from retail_management.excel_schema import CODE, JOB

	captured = {}
	checks = {
		"User": "name,email,enabled,language",
		"Has Role": "parenttype,parent,parentfield,role",
		"User Permission": "name,user,allow,for_value",
		"Item": "name,item_name,image,item_group,variant_of,valuation_method",
		"Item Barcode": "name,parent,barcode,barcode_type",
		"Purchase Receipt": "name,company,posting_date,grand_total,docstatus",
		"Purchase Invoice": "name,company,posting_date,grand_total,docstatus",
		"Sales Invoice": "name,company,posting_date,grand_total,is_return,return_against,docstatus",
		"Payment Entry": "name,company,posting_date,paid_amount,received_amount,docstatus",
		"Bin": "name,item_code,warehouse,actual_qty,stock_value",
		"GL Entry": "name,account,debit,credit,is_cancelled",
		"Stock Ledger Entry": "name,warehouse,item_code,actual_qty,stock_value_difference,stock_queue,is_cancelled",
		"Payment Ledger Entry": "name,account,amount,voucher_no,delinked",
		CODE: "name,company,kind,source_code,target,job",
		JOB: "name,company,file_hash,semantic_hash,status,source_file,report_file,result",
	}
	for dt, fields in checks.items():
		# Migration can recreate Workspace role rows with new child identifiers.
		order = fields if dt == "Has Role" else "name"
		rows = frappe.get_all(dt, fields=fields.split(","), order_by=order)
		captured[dt] = {"count": len(rows), "sha256": digest(rows)}
	paths = []
	for file in frappe.get_all("File", filters={"file_url": ["like", "%/files/%"]}, fields=["name", "file_url"]):
		path = Path(SITE, "private" if file.file_url.startswith("/private/") else "public",
			"files", file.file_url.rsplit("/", 1)[-1])
		if path.is_file():
			paths.append((file.name, hashlib.sha256(path.read_bytes()).hexdigest()))
	captured["files"] = {"count": len(paths), "sha256": digest(sorted(paths))}
	day = finance.today()
	captured["finance"] = digest(finance.calculate(COMPANY, day.replace(month=1, day=1), day)["totals"])
	print(json.dumps(captured, ensure_ascii=False))


if __name__ == "__main__":
	frappe.init(SITE)
	frappe.connect()
	require_demo()
	try:
		if sys.argv[1] == "snapshot":
			snapshot()
		else:
			suite(sys.argv[1])
	finally:
		frappe.destroy()
