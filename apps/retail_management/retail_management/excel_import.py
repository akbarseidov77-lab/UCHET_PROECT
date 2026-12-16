"""Authenticated spreadsheet jobs, review and atomic execution."""

import base64
import binascii
import hashlib
import json
from pathlib import PurePosixPath
from time import perf_counter
from zoneinfo import ZoneInfo

import frappe
from frappe.utils import get_system_timezone

from retail_management import catalog, excel_files, excel_plan, excel_posting, purchase_access
from retail_management.cashier import (
	CashierError,
	_endpoint,
	_fail,
	_fields,
	_hash,
	_posting_permissions,
	_text,
)
from retail_management.excel_schema import JOB, ROLE
from retail_management.store_model import STORE

INLINE_ROWS = 80
PAGE = 40
NEW = "Загружен"
READY = "Готов к проведению"
REJECTED = "Отклонён"
QUEUED = "В очереди / выполняется"
DONE = "Завершён"
FAILED = "Ошибка"


def companies():
	return purchase_access.companies(ROLE, "Импорт и экспорт доступны владельцу и уполномоченному сотруднику.")


def company(value):
	return purchase_access.company(value, role=ROLE, denied="Нет доступа к переносу данных.")


def _json(value):
	return frappe.as_json(value, indent=None)


def _job(name, *, lock=False):
	allowed = companies()
	name = _text(name)
	row = frappe.db.get_value(JOB, name, ["company", "name"], as_dict=True, for_update=lock)
	if not row or row.company not in allowed:
		_fail("forbidden", "Задание недоступно.", 403)
	return frappe.get_doc(JOB, name, for_update=lock)


def _private_file(job, filename, raw):
	with _posting_permissions():
		file = frappe.get_doc({"doctype": "File", "file_name": filename, "is_private": 1,
			"attached_to_doctype": JOB, "attached_to_name": job, "content": raw,
		}).insert()
	if not file.file_url or not file.file_url.startswith("/private/files/"):
		_fail("storage", "Проверьте локальное закрытое хранилище.", 409)
	return file.name


def _get_file(job, name):
	if not name:
		_fail("missing_file", "Файл ещё недоступен.", 404)
	file = frappe.get_doc("File", name)
	if (not file.is_private or file.attached_to_doctype != JOB or file.attached_to_name != job.name
		or not file.file_url.startswith("/private/files/")):
		_fail("forbidden", "Файл недоступен.", 403)
	with _posting_permissions():
		return file.get_content(encodings=[])


def download(filename, content, content_type=excel_files.MEDIA):
	frappe.local.response.update(type="download", filename=filename, filecontent=content, content_type=content_type)


def _read(raw, filename):
	try:
		return excel_files.read(raw, PurePosixPath(filename).suffix.lower())
	except excel_files.SpreadsheetError as exc:
		_fail("spreadsheet", str(exc))


def _book(job):
	raw = _get_file(job, job.source_file)
	if isinstance(raw, str):
		raw = raw.encode()
	if hashlib.sha256(raw).hexdigest() != job.file_hash:
		_fail("source_changed", "Исходный файл изменился. Загрузите файл заново.", 409)
	return _read(raw, job.filename)


def _checked(job, config):
	book = _book(job)
	config = excel_plan.config_for(config, book)
	rows, issues, fingerprint = excel_plan.normalize(book, config)
	return rows, issues, fingerprint, config


def _find_complete(company_name, fingerprint, *, lock=False):
	return frappe.db.get_value(JOB, {"company": company_name, "semantic_hash": fingerprint, "status": DONE},
		"name", for_update=lock)


def _rows_report(plan, summary, job):
	meta_rows = [(key, summary.get(key)) for key in ("rows", "sku", "new_categories", "new_models",
		"new_variants", "matched", "suppliers", "barcodes", "qty", "cost", "retail", "unpriced_qty")]
	meta_labels = ["Строки", "Уникальные артикулы", "Новые категории", "Новые модели", "Новые варианты",
		"Существующие товары", "Поставщики", "Новые штрихкоды", "Количество", "Учётная стоимость",
		"Розничная оценка", "Вещей без цены"]
	issues = plan["issues"]
	events = plan["events"]
	return excel_files.workbook([
		("Сводка", ["Показатель", "Значение"], [("Задание", job.name), ("Файл", job.filename),
			("Организация", job.company), *[(label, value) for label, (_, value) in zip(meta_labels, meta_rows, strict=True)]]),
		("Точки", ["Точка", "Количество", "Учётная стоимость", "Розничная оценка", "Вещей без цены"], (
			(row["store"], row["qty"], row["cost"], row["retail"], row["unpriced_qty"]) for row in summary["stores"])),
		("Проверка", ["Лист", "Строка", "Столбец", "Значение", "Уровень", "Сообщение", "Как исправить"], (
			tuple(row[k] for k in ("sheet", "row", "column", "value", "level", "message", "fix")) for row in issues)),
		("Предпросмотр", ["Лист", "Строка", "Действие", "Цель", "Точка", "Количество", "Учётная стоимость единицы",
			"Розничная цена", "Штрихкоды", "Исходные значения"], (
			(row["sheet"], row["row"], row["action"], row["target"], row["store"], row["qty"],
				float(row["cost"]) if row["cost"] else None, float(row["price"]) if row["price"] else None,
				row["codes"], _json(row["original"])) for row in events)),
	])


