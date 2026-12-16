"""Stage 14 acceptance on an isolated synthetic MariaDB site."""

import base64
import io
import zipfile
from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import frappe
import openpyxl

from retail_management import excel_files, finance
from retail_management.acceptance import accounts, approved
from retail_management.demo import CASHIERS, COMPANY, MODES, OWNER, require_demo
from retail_management.excel_schema import CODE, JOB
from retail_management.staff_checks import _cookie, _rpc, _session

ORIGIN = "http://127.0.0.1:8318"
API = "/api/method/retail_management."


def check(number, text):
	print(f"PASS {number:02d} {text}", flush=True)


def book(data):
	return excel_files.workbook([(excel_files.SCHEMA[kind][0], list(excel_files.SCHEMA[kind][1].values()), rows)
		for kind, rows in data.items()])


def records(count, code, *, stock=True):
	products = [[f"000{code}{i:05d}", "", f"Учебная категория {code}", f"Учебная модель {code} {i // 6}",
		f"Учебное изделие {i}", str(40 + i % 6), "Тёмно-синий", f"00{code}{i:05d}" if i == 0 else "",
		"3 900,00", "", "", "Синтетические данные"] for i in range(count)]
	result = {"products": products}
	if stock:
		day = finance.today() - timedelta(days=2)
		result["stock"] = [
			[products[0][0], "", "Магазин №1", 2, "1 500,00", day, 1, "", f"{code}-A", ""],
			[products[0][0], "", "Магазин №1", 3, 1700, day + timedelta(days=1), 2, "", f"{code}-B", ""],
			[products[0][0], "", "Магазин №2", 1, 1600, None, 1, "", f"{code}-C", ""],
			*[[product[0], "", "Магазин №1", 1, 1000, day, 1, "", "", ""] for product in products[1:]],
		]
		result["suppliers"] = [[f"S-{code}", f"Учебный поставщик {code}", "", "", "", "", ""]]
	return result


def config(mode, options, kinds, *, store=""):
	return {"mode": mode, "store": store, "price_list": options["price_lists"][0]["name"],
		"date": options["today"] if mode == "opening" else "", "allow_prices": False,
		"allow_numeric": False, "allow_order": False, "maps": {
			kind: {"sheet": excel_files.SCHEMA[kind][0],
				"columns": {key: index for index, key in enumerate(excel_files.SCHEMA[kind][1])}}
			for kind in kinds}}


def upload(client, raw, filename="учебная-книга.xlsx", *, status=200):
	return _rpc(client, ORIGIN, "excel_import.upload", {
		"company": COMPANY, "filename": filename, "content": base64.b64encode(raw).decode(),
	}, code=status)


def verify(client, job, cfg):
	return _rpc(client, ORIGIN, "excel_import.validate", {"job": job, "config": cfg})


def confirm(client, review):
	return _rpc(client, ORIGIN, "excel_import.confirm", {"job": review["job"], "token": review["token"]})


def _xlsx(client, url, params):
	response = client.get(ORIGIN + API + url, params=params, timeout=60)
	assert response.ok, (response.status_code, response.text[:300])
	return openpyxl.load_workbook(io.BytesIO(response.content), read_only=True, data_only=False)


