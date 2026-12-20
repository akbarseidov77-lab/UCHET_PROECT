"""Preview and import historical store-day totals without inventory or accounting writes."""

import base64
import binascii
from datetime import datetime

import frappe
from frappe.utils import getdate

from retail_management import attendance, cashier, excel_files

COLUMNS = ("date", *attendance.FIELDS)
MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 1000


def _read(encoded):
	if not isinstance(encoded, str) or len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
		cashier._fail("file", "Выберите файл XLSX до 2 МБ.")
	try:
		raw = base64.b64decode(encoded, validate=True)
		if len(raw) > MAX_BYTES:
			cashier._fail("file", "Выберите файл XLSX до 2 МБ.")
		return excel_files.read(raw, ".xlsx")
	except (binascii.Error, excel_files.SpreadsheetError) as exc:
		cashier._fail(
			"file", str(exc) if isinstance(exc, excel_files.SpreadsheetError) else "Файл повреждён."
		)


@cashier._endpoint("POST")
def inspect(**fields):
	cashier._fields(fields, ("file", "store"))
	attendance.owner_store(fields["store"])
	book = _read(fields["file"])
	return {
		"sheets": [
			{
				"name": name,
				"headers": [str(value or "") for value, _ in rows[0]],
				"rows": sum(bool(row) for row in rows[1:]),
			}
			for name, rows in book.items()
			if rows and rows[0]
		]
	}


def _date(value):
	if isinstance(value, str):
		value = value.strip()
		try:
			value = datetime.strptime(value, "%d.%m.%Y").date().isoformat()
		except ValueError:
			pass
	day = attendance.parse_day(value)
	if day >= getdate():
		cashier._fail("date", "Импортируйте даты до сегодняшнего дня.")
	return day


def _count(value):
	if isinstance(value, str):
		value = value.strip()
	if value in (None, ""):
		return None
	if isinstance(value, float) and value.is_integer():
		return int(value)
	if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 7:
		return int(value)
	return value


def _parse(book, sheet, columns):
	rows = book.get(cashier._text(sheet, 31))
	if (
		not rows
		or not isinstance(columns, dict)
		or set(columns) != set(COLUMNS)
		or any(
			not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(rows[0])
			for i in columns.values()
		)
		or len(set(columns.values())) != len(COLUMNS)
	):
		cashier._fail("mapping", "Сопоставьте дату и три разных столбца с количеством людей.")
	entries = {}
	for line, cells in enumerate(rows[1:], 2):
		if not cells:
			continue
		try:
			values = {
				key: cells[index] if index < len(cells) else (None, None) for key, index in columns.items()
			}
			if any(kind == "f" or kind == "e" for _, kind in values.values()):
				cashier._fail("formula", "Замените формулы и ошибки значениями.")
			day = _date(values["date"][0])
			if day in entries:
				cashier._fail("duplicate", "В файле повторяется дата. Оставьте один итог на день.")
			counts = attendance.validate({key: _count(values[key][0]) for key in attendance.FIELDS})
			if counts == attendance.EMPTY:
				continue
			entries[day] = counts
			if len(entries) > MAX_ROWS:
				cashier._fail("size", "Импортируйте до 1 000 дней за раз.")
		except cashier.CashierError as exc:
			cashier._fail(exc.code, f"Строка {line}. {exc}")
	if not entries:
		cashier._fail("empty", "Файл не содержит значений для импорта.")
	return sorted(entries.items())


def _plan(fields, *, lock=False):
	store = attendance.owner_store(fields["store"], lock=lock)
	entries = _parse(_read(fields["file"]), fields["sheet"], fields["columns"])
	names = [attendance.day_name(store.name, day) for day, _ in entries]
	day = frappe.qb.DocType(attendance.DAY)
	query = frappe.qb.from_(day).select(day.name, day.counters).where(day.name.isin(names))
	current = {
		row.name: attendance.counts(row) for row in (query.for_update() if lock else query).run(as_dict=True)
	}
	plan = []
	for date, values in entries:
		name = attendance.day_name(store.name, date)
		state = "new" if name not in current else "identical" if current[name] == values else "conflict"
		plan.append({"date": str(date), "value": values, "state": state, "name": name})
	return store, plan


@cashier._endpoint("POST")
def preview(**fields):
	cashier._fields(fields, ("file", "store", "sheet", "columns"))
	store, plan = _plan(fields)
	return {"token": cashier._hash([store.name, [(row["date"], row["value"]) for row in plan]]), "rows": plan}


@cashier._endpoint("POST", retry=True)
def apply(**fields):
	cashier._fields(fields, ("file", "store", "sheet", "columns", "token"))
	# The store lock covers both absent dates and existing rows. All rows commit together.
	store, plan = _plan(fields, lock=True)
	payload = [(row["date"], row["value"]) for row in plan]
	token = cashier._hash([store.name, payload])
	if fields["token"] != token:
		cashier._fail(
			"preview", "Файл или сопоставление изменились. Повторите предварительный просмотр.", 409
		)
	if conflicts := [row["date"] for row in plan if row["state"] == "conflict"]:
		cashier._fail(
			"conflict", "Существующие итоги отличаются. Проверьте даты " + ", ".join(conflicts[:10]), 409
		)
	written = 0
	for row in plan:
		if row["state"] != "new":
			continue
		name = row["name"]
		attendance._record(
			name,
			store.name,
			row["date"],
			None,
			row["value"],
			None,
			action="import",
			reason="Импорт Excel",
			shift=None,
			event=cashier._hash([name, token]),
			fingerprint=token,
		)
		written += 1
	return {"inserted": written, "unchanged": len(plan) - written}
