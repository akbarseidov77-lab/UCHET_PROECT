"""Bounded, offline handling of spreadsheet inputs and literal XLSX outputs."""

import csv
import io
import re
import zipfile
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import PurePosixPath

import openpyxl
import xlsxwriter
from defusedxml import ElementTree

MAX_BYTES = 8 * 1024 * 1024
MAX_UNPACKED = 48 * 1024 * 1024
MAX_ROWS = 15000
MAX_COLS = 64
MAX_SHEETS = 12
MAX_CELL = 4000
MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

SCHEMA = {
	"products": ("Товары", {
		"source": "Исходный артикул", "sku": "Артикул программы", "category": "Категория",
		"model": "Модель", "title": "Название", "size": "Размер", "color": "Цвет",
		"codes": "Штрихкод", "price": "Розничная цена", "brand": "Бренд", "season": "Сезон",
		"comment": "Комментарий",
	}),
	"stock": ("Начальные остатки", {
		"source": "Исходный артикул", "sku": "Артикул программы", "store": "Торговая точка",
		"qty": "Количество", "cost": "Учётная стоимость единицы", "original_date": "Дата первоначального поступления",
		"order": "Порядок FIFO-слоя", "supplier": "Поставщик", "lot": "Идентификатор исходной партии",
		"comment": "Комментарий",
	}),
	"suppliers": ("Поставщики", {
		"source": "Исходный идентификатор", "title": "Название", "person": "Контактное лицо",
		"phone": "Телефон", "city": "Город", "address": "Адрес", "comment": "Комментарий",
	}),
}
ALIASES = {
	"title": ("наименование", "товар", "название поставщика"),
	"source": ("артикул", "код", "sku", "старый артикул", "код поставщика"),
	"category": ("группа", "категория товара"), "cost": ("закупочная цена", "закупка", "себестоимость"),
	"price": ("цена продажи", "розница"), "qty": ("остаток", "кол-во", "количество штук"),
	"store": ("склад", "магазин", "точка"), "codes": ("штрихкоды", "barcode"),
	"original_date": ("дата прихода", "дата поступления"), "order": ("слой", "очередь", "fifo"),
	"lot": ("партия", "номер партии"),
}
INSTRUCTIONS = (
	"Заполняйте нужные листы. Для собственного файла подтвердите сопоставление полей при загрузке.",
	"Исходные артикулы, штрихкоды, телефоны и идентификаторы партий вводите как текст.",
	"В столбце «Штрихкод» перечисляйте коды через точку с запятой. Код можно оставить пустым.",
	"Новый вариант требует категории, модели, размера и цвета. Для явного сопоставления укажите артикул программы.",
	"На листе остатков указывайте целое количество. Положительный остаток требует учётной стоимости.",
	"Для каждого слоя используйте собственную строку. Порядок — положительное целое число.",
	"Если дата поступления неизвестна, оставьте её пустой. Даты вводите как ДД.ММ.ГГГГ.",
	"Сохраните значения вместо формул. Пробный перенос проводите на отдельной копии.",
)


class SpreadsheetError(ValueError):
	pass


def _xml_name(name):
	return name.rsplit("}", 1)[-1]


def _col_number(address):
	letters = re.match(r"[A-Z]+", address or "")
	if not letters or len(letters[0]) > 3:
		raise SpreadsheetError("Недопустимая координата ячейки.")
	result = 0
	for ch in letters[0]:
		result = result * 26 + ord(ch) - ord("A") + 1
	return result