def run():
	require_demo()
	from retail_management import pos_checks, purchases
	from retail_management.finance_checks import _key

	pos_checks.ORIGIN = ORIGIN
	tag = f"{int(uuid4().hex[:8], 16) % 1000000:06d}"
	with accounts() as passwords, ExitStack() as stack:
		owner, cashier = [stack.enter_context(_session()) for _ in range(2)]
		_cookie(owner, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, ORIGIN, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		options = _rpc(owner, ORIGIN, "excel_import.options", query={"company": COMPANY})
		inventory_date = options["today"]
		stock_cfg = config("opening", options, ("products", "stock", "suppliers"))
		raw = book(records(24, tag))
		template = _xlsx(owner, "excel_import.template", {"company": COMPANY, "example": "0"})
		assert set(template.sheetnames) == {"Инструкция", "Товары", "Начальные остатки", "Поставщики"}
		assert len(list(template["Товары"].values)) == 1
		uploaded = upload(owner, raw)
		assert len(uploaded["sheets"]) == 3 and uploaded["sheets"][0]["sample"][0][0].startswith("000")
		check(1, "пустой шаблон и загруженная заполненная книга")
		manual = excel_files.workbook([("Моя таблица", ["Наименование", "Цвет", "Размер", "Код", "Категория", "Модель"],
			[[f"Тестовый товар {tag}", "Бордовый", "XL", f"000{tag}-X", "Учебная одежда", f"Тестовая модель {tag}"]])])
		other = upload(owner, manual)
		suggested = other["sheets"][0]["suggestions"]["products"]
		assert suggested == {"source": 3, "category": 4, "model": 5, "title": 0, "size": 2, "color": 1}, suggested
		cfg = config("catalog", options, ("products",))
		cfg["maps"]["products"] = {"sheet": "Моя таблица", "columns": suggested}
		other_result = confirm(owner, verify(owner, other["job"], cfg))
		assert len(other_result["items_created"]) == 1 and not other_result["stock_entries"], other_result
		check(2, "свой лист и переставленные заголовки")
		finance_params = {"company": COMPANY, "store": "", "from_date": inventory_date, "to_date": inventory_date}
		before_finance = _rpc(owner, ORIGIN, "finance.report", query=finance_params)
		frappe.db.rollback()
		before = frappe.db.count("Stock Entry", {"company": COMPANY})
		preview = verify(owner, uploaded["job"], stock_cfg)
		assert preview["errors"] == 0 and preview["summary"]["sku"] == 24, preview.get("issues")
		assert preview["summary"]["qty"] == 29 and preview["summary"]["cost"] == 32700, preview["summary"]
		frappe.db.rollback()
		assert frappe.db.count("Stock Entry", {"company": COMPANY}) == before
		assert _rpc(owner, ORIGIN, "finance.report", query=finance_params)["totals"] == before_finance["totals"]
		check(10, "29 вещей на 32 700 ₽ в предпросмотре без складских и финансовых документов")

		result = confirm(owner, preview)
		assert result.get("status") == "Завершён", result
		rec = result["reconciliation"]
		assert rec["qty"] == 29 and rec["cost"] == 32700 and rec["accounting_value"] == 32700, rec
		assert rec["qty_difference"] == rec["cost_difference"] == 0 and len(rec["stores"]) == 2
		assert len(result["items_created"]) == 24
		check(3, "24 SKU, цены, размерные варианты и начальные остатки")
		frappe.db.rollback()
		source = records(24, tag)["products"][0][0]
		sku = frappe.db.get_value(CODE, {"company": COMPANY, "kind": "Item", "source_code": source}, "target")
		warehouses = {row["store_name"]: row["name"] for row in options["stores"]}
		store1 = purchases._store(COMPANY, warehouses["Магазин №1"])
		store2 = purchases._store(COMPANY, warehouses["Магазин №2"])
		balances = {row.warehouse: (row.actual_qty, row.stock_value) for row in frappe.get_all("Bin",
			filters={"item_code": sku}, fields=["warehouse", "actual_qty", "stock_value"])}
		assert balances[store1.warehouse] == (5, 8100) and balances[store2.warehouse] == (1, 1600)
		check(4, "один SKU на двух складах")
		after_finance = _rpc(owner, ORIGIN, "finance.report", query=finance_params)
		assert after_finance["totals"] == before_finance["totals"]
		assert after_finance["cash"]["totals"] == before_finance["cash"]["totals"]
		assert after_finance["debts"] == before_finance["debts"]
		check(19, "импорт не изменил прибыль, деньги и обязательства")

		with_alias = source + "-OLD"
		copy_row = records(24, tag)["products"][0].copy()
		copy_row[:2] = [with_alias, sku]
		update = upload(owner, book({"products": [copy_row]}))
		mapped = confirm(owner, verify(owner, update["job"], config("update", options, ("products",))))
		assert mapped["items_created"] == []
		frappe.db.rollback()
		assert frappe.db.get_value(CODE, {"company": COMPANY, "source_code": with_alias.casefold()}, "target") == sku
		check(6, "второй старый код связан с исходным SKU")
		code = records(24, tag)["products"][0][7]
		assert frappe.db.get_value("Item Barcode", {"parent": sku, "barcode": code}, "barcode") == code
		bad_code = records(24, tag)["products"][1].copy()
		bad_code[7] = code
		collision = upload(owner, book({"products": [bad_code]}))
		assert verify(owner, collision["job"], config("catalog", options, ("products",)))["errors"] > 0
		check(7, "ведущие нули, конфликт и отсутствие повторной генерации")

		for filename, contents in (("та же.xlsx", raw), ("другой порядок.xlsx",
			book({kind: list(reversed(rows)) for kind, rows in records(24, tag).items()}))):
			again_job = upload(owner, contents, filename)
			again = confirm(owner, verify(owner, again_job["job"], stock_cfg))
			assert again["duplicate_of"] == uploaded["job"] and again["stock_entries"] == result["stock_entries"], again
		assert confirm(owner, preview)["stock_entries"] == result["stock_entries"]
		check(11, "повтор исходного файла возвращает записанный результат")
		check(12, "другое имя, повторно сохранённая книга и порядок строк")
		corrected = records(24, tag)
		corrected["stock"][0][3] = 9
		fixed = upload(owner, book(corrected))
		conflict = verify(owner, fixed["job"], stock_cfg)
		assert conflict["errors"] and any("уже есть движения" in x["message"] for x in conflict["issues"])
		check(13, "исправленный файл пересекается с проведённым начальным вводом")
		check(18, "действующий склад защищён от повторного ввода")

		pos_checks._cleanup_shift(cashier)
		pos_checks._raw(cashier, "open_shift", {"opening": 0})
		sale = pos_checks._raw(cashier, "sale", approved(cashier, ORIGIN, pos_checks._base([(sku, 3)], MODES[0])))["sale"]
		frappe.db.rollback()
		assert frappe.db.get_value("Stock Ledger Entry", {"voucher_no": sale, "item_code": sku},
			"stock_value_difference") == -4700
		assert frappe.db.get_value("Bin", {"warehouse": store1.warehouse, "item_code": sku},
			["actual_qty", "stock_value"]) == (2, 3400)
		check(5, "FIFO 4 700 ₽ себестоимости и остаток 3 400 ₽ после продажи трёх вещей")
		supplier = result["suppliers"][0]["name"]
		purchase = _rpc(owner, ORIGIN, "purchases.save_receipt", {"company": COMPANY, "supplier": supplier,
			"store": store1.name, "receipt": "", "version": "", "date": inventory_date, "delivery_note": "",
			"action": "receive", "bill": None, "payment": None, "items": [{"sku": sku, "qty": 1, "price": 1900}],
			"key": _key()})
		assert purchase["receipt"]
		credit = _rpc(owner, ORIGIN, "returns.create", {"sale": sale, "items": [], "reason": "Учебная сверка",
			"key": _key()})
		assert credit["credit"]
		frappe.db.rollback()
		assert frappe.db.get_value("Bin", {"warehouse": store1.warehouse, "item_code": sku}, "actual_qty") == 6
		check(20, "повторная поставка, продажа и возврат используют один SKU")
		pos_checks._cleanup_shift(cashier)

		filters = {**finance_params, **dict.fromkeys(("category", "model", "sku", "size", "color", "query"), ""),
			"group": "name", "sort": "net_revenue", "direction": "desc"}
		for report in ("catalog", "inventory", "purchases", "suppliers", "sales", "returns", "expenses",
			"finance", "stores", "products", "ageing", "movements"):
			wb = _xlsx(owner, "excel_export.export", {**filters, "report": report})
			assert len(wb.worksheets) >= 2
			if report == "catalog":
				row = next(x for x in wb["Каталог"].values if x[0] == sku)
				assert row[7] == code and source in row[9], row
			if report == "inventory":
				frappe.db.rollback()
				balances = {store.name: frappe.db.get_value("Bin", {"warehouse": store.warehouse, "item_code": sku},
					["actual_qty", "stock_value"]) for store in (store1, store2)}
				assert {r[0]: (r[4], r[5]) for r in wb["Текущие остатки"].values if r[1] == sku} == balances
			if report == "finance":
				lines = list(wb["Финансовые итоги"].values)
				value = _rpc(owner, ORIGIN, "finance.report", query=finance_params)["totals"]["net_revenue"]
				dashboard = _rpc(owner, ORIGIN, "dashboard.overview", query={**finance_params, "grain": "day"})
				assert lines[1][lines[0].index("Чистая выручка")] == value
				assert dashboard["totals"]["net_revenue"] == value
			wb.close()
		check(21, "экспорт каталога и складов")
		check(22, "XLSX финансов сверён с исходной выручкой")
		category = frappe.db.get_value("Item", sku, "item_group")
		movements = {**filters, "report": "movements", "store": store1.name, "category": category, "sku": sku}
		wb = _xlsx(owner, "excel_export.export", movements)
		rows = list(wb["История движений"].values)[1:]
		assert rows and all(r[0].date().isoformat() == inventory_date and r[1] == "Магазин №1" and r[2] == sku for r in rows)
		wb.close()
		previous = str(finance.today() - timedelta(days=1))
		wb = _xlsx(owner, "excel_export.export", {**movements, "from_date": previous, "to_date": previous})
		assert len(list(wb["История движений"].values)) == 1
		wb.close()
		check(23, "период, точка, категория и SKU ограничивают экспорт движений")

		archive_url = ORIGIN + API + "excel_import.archive"
		for kind in ("source", "report", "result"):
			res = owner.get(archive_url, params={"job": uploaded["job"], "kind": kind}, timeout=25)
			assert res.ok and res.content[:2] == b"PK"
			res = cashier.get(archive_url, params={"job": uploaded["job"], "kind": kind}, timeout=25)
			assert res.status_code == 403
		assert cashier.get(ORIGIN + "/retail-excel", timeout=25).status_code == 403
		assert cashier.get(ORIGIN + API + "excel_export.export", params={**filters, "report": "finance"},
			timeout=25).status_code == 403
		_rpc(owner, ORIGIN, "excel_import.inspect", query={"job": "несуществующее-задание"}, code=403)
		check(25, "отказ кассиру в отчётах, разделе и архивных файлах")


def parsing():
	require_demo()
	values = "Код;Товар;Закупка\n000012;Платье;1 500,00\n"
	for encoding in ("utf-8-sig", "cp1251"):
		rows = excel_files.read(values.encode(encoding), ".csv")["CSV"]
		assert [value for value, _ in rows[1]] == ["000012", "Платье", "1 500,00"]
	with zipfile.ZipFile(io.BytesIO(book(records(1, "TEST")))) as archive:
		output = io.BytesIO()
		with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as unsafe:
			for name in archive.namelist():
				unsafe.writestr(name, archive.read(name))
			unsafe.writestr("xl/externalLinks/externalLink1.xml", "<x/>")
	for raw in (b"damaged", output.getvalue(), b"x" * (excel_files.MAX_BYTES + 1)):
		try:
			excel_files.read(raw, ".xlsx")
		except excel_files.SpreadsheetError:
			pass
		else:
			raise AssertionError("Опасная или повреждённая книга принята")
	wb = openpyxl.Workbook()
	wb.active.title = "Товары"
	wb.active.append(["Исходный артикул"])
	wb.active.append(["=1+1"])
	temp = io.BytesIO()
	wb.save(temp)
	from retail_management import excel_plan

	parsed = excel_files.read(temp.getvalue(), ".xlsx")
	_, warnings, _ = excel_plan.normalize(parsed, {"mode": "catalog", "store": "", "price_list": "", "date": "",
		"maps": {"products": {"sheet": "Товары", "columns": {"source": 0}}}, "allow_numeric": False})
	assert warnings[0]["level"] == "Ошибка"
	assert rows[1][0][0] == "000012"
	check(8, "UTF‑8 BOM, Windows‑1251, кириллица, исходный текст идентификатора")
	check(24, "формулы, внешние ссылки, повреждённые XLSX и ограничение размера")


def permissions():
	from retail_management import excel_import
	from retail_management.demo import ensure

	require_demo()
	other = ensure("Company", {"company_name": "Изолированная организация Excel"}, abbr="EXCL",
		default_currency="RUB", country=frappe.db.get_value("Country", {"code": "ru"}), chart_of_accounts="Standard")
	job = frappe.get_doc({"doctype": JOB, "company": other.name, "status": excel_import.NEW,
		"filename": "закрытая-учебная-книга.xlsx"}).insert(ignore_permissions=True)
	file = excel_import._private_file(job.name, job.filename, book(records(1, uuid4().hex[:8], stock=False)))
	job.db_set("source_file", file)
	path = frappe.db.get_value("File", file, "file_url")
	frappe.db.commit()
	with accounts() as passwords, ExitStack() as stack:
		owner, cashier = [stack.enter_context(_session()) for _ in range(2)]
		_cookie(owner, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		_cookie(cashier, ORIGIN, CASHIERS[0], passwords[CASHIERS[0]], "retail-cashier", "Рабочее место кассира")
		assert other.name not in _rpc(owner, ORIGIN, "excel_import.options", query={"company": COMPANY})["companies"]
		_rpc(owner, ORIGIN, "excel_import.history", query={"company": other.name, "page": 1}, code=403)
		_rpc(owner, ORIGIN, "excel_import.inspect", query={"job": job.name}, code=403)
		for client in (owner, cashier):
			response = client.get(ORIGIN + API + "excel_import.archive", params={"job": job.name, "kind": "source"}, timeout=25)
			assert response.status_code == 403
			assert client.get(ORIGIN + path, timeout=25).status_code == 403
			assert client.get(ORIGIN + "/api/resource/Retail%20Excel%20Job/" + job.name, timeout=25).status_code == 403
	check(25, "вторая организация изолирована в истории, API, архиве и по прямой ссылке на файл")


def conflicts():
	"""Inspect row failures, stale plans, atomic rollback and racing submitters."""
	from unittest.mock import patch

	from retail_management import excel_import, excel_posting
	from retail_management.purchase_checks import _parallel

	require_demo()
	tag = uuid4().hex[:8]
	with accounts() as passwords, ExitStack() as stack:
		owners = [stack.enter_context(_session()) for _ in range(2)]
		for client in owners:
			_cookie(client, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		owner = owners[0]
		options = _rpc(owner, ORIGIN, "excel_import.options", query={"company": COMPANY})
		broken = records(3, tag)
		broken["stock"][0][4] = None
		broken["stock"][1][3] = -1
		broken["stock"][2][2] = "Чужой склад"
		broken["stock"][3][5] = "31.02.2026"
		# Use valid printable digits for the intentionally bad input's barcode.
		broken["products"][0][7] = ""
		job = upload(owner, book(broken))["job"]
		cfg = config("opening", options, broken)
		rejected = verify(owner, job, cfg)
		assert rejected["errors"] == 4, rejected["issues"]
		assert {row["column"] for row in rejected["issues"] if row["level"] == "Ошибка"} == {
			"Учётная стоимость единицы", "Количество", "Торговая точка", "Дата первоначального поступления",
		}
		_rpc(owner, ORIGIN, "excel_import.confirm", {"job": job, "token": rejected["token"]}, code=409)
		_xlsx(owner, "excel_import.archive", {"job": job, "kind": "report"})
		check(9, "ошибки исходных строк, закрытое проведение и отчёт XLSX")

		payload = records(2, tag)
		payload["products"][0][7] = ""
		raw = book(payload)
		jobs = [upload(owner, raw)["job"] for _ in range(2)]
		previews = [verify(owner, j, cfg) for j in jobs]
		assert all(review["errors"] == 0 for review in previews), previews[0]["issues"]
		baseline = {key: frappe.db.count(key) for key in ("Stock Entry", "GL Entry", "Item", CODE)}
		# The simulated failure occurs after ERPNext has submitted Stock Entry and GL.
		actor = frappe.db.get_value("User", {"email": OWNER}, "name")
		frappe.set_user(actor)
		try:
			with patch.object(excel_posting, "_reconcile", side_effect=RuntimeError("synthetic post-ledger failure")):
				failure = excel_import._attempt(frappe.get_doc(JOB, jobs[0]), previews[0]["token"])
			assert failure["status"] == "Ошибка"
			assert {key: frappe.db.count(key) for key in baseline} == baseline
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		check(17, "сбой после штатного проведения откатил склад, GL, каталог и соответствия")

		select_stores = excel_posting.selected_stores

		def changed_store(company, names, *, lock):
			stores = select_stores(company, names, lock=lock)
			if lock:
				next(iter(stores.values())).cost_center = "Учебное изменение центра затрат"
			return stores

		frappe.set_user(actor)
		try:
			with patch.object(excel_posting, "selected_stores", side_effect=changed_store):
				failure = excel_import._attempt(frappe.get_doc(JOB, jobs[0]), previews[0]["token"])
			assert failure["code"] == "preview_stale", failure
			assert {key: frappe.db.count(key) for key in baseline} == baseline
			frappe.db.commit()
		finally:
			frappe.set_user("Administrator")
		check(16, "изменение настроек склада при поздней блокировке откатывает новые карточки")

		# A genuine catalog modification makes the stored reference fingerprint stale.
		root = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["is", "not set"]})
		frappe.db.set_value("Item Group", root, "modified", frappe.utils.now_datetime(), update_modified=False)
		frappe.db.commit()
		failure = confirm(owner, previews[1])
		assert failure["code"] == "preview_stale", failure
		check(16, "изменение каталога после проверки делает предпросмотр устаревшим")
		previews = [verify(owner, j, cfg) for j in jobs]
		results = _parallel(owners, ORIGIN, [("excel_import.confirm", {"job": p["job"], "token": p["token"]})
			for p in previews])
		assert all(code == 200 and result["status"] == "Завершён" for code, result in results), results
		assert sum(bool(result.get("duplicate_of")) for _, result in results) == 1
		assert results[0][1]["stock_entries"] == results[1][1]["stock_entries"]
		frappe.db.rollback()
		assert frappe.db.count("Stock Entry") == baseline["Stock Entry"] + len(results[0][1]["stock_entries"])
		check(15, "конкурентное подтверждение двух заданий создало один набор складских документов")


def replay(path, verify_after_restart=False):
	"""Capture a completed response, then retry the same token after a restart."""
	import json
	from pathlib import Path

	require_demo()
	with accounts() as passwords, _session() as owner:
		_cookie(owner, ORIGIN, OWNER, passwords[OWNER], "retail-owner", "Управление магазином")
		if verify_after_restart:
			state = json.loads(Path(path).read_text())
			result = confirm(owner, state["review"])
			assert result == state["result"]
			assert result["stock_entries"]
			check(14, "после перезапуска подтверждение возвращает те же складские документы")
			return
		options = _rpc(owner, ORIGIN, "excel_import.options", query={"company": COMPANY})
		data = records(2, uuid4().hex[:6])
		data["products"][0][7] = ""
		uploaded = upload(owner, book(data))
		review = verify(owner, uploaded["job"], config("opening", options, data))
		assert review["errors"] == 0, review["issues"]
		result = confirm(owner, review)
		assert result["status"] == "Завершён", result
		with Path(path).open("x") as output:
			json.dump({"review": {"job": review["job"], "token": review["token"]}, "result": result}, output)