def _save_preview(job, plan, config, fingerprint, duplicate):
	summary = plan["summary"]
	errors = sum(row["level"] == "Ошибка" for row in plan["issues"])
	preview = {"summary": summary, "errors": errors,
		"warnings": sum(row["level"] == "Предупреждение" for row in plan["issues"]),
		"issues": plan["issues"][:100], "rows": plan["events"][:100], "duplicate_of": duplicate}
	status = READY if not errors or duplicate else REJECTED
	hash_value = _hash([fingerprint, plan["state"], _json(config), job.file_hash])
	report = _private_file(job.name, f"{job.name}-проверка.xlsx", _rows_report(plan, summary, job))
	frappe.db.set_value(JOB, job.name, {
		"status": status, "config": _json(config), "semantic_hash": fingerprint, "preview_hash": hash_value,
		"preview": _json(preview), "report_file": report, "result": "",
	})
	return {"job": job.name, "status": status, "token": hash_value, **preview}


@_endpoint("GET", sensitive=True)
def options(**fields):
	_fields(fields, ("company",))
	available = companies()
	name = company(fields["company"]) if fields["company"] else available[0]
	return {"company": name, "companies": available, "stores": frappe.get_all(STORE, filters={"company": name},
		fields=["name", "store_name", "active"], order_by="store_name"), "price_lists": catalog._lists(name),
		"today": str(frappe.utils.getdate()), "schema": {
			key: {"label": label, "fields": value} for key, (label, value) in excel_files.SCHEMA.items()}}


@_endpoint("GET", sensitive=True)
def template(**fields):
	_fields(fields, ("company", "example"))
	company(fields["company"])
	if fields["example"] not in ("0", "1"):
		_fail("invalid_template", "Укажите тип шаблона.")
	example = fields["example"] == "1"
	download("retail-example.xlsx" if example else "retail-template.xlsx", excel_files.template(example))