def _preflight(raw):
	try:
		with zipfile.ZipFile(io.BytesIO(raw)) as archive:
			members = archive.infolist()
			names = {member.filename for member in members}
			if len(members) > 240 or len(members) != len(names) or sum(m.file_size for m in members) > MAX_UNPACKED:
				raise SpreadsheetError("Книга слишком велика после распаковки.")
			if not {"[Content_Types].xml", "xl/workbook.xml"} <= names:
				raise SpreadsheetError("В файле отсутствует структура книги XLSX.")
			for member in members:
				name = member.filename
				path = PurePosixPath(name)
				if (".." in path.parts or path.is_absolute() or "\\" in name or member.flag_bits & 1
					or member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
					raise SpreadsheetError("Книга содержит недопустимые части.")
				lower = name.lower()
				if any(part in lower for part in (
					"vbaproject", "externallinks", "embeddings", "activex", "macrosheets",
					"querytables", "connections.xml", "customui",
				)) or lower.endswith(".bin"):
					raise SpreadsheetError("Удалите макросы, внешние связи и встроенные объекты.")
			with archive.open("[Content_Types].xml") as stream:
				if any("macroenabled" in node.attrib.get("ContentType", "").lower()
					for node in ElementTree.parse(stream).getroot()):
					raise SpreadsheetError("Сохраните книгу без макросов.")
			sheet_count = rows = cells = 0
			for name in names:
				lower = name.lower()
				if lower.endswith(".rels"):
					with archive.open(name) as stream:
						for node in ElementTree.parse(stream).getroot():
							if node.attrib.get("TargetMode", "").casefold() == "external":
								raise SpreadsheetError("Удалите внешние ссылки из книги.")
				elif re.fullmatch(r"xl/worksheets/[^/]+\.xml", lower):
					sheet_count += 1
					with archive.open(name) as stream:
						for _, node in ElementTree.iterparse(stream, events=("end",)):
							tag = _xml_name(node.tag)
							if tag == "row":
								rows += 1
								if rows > MAX_ROWS or int(node.attrib.get("r", "1")) > MAX_ROWS:
									raise SpreadsheetError("В книге больше 15 000 строк или слишком большой диапазон.")
							elif tag == "c":
								cells += 1
								if _col_number(node.attrib.get("r")) > MAX_COLS or cells > 240000:
									raise SpreadsheetError("Книга содержит слишком много столбцов или ячеек.")
							node.clear()
			if not 1 <= sheet_count <= MAX_SHEETS:
				raise SpreadsheetError("Поддерживается до 12 листов Excel.")
	except SpreadsheetError:
		raise
	except (ValueError, RuntimeError, OSError, KeyError, SyntaxError, zipfile.BadZipFile, ElementTree.ParseError) as exc:
		raise SpreadsheetError("Не удалось прочитать структуру XLSX. Сохраните исправный файл заново.") from exc


def _row(cells):
	values = []
	for value, kind in cells:
		if isinstance(value, str) and len(value) > MAX_CELL:
			raise SpreadsheetError("Текст в ячейке превышает 4 000 символов.")
		if isinstance(value, datetime):
			value = value.date().isoformat() if value.time() == time() else value.isoformat()
			kind = "date"
		elif isinstance(value, date):
			value, kind = value.isoformat(), "date"
		elif isinstance(value, time):
			value, kind = value.isoformat(), "date"
		if isinstance(value, str) and value.lstrip().startswith("="):
			kind = "f"
		values.append((value, kind))
	while values and values[-1][0] is None:
		values.pop()
	return values


def read(raw, extension):
	if not 0 < len(raw) <= MAX_BYTES:
		raise SpreadsheetError("Загрузите файл размером до 8 МБ.")
	if extension == ".csv":
		return {"CSV": _csv(raw)}
	if extension != ".xlsx":
		raise SpreadsheetError("Поддерживаются XLSX и CSV.")
	_preflight(raw)
	try:
		book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
		try:
			if len(book.sheetnames) > MAX_SHEETS:
				raise SpreadsheetError("Поддерживается до 12 листов Excel.")
			result = {}
			for sheet in book.worksheets:
				sheet.reset_dimensions()
				rows = []
				for index, cells in enumerate(sheet.iter_rows(max_col=MAX_COLS), 1):
					if index > MAX_ROWS:
						raise SpreadsheetError("В книге больше 15 000 строк.")
					rows.append(_row((cell.value, cell.data_type) for cell in cells))
				result[sheet.title] = rows
			return result
		finally:
			book.close()
	except SpreadsheetError:
		raise
	except Exception as exc:
		raise SpreadsheetError("Не удалось прочитать ячейки XLSX. Проверьте структуру книги.") from exc


def _csv(raw):
	try:
		try:
			text = raw.decode("utf-8-sig", errors="strict")
		except UnicodeDecodeError:
			text = raw.decode("cp1251", errors="strict")
		if "\x00" in text:
			raise SpreadsheetError("Сохраните CSV в UTF-8 или Windows-1251.")
		try:
			delimiter = csv.Sniffer().sniff(text[:8192], delimiters=";,\t").delimiter
		except csv.Error:
			delimiter = ";" if ";" in text.partition("\n")[0] else ","
		result = []
		for cells in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True):
			if len(cells) > MAX_COLS or len(result) >= MAX_ROWS:
				raise SpreadsheetError("CSV превышает лимит строк или столбцов.")
			result.append(_row((value if value else None, "s") for value in cells))
		return result
	except (UnicodeError, csv.Error) as exc:
		raise SpreadsheetError("Не удалось прочитать CSV. Проверьте кодировку и разделители.") from exc


