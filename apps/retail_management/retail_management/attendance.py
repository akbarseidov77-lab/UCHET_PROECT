"""Daily shared attendance counters and their append-only change history."""

import json
import re
from datetime import date

import frappe
from frappe.query_builder import Order
from frappe.utils import getdate

from retail_management import cashier, staff
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.store_model import STORE

DAY = "Retail Attendance Day"
EVENT = "Retail Attendance Event"
FIELDS = ("visitors", "fittings", "buyers")
EMPTY = dict.fromkeys(FIELDS)
MAX_PEOPLE = 1_000_000


def parse_day(value):
	try:
		result = date.fromisoformat(value)
		if result.isoformat() == value:
			return result
	except (TypeError, ValueError):
		pass
	cashier._fail("date", "Укажите дату в формате ГГГГ-ММ-ДД.")


def validate(values):
	if not isinstance(values, dict) or set(values) != set(FIELDS):
		cashier._fail("counts", "Проверьте три показателя посещаемости.")
	for count in values.values():
		if count is not None and (
			not isinstance(count, int) or isinstance(count, bool) or not 0 <= count <= MAX_PEOPLE
		):
			cashier._fail("counts", "Укажите целое число от 0 до 1 000 000 или оставьте поле пустым.")
	visitors = values["visitors"]
	if visitors is not None:
		for key, label in (("fittings", "примеривших"), ("buyers", "покупателей")):
			if values[key] is not None and values[key] > visitors:
				cashier._fail("inconsistent", f"Число {label} превышает число посетителей.")
	return {field: values[field] for field in FIELDS}


def owner_companies():
	if CASHIER_ROLE in frappe.get_roles():
		cashier._fail("forbidden", "Раздел доступен владельцу.", 403)
	return staff._companies()


def owner_store(name, *, lock=False):
	companies = owner_companies()
	store = frappe.db.get_value(
		STORE, cashier._text(name), ["name", "company", "store_name"], as_dict=True, for_update=lock
	)
	if not store or store.company not in companies:
		cashier._fail("store", "Торговая точка недоступна.", 403)
	return store


def day_name(store, day):
	return cashier._hash([store, str(day)])


def get_day(name, *, lock=False):
	return frappe.db.get_value(
		DAY, name, ["counters", "revision", "writer_shift"], as_dict=True, for_update=lock
	)


def counts(row):
	return json.loads(row.counters) if row else EMPTY.copy()


def _register(*, lock=False):
	profile = cashier._scope(lock=lock)
	store = frappe.db.get_value(
		STORE, {"warehouse": profile.warehouse, "company": profile.company}, "name", for_update=lock
	)
	if not store:
		cashier._fail("store", "Для подсчёта зарегистрируйте торговую точку.", 409)
	shift = cashier._shift(profile, must_exist=False, lock=lock)
	if shift and getdate(shift.period_start_date) != getdate():
		shift = None
	return store, shift


def _open_writer(row, *, lock=False):
	if not row or not row.writer_shift:
		return None
	return frappe.db.get_value(
		"POS Opening Entry",
		{"name": row.writer_shift, "docstatus": 1, "status": "Open"},
		"name",
		for_update=lock,
	)


def _context(store, day, row, shift):
	writer = _open_writer(row)
	own_shift = shift.name if shift else None
	return {
		"date": str(day),
		"value": counts(row),
		"revision": row.revision if row else 0,
		"shift": own_shift,
		"store": store,
		"editable": bool(own_shift and (not writer or writer == own_shift)),
		"reason": "Откройте свою смену за сегодня."
		if not own_shift
		else "Подсчёт ведётся в другой смене. У вас общий итог точки."
		if writer and writer != own_shift
		else "",
	}


def _insert(doctype, name, **fields):
	doc = frappe.get_doc({"doctype": doctype, "name": name, **fields})
	doc.flags.name_set = True
	doc.insert(ignore_permissions=True)


def _record(name, store, day, row, value, writer, *, action, reason, shift, event, fingerprint):
	previous = counts(row)
	revision = (row.revision if row else 0) + 1
	state = {"counters": json.dumps(value), "writer_shift": writer, "revision": revision}
	if row:
		frappe.db.set_value(DAY, name, state)
	else:
		_insert(DAY, name, store=store, day=day, **state)
	_insert(
		EVENT,
		event,
		attendance=name,
		shift=shift,
		action=action,
		reason=reason,
		before_state=json.dumps(previous),
		after_state=json.dumps(value),
		fingerprint=fingerprint,
	)