@_endpoint("POST", sensitive=True)
def upload(**fields):
	_fields(fields, ("company", "filename", "content"))
	name = company(fields["company"])
	filename = _text(fields["filename"], 110)
	if re_unsafe_filename(filename):
		_fail("spreadsheet", "Проверьте имя исходного файла.")
	content = fields["content"]
	if not isinstance(content, str) or len(content) > 4 * ((excel_files.MAX_BYTES + 2) // 3):
		_fail("spreadsheet", "Загрузите файл размером до 8 МБ.")
	try:
		raw = base64.b64decode(content, validate=True)
	except (ValueError, binascii.Error):
		_fail("spreadsheet", "Не удалось распознать файл.")
	book = _read(raw, filename)
	job = frappe.get_doc({"doctype": JOB, "company": name, "filename": filename, "status": NEW,
		"file_hash": hashlib.sha256(raw).hexdigest()}).insert(ignore_permissions=True)
	file = _private_file(job.name, f"{job.name}{PurePosixPath(filename).suffix.lower()}", raw)
	frappe.db.set_value(JOB, job.name, "source_file", file)
	return {"job": job.name, "filename": filename, "sheets": excel_files.describe(book), "status": NEW}


def re_unsafe_filename(filename):
	return PurePosixPath(filename).name != filename or "\\" in filename or any(ord(ch) < 32 for ch in filename)


@_endpoint("GET", sensitive=True)
def inspect(**fields):
	_fields(fields, ("job",))
	job = _job(fields["job"])
	return {"job": job.name, "filename": job.filename, "sheets": excel_files.describe(_book(job)), "status": job.status,
		"config": json.loads(job.config) if job.config else None, "token": job.preview_hash,
		"preview": json.loads(job.preview) if job.preview else None, "result": json.loads(job.result) if job.result else None}


@_endpoint("POST", retry=True, sensitive=True)
def validate(**fields):
	_fields(fields, ("job", "config"))
	job = _job(fields["job"], lock=True)
	if job.status in (QUEUED, DONE):
		_fail("immutable_job", "Это задание уже подтверждено.", 409)
	rows, issues, fingerprint, config = _checked(job, fields["config"])
	if not any(rows.values()) and not issues:
		issues.append({"sheet": "", "row": 1, "column": "", "value": "", "level": "Ошибка",
			"message": "На выбранных листах нет данных.", "fix": "Добавьте исходные строки."})
	duplicate = (_find_complete(job.company, fingerprint)
		if not any(x["level"] == "Ошибка" for x in issues) else None)
	plan = excel_plan.build(job.company, rows, config, issues)
	return _save_preview(job, plan, config, fingerprint, duplicate)


def _execute(job, token):
	company(job.company)
	frappe.db.get_value("Company", job.company, "name", for_update=True)
	job = _job(job.name, lock=True)
	if job.status == DONE:
		return _completed(job)
	if job.preview_hash != token or job.status not in (READY, QUEUED, FAILED):
		_fail("preview_required", "Повторите проверку перед проведением.", 409)
	rows, issues, fingerprint, config = _checked(job, json.loads(job.config))
	if fingerprint != job.semantic_hash or any(row["level"] == "Ошибка" for row in issues):
		_fail("preview_stale", "Предпросмотр устарел. Проверьте файл заново.", 409)
	existing = _find_complete(job.company, fingerprint, lock=True)
	if existing and existing != job.name:
		result = _completed(_job(existing))
		# A duplicate points to the canonical result and never reserves a second import.
		frappe.db.set_value(JOB, job.name, {"status": DONE,
			"result": _json({**result, "duplicate_of": existing}), "semantic_hash": ""})
		return {**result, "duplicate_of": existing}
	summary = json.loads(job.preview)["summary"]
	names = {row["store"] for row in summary["stores"]}
	new_stock_only = bool(names and summary["sku"] == summary["new_variants"])
	stores = excel_posting.selected_stores(job.company, names, lock=not new_stock_only)
	catalog._dictionary_lock()
	plan = excel_plan.build(job.company, rows, config, issues)
	expected = _hash([fingerprint, plan["state"], _json(config), job.file_hash])
	if expected != token or any(row["level"] == "Ошибка" for row in plan["issues"]):
		_fail("preview_stale", "Каталог, цена или склад изменились. Проверьте файл заново.", 409)
	result = excel_posting.apply(job.company, plan, stores, config, job.name,
		lock_after_catalog=new_stock_only)
	result = {"job": job.name, **result}
	frappe.db.set_value(JOB, job.name, {"status": DONE, "result": _json(result)})
	return result


def _completed(job):
	result = json.loads(job.result)
	documents = result.get("stock_entries", [])
	if documents:
		cancelled = frappe.get_all("Stock Entry", filters={"name": ["in", documents],
			"company": job.company, "docstatus": 2}, pluck="name")
		if cancelled:
			result["cancelled_stock_entries"] = cancelled
			result["message"] = "Часть исходных складских документов отменена штатным документом ERPNext."
	return result


def _record_failure(job_name, token, message, code):
	frappe.db.rollback()
	job = _job(job_name, lock=True)
	if job.status == DONE:
		return json.loads(job.result)
	if job.preview_hash == token and job.status in (READY, QUEUED, FAILED):
		frappe.db.set_value(JOB, job_name, {"status": FAILED,
			"result": _json({"job": job_name, "status": FAILED, "message": message, "code": code})})
		frappe.clear_messages()
	return {"job": job_name, "status": FAILED, "message": message, "code": code}


def _attempt(job, token):
	try:
		return _execute(job, token)
	except CashierError as exc:
		return _record_failure(job.name, token, str(exc), exc.code)
	except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
		raise
	except Exception as exc:
		frappe.logger("retail_excel").error("Import %s rolled back: %s", job.name, type(exc).__name__)
		return _record_failure(job.name, token, "ERPNext отклонил проведение. Проверьте настройки и повторите проверку.",
			"posting_failed")


def worker(import_job, token, actor):
	import resource

	frappe.set_user(actor)
	started = perf_counter()
	try:
		job = _job(import_job)
	except CashierError:
		# This internal entry point was queued after confirmation. Only the
		# matching pending record may be marked failed on revoked access.
		row = frappe.db.get_value(JOB, import_job, ["status", "preview_hash"], as_dict=True, for_update=True)
		if row and row.status == QUEUED and row.preview_hash == token:
			frappe.db.set_value(JOB, import_job, {"status": FAILED, "result": _json({
				"job": import_job, "status": FAILED, "code": "forbidden",
				"message": "У автора подтверждения больше нет доступа к организации.",
			})})
		return
	if job.status == QUEUED and job.preview_hash == token:
		result = _attempt(job, token)
		if result["status"] == DONE:
			result["execution"] = {"seconds": round(perf_counter() - started, 3),
				"peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
			frappe.db.set_value(JOB, import_job, "result", _json(result))


@_endpoint("POST", retry=True, sensitive=True)
def confirm(**fields):
	_fields(fields, ("job", "token"))
	job = _job(fields["job"])
	if job.status == DONE:
		return _completed(job)
	token = _text(fields["token"])
	if job.status not in (READY, QUEUED, FAILED) or token != job.preview_hash:
		_fail("preview_required", "Нужен актуальный предпросмотр без ошибок.", 409)
	preview = json.loads(job.preview)
	if preview["summary"]["rows"] <= INLINE_ROWS or preview.get("duplicate_of"):
		return _attempt(job, token)
	frappe.db.get_value("Company", job.company, "name", for_update=True)
	job = _job(job.name, lock=True)
	if job.status == DONE:
		return _completed(job)
	if token != job.preview_hash or job.status not in (READY, QUEUED, FAILED):
		_fail("preview_required", "Задание изменилось после проверки.", 409)
	frappe.db.set_value(JOB, job.name, {"status": QUEUED, "result": ""})
	frappe.enqueue("retail_management.excel_import.worker", queue="long", timeout=3600, enqueue_after_commit=True, deduplicate=True,
		job_id=f"retail-excel-{job.name}", import_job=job.name, token=token, actor=frappe.session.user)
	return {"job": job.name, "status": QUEUED}


@_endpoint("GET", sensitive=True)
def progress(**fields):
	_fields(fields, ("job",))
	job = _job(fields["job"])
	return {"job": job.name, "status": job.status, "result": json.loads(job.result) if job.result else None}


@_endpoint("GET", sensitive=True)
def history(**fields):
	_fields(fields, ("company", "page"))
	name = company(fields["company"])
	from retail_management.inventory_views import _page

	page = _page(fields["page"])
	rows = frappe.get_all(JOB, filters={"company": name}, fields=["name", "filename", "owner", "creation",
		"modified", "status", "preview", "config", "result"], order_by="creation desc, name desc",
		start=(page - 1) * PAGE, limit=PAGE + 1)
	timezone = ZoneInfo(get_system_timezone())
	return {"rows": [{**{key: row[key] for key in ("name", "filename", "owner", "status")},
		"creation": row.creation.replace(tzinfo=timezone).isoformat(timespec="seconds"),
		"modified": row.modified.replace(tzinfo=timezone).isoformat(timespec="seconds"),
		"summary": json.loads(row.preview)["summary"] if row.preview else None,
		"mode": json.loads(row.config)["mode"] if row.config else None,
		"message": json.loads(row.result).get("message") if row.result else None} for row in rows[:PAGE]],
		"next": len(rows) > PAGE}


@_endpoint("GET", sensitive=True)
def archive(**fields):
	_fields(fields, ("job", "kind"))
	job = _job(fields["job"])
	if fields["kind"] == "source":
		download(PurePosixPath(job.filename).name, _get_file(job, job.source_file),
			"text/csv" if job.filename.lower().endswith(".csv") else excel_files.MEDIA)
	elif fields["kind"] == "report":
		download(f"{job.name}-проверка.xlsx", _get_file(job, job.report_file))
	elif fields["kind"] == "result" and job.status == DONE:
		result = _completed(job)
		summary = result["reconciliation"]
		download(f"{job.name}-сверка.xlsx", excel_files.workbook([
			("Сверка", ["Показатель", "Значение"], [
				("Задание", job.name), ("Исходное количество", result["summary"]["qty"]),
				("Фактическое количество", summary["qty"]), ("Разница количества", summary["qty_difference"]),
				("Исходная стоимость", result["summary"]["cost"]), ("Стоимость SLE и Bin", summary["cost"]),
				("Разница стоимости", summary["cost_difference"]), ("Стоимость GL", summary.get("accounting_value"))]),
			("Склады", ["Склад", "Количество", "Стоимость"], (
				(x["warehouse"], x["qty"], x["cost"]) for x in summary["stores"])),
			("Документы", ["Штатный Stock Entry", "Статус"], (
				(name, "Отменён" if name in result.get("cancelled_stock_entries", []) else "Проведён")
				for name in result["stock_entries"])),
		]))
	else:
		_fail("missing_file", "Этот файл для задания недоступен.", 404)