def normalized(value):
	return " ".join(str(value).strip().split()).casefold().replace("ё", "е")


def suggest(headers, kind):
	result = {}
	for key, label in SCHEMA[kind][1].items():
		labels = {normalized(x) for x in (label, *ALIASES.get(key, ()))}
		found = [index for index, value in enumerate(headers) if normalized(value) in labels]
		if len(found) == 1:
			result[key] = found[0]
	return result


def describe(book):
	result = []
	for name, rows in book.items():
		header = [str(value or "") for value, _ in rows[0]] if rows else []
		result.append({"name": name, "headers": header, "rows": sum(bool(row) for row in rows[1:]),
			"sample": [[value for value, _ in row] for row in rows[1:5]],
			"suggestions": {kind: suggest(header, kind) for kind in SCHEMA}})
	return result


def workbook(sheets):
	stream = io.BytesIO()
	with xlsxwriter.Workbook(stream, {"constant_memory": True, "strings_to_formulas": False,
		"strings_to_urls": False, "strings_to_numbers": False}) as book:
		header = book.add_format({"bold": True, "bg_color": "#DFEDEB", "font_color": "#183D3A", "text_wrap": True})
		day = book.add_format({"num_format": "dd.mm.yyyy"})
		minute = book.add_format({"num_format": "dd.mm.yyyy hh:mm:ss"})
		cash = book.add_format({"num_format": "#,##0.00"})
		for title, headings, rows in sheets:
			sheet = book.add_worksheet(title)
			sheet.freeze_panes(1, 0)
			for column, heading in enumerate(headings):
				sheet.write_string(0, column, heading, header)
				sheet.set_column(column, column, min(42, max(16, len(heading) + 3)))
			last = 0
			for last, row in enumerate(rows, 1):
				for column, value in enumerate(row):
					if value is None:
						continue
					if isinstance(value, str):
						sheet.write_string(last, column, value[:32767])
					elif isinstance(value, datetime):
						sheet.write_datetime(last, column, value.replace(tzinfo=None), minute)
					elif isinstance(value, date):
						sheet.write_datetime(last, column, value, day)
					elif isinstance(value, (float, Decimal)):
						sheet.write_number(last, column, float(value), cash)
					else:
						sheet.write(last, column, value)
			if len(headings) > 1:
				sheet.autofilter(0, 0, last, len(headings) - 1)
	return stream.getvalue()


def template(example=False):
	fixtures = {
		"products": [
			["000101", "", "Платья", "Лён", "Платье льняное", "44", "Зелёный", "00123456", 3900, "", "", ""],
			["000102", "", "Платья", "Лён", "Платье льняное", "46", "Синий", "", 4100, "", "", ""],
		],
		"stock": [
			["000101", "", "Магазин №1", 2, 1500, date(2026, 1, 12), 1, "", "A-01", ""],
			["000101", "", "Магазин №1", 3, 1700, date(2026, 1, 15), 2, "", "A-02", ""],
			["000102", "", "Магазин №2", 1, 1600, None, 1, "", "B-01", ""],
		],
		"suppliers": [["S-001", "Учебный поставщик", "", "", "", "", "Синтетическая строка"]],
	}
	return workbook([("Инструкция", ["Подготовка файла"], ((line,) for line in INSTRUCTIONS)),
		*((title, list(fields.values()), fixtures[kind] if example else [])
			for kind, (title, fields) in SCHEMA.items())])