def _event(name, key, fields):
	if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,80}", key):
		cashier._fail("key", "Проверьте ключ сохранения.")
	return cashier._hash([name, frappe.session.user, key]), cashier._hash(fields)


def _already(event, fingerprint):
	prior = frappe.db.get_value(EVENT, event, "fingerprint", for_update=True)
	if prior and prior != fingerprint:
		cashier._fail("key_conflict", "Этот запрос уже использован для других значений.", 409)
	return bool(prior)


def _check_revision(row, revision):
	if (
		not isinstance(revision, int)
		or isinstance(revision, bool)
		or revision != (row.revision if row else 0)
	):
		cashier._fail("stale", "Итог изменился. Обновите данные и повторите ввод.", 409)


@cashier._endpoint("GET")
def context(**fields):
	cashier._fields(fields)
	store, shift = _register()
	day = getdate()
	return _context(store, day, get_day(day_name(store, day)), shift)


@cashier._endpoint("POST", retry=True)
def save(**fields):
	cashier._fields(fields, ("date", "shift", "revision", "value", "key"))
	store, shift = _register(lock=True)
	day = parse_day(fields["date"])
	name = day_name(store, day)
	row = get_day(name, lock=True)
	event, fingerprint = _event(name, fields["key"], fields)
	if not _already(event, fingerprint):
		if not shift or fields["shift"] != shift.name or day != getdate():
			cashier._fail("shift", "Для записи откройте свою смену за сегодня.", 409)
		writer = _open_writer(row, lock=True)
		if writer and writer != shift.name:
			cashier._fail("writer", "Подсчёт ведёт другой сотрудник. Используйте один общий счётчик.", 409)
		_check_revision(row, fields["revision"])
		value = validate(fields["value"])
		if value != counts(row):
			_record(
				name,
				store,
				day,
				row,
				value,
				shift.name,
				action="register",
				reason=None,
				shift=shift.name,
				event=event,
				fingerprint=fingerprint,
			)
	# The current snapshot may already include a later correction. Never resurrect an old value.
	today = getdate()
	return _context(store, today, get_day(day_name(store, today), lock=True), shift)


def _owner_payload(store, day, page):
	name = day_name(store, day)
	row = get_day(name)
	log = frappe.qb.DocType(EVENT)
	result = (
		frappe.qb.from_(log)
		.select(log.creation, log.owner, log.shift, log.action, log.reason, log.before_state, log.after_state)
		.where(log.attendance == name)
		.orderby(log.creation, log.name, order=Order.desc)
		.offset((page - 1) * 30)
		.limit(31)
		.run(as_dict=True)
	)
	for entry in result:
		entry.before = json.loads(entry.pop("before_state"))
		entry.after = json.loads(entry.pop("after_state"))
	return {
		"date": str(day),
		"value": counts(row),
		"revision": row.revision if row else 0,
		"history": result[:30],
		"next": len(result) > 30,
	}


@cashier._endpoint("GET")
def day_details(**fields):
	from retail_management.pos import _page

	cashier._fields(fields, ("store", "date", "page"))
	store = owner_store(fields["store"])
	return _owner_payload(store.name, parse_day(fields["date"]), _page(fields["page"]))


@cashier._endpoint("POST", retry=True)
def correct(**fields):
	cashier._fields(fields, ("store", "date", "revision", "value", "reason", "key"))
	store = owner_store(fields["store"], lock=True)
	day = parse_day(fields["date"])
	if day > getdate():
		cashier._fail("date", "Дата учёта ещё не наступила.")
	reason = cashier._text(fields["reason"], 400)
	name = day_name(store.name, day)
	row = get_day(name, lock=True)
	event, fingerprint = _event(name, fields["key"], fields)
	if not _already(event, fingerprint):
		_check_revision(row, fields["revision"])
		value = validate(fields["value"])
		if value != counts(row):
			_record(
				name,
				store.name,
				day,
				row,
				value,
				row.writer_shift if row else None,
				action="correction",
				reason=reason,
				shift=None,
				event=event,
				fingerprint=fingerprint,
			)
	return _owner_payload(store.name, day, 1)
