"""Normalize the workbook, match catalog identities and validate a dry run."""

import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import frappe
from frappe.query_builder import Criterion

from retail_management import barcodes, catalog, finance, inventory
from retail_management.barcode_schema import INTERNAL
from retail_management.cashier import _fail, _hash
from retail_management.catalog_schema import ALIASES, ARCHIVED, LEGACY, SEASON
from retail_management.excel_files import SCHEMA, normalized
from retail_management.excel_schema import CODE
from retail_management.store_model import STORE

MODES = {"catalog", "opening", "update"}
IDENTIFIERS = {"source", "sku", "codes", "lot", "phone"}
MAX_LAYERS = 50


class RowError(ValueError):
	def __init__(self, key, message, fix):
		super().__init__(message)
		self.key = key
		self.fix = fix


def problem(key, message, fix):
	raise RowError(key, message, fix)


def _text(value):
	if value is None:
		return ""
	return " ".join(str(value).strip().split())


def _amount(value, key, *, optional=False, whole=False):
	if not value and optional:
		return None
	try:
		number = Decimal(value.replace(" ", "").replace(",", "."))
	except (InvalidOperation, ValueError):
		problem(key, "Неверное или пустое число.", "Укажите числовое значение.")
	if not number.is_finite() or not 0 <= number <= (1_000_000 if whole else 100_000_000):
		problem(key, "Число выходит за допустимый диапазон.", "Укажите неотрицательное значение.")
	if whole:
		if number != number.to_integral_value():
			problem(key, "Количество или номер слоя должны быть целыми.", "Укажите целое число.")
		return int(number)
	if number != number.quantize(Decimal(".01")) or not number:
		problem(key, "Значение должно быть положительным с точностью до копейки.", "Проверьте сумму.")
	return str(number.quantize(Decimal(".01")))


def _day(value, key, *, optional=False):
	if optional and not value:
		return ""
	try:
		day = (datetime.strptime(value, "%d.%m.%Y").date()
			if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}", value) else date.fromisoformat(value))
	except (TypeError, ValueError):
		problem(key, "Неправильная или пустая дата.", "Введите дату ДД.ММ.ГГГГ или дату Excel.")
	if day > finance.today():
		problem(key, "Дата находится в будущем.", "Укажите фактическую дату.")
	return day.isoformat()


def _hint(row, error, issues, level="Ошибка"):
	issues.append({"sheet": row["sheet"], "row": row["line"],
		"column": row["headings"].get(error.key) or SCHEMA[row["kind"]][1].get(error.key, error.key),
		"value": row["original"].get(error.key, ""), "message": str(error), "fix": error.fix, "level": level})


def config_for(raw, book):
	keys = {"mode", "store", "price_list", "date", "maps", "allow_prices", "allow_order", "allow_numeric"}
	if not isinstance(raw, dict) or set(raw) != keys or raw["mode"] not in MODES or not isinstance(raw["maps"], dict):
		_fail("invalid_mapping", "Проверьте режим и настройки сопоставления.")
	if any(type(raw[key]) is not bool for key in ("allow_prices", "allow_order", "allow_numeric")):
		_fail("invalid_mapping", "Проверьте подтверждения владельца.")
	if any(not isinstance(raw[key], str) or len(raw[key]) > 140 for key in ("store", "price_list", "date")):
		_fail("invalid_mapping", "Проверьте склад, прайс-лист и дату среза.")
	maps = raw["maps"]
	if not maps or set(maps) - set(SCHEMA) or (raw["mode"] == "opening") != ("stock" in maps):
		_fail("invalid_mapping", "Выберите листы согласно режиму. Начальный ввод требует листа остатков.")
	used = set()
	for kind, spec in maps.items():
		if (not isinstance(spec, dict) or set(spec) != {"sheet", "columns"}
			or not isinstance(spec["sheet"], str) or spec["sheet"] not in book or spec["sheet"] in used):
			_fail("invalid_mapping", "Назначьте каждому типу отдельный лист.")
		used.add(spec["sheet"])
		rows = book[spec["sheet"]]
		columns = spec["columns"]
		if (not rows or not isinstance(columns, dict) or not columns or set(columns) - set(SCHEMA[kind][1])
			or any(type(x) is not int or not 0 <= x < len(rows[0]) for x in columns.values())
			or len(set(columns.values())) != len(columns)):
			_fail("invalid_mapping", "Назначьте неповторяющиеся столбцы с заполненными заголовками.")
	try:
		day = _day(raw["date"], "date") if raw["mode"] == "opening" else ""
	except RowError as exc:
		_fail("invalid_date", str(exc))
	return {**raw, "date": day}


