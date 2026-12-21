"""Adapter contract for the authoritative archive on this installation."""

import json
import re

import frappe

from retail_management.cashier import _fail

DOCTYPE = "Retail Historical Sale"
EVENT = "Retail Historical Event"


def mode():
	return frappe.conf.get("retail_history_archive") or ""


def _backend():
	name = mode()
	if not name:
		_fail("archive_unconfigured", "Администратор сначала должен подключить и сверить исторический архив.", 409)
	if name == "local":
		return None
	if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+", name):
		_fail("archive_configuration", "Проверьте настройку адаптера архива.", 409)
	backend = frappe.get_module(name)
	if any(not callable(getattr(backend, method, None)) for method in ("contains", "write", "rows")):
		_fail("archive_configuration", "Адаптер архива не реализует необходимый интерфейс.", 409)
	return backend


def verify_reference(company, store, ref):
	if backend := _backend():
		if backend.contains(company, store, ref):
			_fail("previous_sale", "Этот первичный документ уже входит в архив.", 409)


def write(operation, value, action):
	if value["mode"] == "archive" and (backend := _backend()):
		backend.write(operation, value, action)


def rows(company, start, end):
	if not mode():
		return []
	if backend := _backend():
		return backend.rows(company, start, end)
	records = frappe.get_all(DOCTYPE, filters={"company": company, "mode": "archive", "state": "Saved",
		"posting_date": ["between", [start, end]]}, fields=["name", "owner", "payload"])
	return [{**json.loads(row.payload), "name": row.name, "owner": row.owner} for row in records]