def _required(row, key):
	if not row.get(key):
		problem(key, "Поле обязательно.", "Заполните исходную строку и загрузите её повторно.")


def _normalize_data(kind, data, config):
	limits = {"source": 100, "sku": 140, "model": 140, "title": 120, "category": 120, "size": 60,
		"color": 60, "brand": 100, "season": 100, "comment": 500, "store": 140, "supplier": 140,
		"lot": 100, "person": 140, "phone": 140, "city": 140, "address": 140, "codes": 1830}
	for key, value in data.items():
		if len(value) > limits.get(key, 100):
			problem(key, "Значение слишком длинное.", "Сократите текст.")
	if kind == "products":
		_required(data, "source")
		data["codes"] = sorted(set(part.strip() for part in data["codes"].split(";") if part.strip()))
		if len(data["codes"]) > 30 or any(not barcodes.valid_code(code, "Code 128") for code in data["codes"]):
			problem("codes", "Штрихкоды имеют неверный формат.", "Укажите до 30 допустимых кодов через точку с запятой.")
		data["price"] = _amount(data["price"], "price", optional=True)
	elif kind == "stock":
		if not (data["sku"] or data["source"]):
			_required(data, "source")
		data["qty"] = _amount(data["qty"], "qty", whole=True)
		data["cost"] = _amount(data["cost"], "cost", optional=not data["qty"])
		data["order"] = _amount(data["order"], "order", optional=True, whole=True)
		data["original_date"] = _day(data["original_date"], "original_date", optional=True)
		if data["original_date"] and data["original_date"] > config["date"]:
			problem("original_date", "Поступление позже начального среза.", "Проверьте даты.")
		if data["order"] == 0:
			problem("order", "Номер слоя начинается с единицы.", "Пронумеруйте слои в порядке поступления.")
	else:
		_required(data, "source")
		_required(data, "title")
		if bool(data["city"]) != bool(data["address"]):
			problem("address", "Город и адрес указываются вместе.", "Заполните оба поля или оставьте их пустыми.")
	return data


def normalize(book, config):
	rows, issues = defaultdict(list), []
	for kind, spec in config["maps"].items():
		sheet = book[spec["sheet"]]
		columns = spec["columns"]
		for line, cells in enumerate(sheet[1:], 2):
			if not cells:
				continue
			extracted = {key: cells[index] if index < len(cells) else (None, "n") for key, index in columns.items()}
			original = {key: _text(extracted.get(key, (None, "n"))[0]) for key in SCHEMA[kind][1]}
			row = {"kind": kind, "sheet": spec["sheet"], "line": line, "original": original,
				"headings": {key: _text(sheet[0][index][0]) for key, index in columns.items()}}
			skipped = False
			for key, (value, cell_type) in extracted.items():
				if cell_type in ("f", "e"):
					_hint(row, RowError(key, "Формула или ошибка Excel в ячейке.", "Вставьте проверенное значение вместо формулы."), issues)
					skipped = True
				elif key in IDENTIFIERS and value is not None and cell_type == "n":
					unsafe = not isinstance(value, (int, float)) or abs(value) >= 10 ** 15 or value != int(value)
					level = "Ошибка" if unsafe or not config["allow_numeric"] else "Предупреждение"
					_hint(row, RowError(key, "Идентификатор сохранён как число. Excel мог потерять нули или точность.",
						"Сверьте с источником и вводите идентификаторы как текст."), issues, level)
					skipped |= level == "Ошибка"
					if not unsafe:
						original[key] = str(int(value))
			if skipped:
				continue
			try:
				row["data"] = _normalize_data(kind, dict(original), config)
				rows[kind].append(row)
			except RowError as exc:
				_hint(row, exc, issues)
	fingerprint = _hash([config["mode"], config["store"], config["price_list"], config["date"],
		sorted((kind, sorted(_hash(data["data"]) for data in items)) for kind, items in rows.items())])
	return rows, issues, fingerprint


def _lookup(rows, keys):
	results = defaultdict(list)
	for row in rows:
		results[tuple(normalized(row[key]) for key in keys)].append(row)
	return results


def _one(index, key, column, text):
	rows = index[key]
	if len(rows) > 1:
		problem(column, text, "Укажите точный идентификатор в таблице.")
	return rows[0] if rows else None


def reference_state(company, rows, config):
	stores = frappe.get_all(STORE, filters={"company": company},
		fields=["name", "store_name", "warehouse", "cost_center", "active", "modified"])
	warehouses = frappe.get_all("Warehouse", filters={"company": company,
		"name": ["in", [store.warehouse for store in stores]]}, fields=["name", "disabled", "is_group", "modified"])
	centers = frappe.get_all("Cost Center", filters={"company": company,
		"name": ["in", [store.cost_center for store in stores]]}, fields=["name", "disabled", "is_group", "modified"])
	groups = frappe.get_all("Item Group", fields=["name", "parent_item_group", ARCHIVED, "modified"])
	models = frappe.get_all("Item", filters={"has_variants": 1}, fields=["name", "item_name", "item_group", ARCHIVED,
		"disabled", "modified"])
	codes = {row["data"].get("sku") or "" for items in rows.values() for row in items}
	sources = {normalized(row["data"]["source"]) for items in rows.values() for row in items if row["data"].get("source")}
	aliases = frappe.get_all(CODE, filters={"company": company, "source_code": ["in", list(sources)]},
		fields=["kind", "source_code", "target"])
	model_labels = {normalized(row["data"]["model"]) for row in rows["products"] if row["data"]["model"]}
	model_ids = [row.name for row in models if normalized(row.name) in model_labels or normalized(row.item_name) in model_labels]
	checked_codes = {code for row in rows["products"] for code in row["data"]["codes"]}
	barcode_rows = frappe.get_all("Item Barcode", filters={"barcode": ["in", list(checked_codes)]},
		fields=["barcode", "parent", INTERNAL])
	ids = (codes | {r.target for r in aliases if r.kind == "Item"} | {r.parent for r in barcode_rows}
		| {row["data"]["source"] for kind in ("products", "stock") for row in rows[kind] if row["data"]["source"]})
	ids.discard("")
	item = frappe.qb.DocType("Item")
	item_inputs = []
	if ids:
		item_inputs.append(item.name.isin(list(ids)) | item[LEGACY].isin(list(ids)))
	if model_ids:
		item_inputs.append(item.variant_of.isin(model_ids))
	items = (frappe.qb.from_(item).select(item.name, item.item_name, item.item_group, item.variant_of, item.stock_uom,
		item.is_stock_item, item.has_variants, item.disabled, item.valuation_method, item.has_batch_no, item.has_serial_no,
		item[ARCHIVED], item[LEGACY], item[SEASON], item.brand, item.modified)
		.where(Criterion.any(item_inputs)).run(as_dict=True)) if item_inputs else []
	item_names = [r.name for r in items]
	attrs = catalog._attributes(item_names)
	price_lists = {r.name: r.currency for r in catalog._lists(company)}
	prices = []
	if config["price_list"] and item_names:
		prices = frappe.get_all("Item Price", filters={"item_code": ["in", item_names],
			"price_list": config["price_list"]}, fields=["name", "item_code", "uom", "price_list_rate",
			"valid_from", "valid_upto", "retail_seasonal_basis", "modified", "customer", "supplier", "packing_unit", "batch_no"])
	movements = []
	if rows["stock"] and item_names:
		movements = frappe.get_all(inventory.LEDGER, filters={"warehouse": ["in", [r.warehouse for r in stores]],
			"item_code": ["in", item_names]}, fields=["warehouse", "item_code"], distinct=True)
	supplier_labels = {r["data"]["title"] for r in rows["suppliers"]}
	supplier_names = {r.target for r in aliases if r.kind == "Supplier"}
	supplier = frappe.qb.DocType("Supplier")
	supplier_inputs = []
	if supplier_labels:
		supplier_inputs.append(supplier.supplier_name.isin(list(supplier_labels)))
	if supplier_names:
		supplier_inputs.append(supplier.name.isin(list(supplier_names)))
	supplier_rows = (frappe.qb.from_(supplier).select(supplier.name, supplier.supplier_name,
		supplier.modified, supplier.disabled).where(Criterion.any(supplier_inputs)).run(as_dict=True)) if supplier_inputs else []
	return {"company_valuation": frappe.get_cached_value("Company", company, "valuation_method"),
		"stores": stores, "warehouses": warehouses, "centers": centers, "groups": groups,
		"models": [r for r in models if r.name in model_ids], "items": items, "attrs": attrs, "prices": prices,
		"price_lists": price_lists, "aliases": aliases, "movements": movements, "barcodes": barcode_rows,
		"suppliers": supplier_rows}


def _state_hash(state):
	# Sort the projection rather than relying on the database return order.
	return _hash({key: sorted(frappe.as_json(row, indent=None) for row in value) if isinstance(value, list)
		else frappe.as_json(value, indent=None) for key, value in state.items()})


def _attributes(state, item):
	values = state["attrs"].get(item.name, {})
	return tuple(next((normalized(values[attr]) for attr in group if attr in values), "") for group in ALIASES)


class Plan:
	def __init__(self, state, config, issues):
		self.state, self.config, self.issues = state, config, issues
		self.items = _lookup(state["items"], ("name",))
		self.legacy = _lookup([row for row in state["items"] if row[LEGACY]], (LEGACY,))
		self.groups = _lookup(state["groups"], ("name",))
		self.aliases = {(r.kind, r.source_code): r.target for r in state["aliases"]}
		self.models = defaultdict(list)
		for row in state["models"]:
			for key in {normalized(row.name), normalized(row.item_name)}:
				self.models[(normalized(row.item_group), key)].append(row)
		self.variants = defaultdict(list)
		for row in state["items"]:
			if row.variant_of:
				self.variants[(row.variant_of, *_attributes(state, row))].append(row)
		self.price_rows = defaultdict(list)
		for row in state["prices"]:
			if (not row.retail_seasonal_basis and not (row.customer or row.supplier or row.batch_no)
				and (not row.valid_from or row.valid_from <= finance.today())
				and (not row.valid_upto or row.valid_upto >= finance.today())):
				self.price_rows[row.item_code].append(row)
		self.codes = {normalized(row.barcode): row for row in state["barcodes"]}
		self.used_codes = {}
		self.catalog = {}
		self.seen = set()
		self.stock = defaultdict(list)
		self.suppliers = {}
		self.events = []
		self.movements = {(r.warehouse, r.item_code) for r in state["movements"]}
		self.stores = _lookup(state["stores"], ("name",))
		self.store_labels = _lookup(state["stores"], ("store_name",))
		self.warehouses = {r.name: r for r in state["warehouses"]}
		self.centers = {r.name: r for r in state["centers"]}

	def existing(self, data):
		source = normalized(data.get("source"))
		alias = self.aliases.get(("Item", source))
		direct = _one(self.items, (source,), "source", "Исходный артикул неоднозначен.")
		legacy = _one(self.legacy, (source,), "source", "Старый артикул имеет несколько совпадений.")
		name = data.get("sku")
		targets = {x for x in (name, alias, direct.name if direct else None, legacy.name if legacy else None) if x}
		if len({normalized(x) for x in targets}) > 1:
			problem("sku", "Исходный артикул и артикул программы относятся к разным товарам.",
				"Проверьте соответствие старых артикулов.")
		if not targets:
			return None
		item = _one(self.items, (normalized(next(iter(targets))),), "sku", "Артикул неоднозначен.")
		if not item or item.has_variants or not item.is_stock_item or item.disabled or item[ARCHIVED]:
			problem("sku", "Действующий складской вариант не найден.", "Укажите артикул действующего варианта.")
		return item

	def product(self, row):
		data = row["data"]
		source = normalized(data["source"])
		if source in self.catalog:
			problem("source", "Обнаружен повтор исходного артикула.", "Оставьте одну строку каталога для артикула.")
		item = self.existing(data)
		group = _one(self.groups, (normalized(data["category"]),), "category", "Название категории неоднозначно.")
		if group and group[ARCHIVED]:
			problem("category", "Категория в архиве.", "Выберите действующую категорию.")
		if group:
			data = {**data, "category": group.name}
		if item:
			if data["category"] and normalized(item.item_group) != normalized(data["category"]):
				problem("category", "Категория существующего варианта отличается.", "Измените категорию отдельно в каталоге.")
			if any(data[key] and normalized(data[key]) != actual
				for key, actual in zip(("size", "color"), _attributes(self.state, item), strict=True)):
				problem("size", "Размер или цвет не совпадают с существующим вариантом.", "Исправьте сопоставление артикула.")
			if data["model"]:
				model = _one(self.models, (normalized(item.item_group), normalized(data["model"])), "model", "Неоднозначная модель.")
				if not model or item.variant_of != model.name:
					problem("model", "Модель не совпадает с существующим вариантом.", "Укажите исходную модель товара.")
			target = item.name
			model_name = item.variant_of
		else:
			if self.config["mode"] == "update":
				problem("sku", "Режим обновления требует существующий артикул.", "Укажите артикул программы.")
			for key in ("category", "model", "size", "color"):
				_required(data, key)
			model = _one(self.models, (normalized(data["category"]), normalized(data["model"])), "model",
				"Обнаружены несколько одноимённых моделей в категории.")
			if model and (model.disabled or model[ARCHIVED]):
				problem("model", "Модель в архиве или отключена.", "Выберите активную модель.")
			if model and self.variants[(model.name, normalized(data["size"]), normalized(data["color"]))]:
				problem("sku", "Вариант этой модели, размера и цвета уже существует.",
					"Подтвердите совпадение: укажите артикул программы.")
			target = "new:" + _hash([normalized(data[key]) for key in ("category", "model", "size", "color")])
			model_name = model.name if model else None
			if target in self.seen:
				problem("size", "Две строки создают один и тот же вариант.", "Объедините строки или подтвердите существующий артикул.")
		for code in data["codes"]:
			original = self.codes.get(normalized(code))
			if original and original.parent != target:
				problem("codes", "Штрихкод уже принадлежит другому товару.", "Проверьте артикул и принадлежность штрихкода.")
			if not original and barcodes.INTERNAL_PATTERN.fullmatch(code):
				problem("codes", "Код относится к диапазону внутренних штрихкодов.", "Используйте штатную генерацию после импорта.")
			if self.used_codes.get(normalized(code), target) != target:
				problem("codes", "Штрихкод повторён у разных артикулов.", "Укажите код только у его владельца.")
		price = data["price"]
		if price and self.config["price_list"] not in self.state["price_lists"]:
			problem("price", "Не выбран доступный розничный прайс-лист.", "Выберите прайс-лист указанной организации.")
		price_rows = [r for r in self.price_rows[target] if not item or
			(r.uom in ("", None, item.stock_uom) and (r.packing_unit or 0) <= 1)]
		if price and len(price_rows) > 1:
			problem("price", "У артикула несколько действующих постоянных цен.", "Устраните конфликт в прайс-листе.")
		change = bool(price and price_rows and finance.money(price_rows[0].price_list_rate) != Decimal(price))
		if change and not self.config["allow_prices"]:
			problem("price", "Розничная цена отличается от действующей.", "Подтвердите изменение цен и повторите проверку.")
		if target in self.seen:
			previous = next(r for r in self.catalog.values() if r["target"] == target)
			if not data["sku"] and ("Item", source) not in self.aliases:
				problem("sku", "Несколько старых кодов указывают на один товар.", "Укажите артикул программы для каждой строки.")
			if any(data[k] and previous[k] and data[k] != previous[k] for k in ("price", "title", "brand", "season")):
				problem("sku", "Для одного товара заданы разные изменения.", "Согласуйте цену и свойства товара.")
		for code in data["codes"]:
			self.used_codes[normalized(code)] = target
		self.seen.add(target)
		self.catalog[source] = {**data, "target": target, "model_id": model_name,
			"new_codes": [code for code in data["codes"] if normalized(code) not in self.codes]}
		action = ("Создать" if item is None else "Обновить" if
			self.config["mode"] == "update" or change or self.catalog[source]["new_codes"] else "Сопоставить")
		self.event(row, action, target if item else data["source"])

	def stock_row(self, row):
		data = row["data"]
		store_name = data["store"] or self.config["store"]
		if not store_name:
			problem("store", "Торговая точка не задана.", "Укажите магазин в строке или настройке задания.")
		store = (_one(self.stores, (normalized(store_name),), "store", "Торговая точка неоднозначна.")
			or _one(self.store_labels, (normalized(store_name),), "store", "Названия точек совпадают."))
		if not store or not store.active:
			problem("store", "Торговая точка неизвестна, закрыта или относится к другой организации.", "Выберите действующую точку.")
		warehouse, center = self.warehouses.get(store.warehouse), self.centers.get(store.cost_center)
		if (not warehouse or warehouse.disabled or warehouse.is_group or not center or center.disabled or center.is_group):
			problem("store", "Склад или центр затрат точки настроен неверно.", "Проверьте настройки магазина.")
		imported = self.catalog.get(normalized(data["source"]))
		item = self.existing(data) if (not imported or data["sku"]) else None
		if imported and item and imported["target"] != item.name:
			problem("sku", "Артикулы на двух листах расходятся.", "Сопоставьте один вариант в каталоге и остатках.")
		target = imported["target"] if imported else item.name if item else None
		if not target:
			problem("sku", "Товар отсутствует в каталоге и на листе «Товары».", "Добавьте карточку или укажите существующий артикул.")
		if not data["qty"]:
			self.event(row, "Пропустить нулевой остаток", target, store.name)
			return
		item_info = item or _one(self.items, (normalized(target),), "sku", "Артикул неоднозначен.")
		if (store.warehouse, target) in self.movements:
			problem("sku", "По товару уже есть движения на этом складе.", "Используйте штатную инвентаризацию.")
		if item_info and (item_info.has_batch_no or item_info.has_serial_no or
			(item_info.valuation_method or self.state["company_valuation"]) != "FIFO"):
			problem("sku", "Для товара настроены серии, партии или оценка вне FIFO.", "Используйте штатный ввод ERPNext.")
		self.stock[(store.name, target)].append({"row": row, "data": data, "warehouse": store.warehouse})

	def supplier(self, row):
		data = row["data"]
		source = normalized(data["source"])
		if source in self.suppliers:
			problem("source", "Исходный код поставщика повторяется.", "Оставьте одну строку поставщика.")
		targets = [r for r in self.state["suppliers"] if normalized(r.supplier_name) == normalized(data["title"])
			or r.name == self.aliases.get(("Supplier", source))]
		if len(targets) > 1 or (targets and (targets[0].disabled or normalized(targets[0].supplier_name) != normalized(data["title"]))):
			problem("title", "Неоднозначный или отключённый поставщик.", "Проверьте название и исходный код.")
		target = targets[0].name if targets else None
		self.suppliers[source] = {**data, "target": target}
		self.event(row, "Сопоставить поставщика" if target else "Создать поставщика", target or data["title"])

	def event(self, row, action, target, store=""):
		self.events.append({"sheet": row["sheet"], "row": row["line"], "action": action, "target": target,
			"store": store, "qty": row["data"].get("qty"), "cost": row["data"].get("cost"),
			"price": row["data"].get("price"), "codes": "; ".join(row["data"].get("codes", [])), "original": row["original"]})

	def layers(self):
		grouped = []
		for (store, sku), cells in sorted(self.stock.items()):
			try:
				sorted_cells = self._ordered(cells)
			except RowError as exc:
				for cell in cells:
					_hint(cell["row"], exc, self.issues)
				continue
			grouped.append({"store": store, "sku": sku, "warehouse": sorted_cells[0]["warehouse"],
				"layers": [cell["data"] for cell in sorted_cells]})
			for cell in sorted_cells:
				self.event(cell["row"], "Ввести слой", sku, store)
		return grouped

	def _ordered(self, cells):
		if len(cells) > MAX_LAYERS:
			problem("order", "Больше 50 слоёв для товара в одном магазине.", "Проверьте данные партии.")
		orders = [cell["data"]["order"] for cell in cells]
		lots = [normalized(cell["data"]["lot"]) for cell in cells if cell["data"]["lot"]]
		if len(set(lots)) != len(lots) or len({x for x in orders if x is not None}) != sum(x is not None for x in orders):
			problem("order", "Номер слоя или партии повторяется.", "Задайте отдельные номера для разных партий.")
		if len(cells) > 1 and None in orders:
			dates = [cell["data"]["original_date"] for cell in cells]
			if all(dates) and len(dates) == len(set(dates)) and all(x is None for x in orders):
				return sorted(cells, key=lambda cell: cell["data"]["original_date"])
			if not self.config["allow_order"] or any(x is not None for x in orders):
				problem("order", "Порядок FIFO не подтверждён или задан частично.",
					"Заполните порядок всех слоёв или подтвердите порядок строк.")
			for cell in cells:
				_hint(cell["row"], RowError("order", "Используется подтверждённый порядок строк.",
					"При наличии точной очереди укажите номера слоёв."), self.issues, "Предупреждение")
			result = sorted(cells, key=lambda cell: cell["row"]["line"])
		else:
			result = sorted(cells, key=lambda cell: cell["data"]["order"] or 1)
		known = [cell["data"]["original_date"] for cell in result if cell["data"]["original_date"]]
		if known != sorted(known):
			problem("original_date", "Порядок партий расходится с датами поступления.", "Согласуйте даты и очередь FIFO.")
		for cell in result:
			if not cell["data"]["original_date"]:
				_hint(cell["row"], RowError("original_date", "Возраст запаса останется неизвестным.",
					"Укажите дату только при наличии подтверждения."), self.issues, "Информация")
		return result


def build(company, rows, config, issues):
	state = reference_state(company, rows, config)
	plan = Plan(state, config, issues)
	for kind, process in (("products", plan.product), ("suppliers", plan.supplier), ("stock", plan.stock_row)):
		for row in rows[kind]:
			try:
				process(row)
			except RowError as exc:
				_hint(row, exc, issues)
	groups = plan.layers()
	products = list(plan.catalog.values())
	targets = {row["target"]: row for row in products}
	totals = defaultdict(lambda: {"qty": 0, "cost": Decimal(0), "retail": Decimal(0), "unpriced_qty": 0})
	for group in groups:
		outlet = totals[group["store"]]
		price = targets.get(group["sku"], {}).get("price")
		if not price:
			current = plan.price_rows[group["sku"]]
			price = current[0].price_list_rate if len(current) == 1 else None
		for layer in group["layers"]:
			outlet["qty"] += layer["qty"]
			outlet["cost"] += Decimal(layer["cost"]) * layer["qty"]
			if price:
				outlet["retail"] += finance.number(price) * layer["qty"]
			else:
				outlet["unpriced_qty"] += layer["qty"]
	new = [r for r in targets.values() if r["target"].startswith("new:")]
	return {"products": products, "suppliers": list(plan.suppliers.values()), "stock": groups,
		"events": plan.events, "issues": issues, "state": _state_hash(state),
		"summary": {"rows": len(plan.events) + len({(x["sheet"], x["row"]) for x in issues if x["level"] == "Ошибка"}),
			"sku": len(set(targets) | {g["sku"] for g in groups}), "new_variants": len(new),
			"matched": len(targets) - len(new), "new_categories": len({r["category"] for r in new
				if not plan.groups[(normalized(r["category"]),)]}), "suppliers": len(plan.suppliers),
			"new_models": len({(normalized(r["category"]), normalized(r["model"])) for r in new if not r["model_id"]}),
			"barcodes": len(set(code for row in products for code in row["new_codes"])),
			"qty": sum(x["qty"] for x in totals.values()), "cost": sum(x["cost"] for x in totals.values()),
			"retail": sum(x["retail"] for x in totals.values()), "unpriced_qty": sum(x["unpriced_qty"] for x in totals.values()),
			"stores": [{"store": store, **values} for store, values in sorted(totals.items())]}}
