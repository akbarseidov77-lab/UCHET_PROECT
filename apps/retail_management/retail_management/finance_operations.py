"""Authorized finance forms backed by ERPNext invoices, payments, journals and LCVs."""

import base64
import binascii
import json
from pathlib import PurePath


import frappe
from erpnext.stock.doctype.landed_cost_voucher.landed_cost_voucher import get_claimed_landed_cost

from retail_management import finance
from retail_management.cashier import _endpoint, _fail, _fields, _money, _posting_permissions, _text
from retail_management.catalog import _input
from retail_management.purchase_schema import ARCHIVED
from retail_management.purchases import _date, _id, _make_payment, _payment_values, _previous, _remember, _save, _store
from retail_management.store_model import STORE

DEFAULTS = (
	"Аренда помещения", "Заработная плата", "Страховые взносы", "Коммунальные услуги",
	"Интернет и связь", "Транспортные расходы", "Доставка товаров", "Упаковка", "Реклама",
	"Банковские комиссии", "Эквайринг", "Обслуживание кассы", "Программное обеспечение",
	"Хозяйственные расходы", "Ремонт", "Налоги", "Прочие расходы",
)
KINDS = ("Operating", "Tax", "Capitalizable", "Fixed Asset")
MONEY_ACCOUNTS = ("Bank", "Cash")


def _document(doctype, name, company, *, lock=False):
	name = _text(name)
	if not frappe.db.get_value(doctype, {"name": name, "company": company}, "name", for_update=lock):
		_fail("forbidden", "Документ недоступен.", 403)
	return frappe.get_doc(doctype, name, for_update=lock)


def _account(company, name):
	row = frappe.db.get_value("Account", {"name": _text(name), "company": company, "disabled": 0, "is_group": 0},
		["name", "root_type", "account_type", "account_currency"], as_dict=True)
	if not row or row.account_currency != frappe.get_cached_value("Company", company, "default_currency"):
		_fail("configuration", "Выберите действующий счёт организации в её основной валюте.", 409)
	return row


def _category_account(company, name, kind):
	row = _account(company, name)
	adjustment = frappe.get_cached_value("Company", company, "stock_adjustment_account")
	if kind in ("Operating", "Tax"):
		valid = row.root_type == "Expense" and row.account_type != "Cost of Goods Sold" and row.name != adjustment
	elif kind == "Capitalizable":
		valid = row.root_type == "Asset" and row.account_type in (None, "", "Current Asset")
	else:
		valid = row.account_type == "Fixed Asset"
	if not valid:
		_fail("configuration", "Счёт не соответствует классификации расхода.", 409)
	return row


def _center(company, store):
	if store:
		row = _store(company, store, lock=False)
		if not row.active:
			_fail("inactive_store", "Торговая точка архивирована.", 409)
		center = row.cost_center
	else:
		center = frappe.get_cached_value("Company", company, "cost_center")
		if frappe.db.exists(STORE, {"company": company, "cost_center": center}):
			_fail("configuration", "Выберите для организации отдельный центр общих затрат.", 409)
	if not frappe.db.exists("Cost Center", {"name": center, "company": company, "is_group": 0, "disabled": 0}):
		_fail("configuration", "Настройте действующий центр затрат.", 409)
	return center


def _mutate(name, key, operation, data, execute):
	identity = _id(name, key, operation, data, namespace="finance")
	# Serializes financial mutations in a company and makes the replay check a current read.
	frappe.db.get_value("Company", name, "name", for_update=True)
	previous = _previous(identity)
	if previous is not None:
		return previous
	return _remember(identity, json.loads(frappe.as_json(execute())))


def _positive(value):
	amount = _money(value)
	if not amount:
		_fail("invalid_amount", "Укажите положительную сумму.")
	return amount


def _payload(value, fields, *, optional=()):
	required = set(fields.split())
	if not isinstance(value, dict) or set(value) - set(optional) != required:
		_fail("invalid_fields", "Проверьте поля операции.")
	return value


def _service_item(item):
	if not frappe.db.exists("Item", {"name": _text(item), "is_stock_item": 0,
		"is_fixed_asset": 0, "disabled": 0, "is_purchase_item": 1}):
		_fail("invalid_item", "Выберите действующую закупаемую услугу.")
	return item


def _expense(company, data):
	_payload(data, "category store supplier item amount date due_date basis", optional=("attachment",))
	category = _document(finance.CATEGORY, data["category"], company)
	if category.archived:
		_fail("category_archived", "Категория находится в архиве.")
	account = _category_account(company, category.account, category.kind)
	if category.kind == "Fixed Asset":
		_fail("native_workflow", "Покупку основных средств оформите в ERPNext с карточкой актива.")
	supplier = _text(data["supplier"])
	if not frappe.db.exists("Supplier", {"name": supplier, "disabled": 0, ARCHIVED: 0}):
		_fail("invalid_supplier", "Выберите действующего поставщика.")
	posting = _date(data["date"])
	due = posting
	if data["due_date"]:
		try:
			due = frappe.utils.getdate(data["due_date"])
		except (ValueError, frappe.ValidationError):
			_fail("invalid_date", "Проверьте срок оплаты.")
	if due < posting:
		_fail("invalid_date", "Срок оплаты не может предшествовать дате расхода.")
	center = _center(company, data["store"])
	item = _service_item(data["item"])
	amount = _positive(data["amount"])
	basis = _input(data["basis"], 500)
	doc = frappe.new_doc("Purchase Invoice").update({
		"company": company, "supplier": supplier, "set_posting_time": 1, "posting_date": posting,
		"due_date": due, "currency": account.account_currency, "conversion_rate": 1, "update_stock": 0,
		"disable_rounded_total": 1, "cost_center": center, "remarks": basis,
		"retail_expense_category": category.name, "retail_expense_kind": category.kind,
		"retail_finance_common": int(not data["store"]),
	})
	doc.append("items", {"item_code": item, "qty": 1, "rate": amount,
		"expense_account": account.name, "cost_center": center})
	# The simple form handles amounts in base currency without tax schedules or tax templates.
	doc.set("taxes", [])
	doc.set("payment_schedule", [])
	return doc, {"category": category.title, "account": account.name, "amount": amount,
		"date": str(posting), "due_date": str(due), "cost_center": center, "basis": basis}


def _expense_invoice(company, name, *, lock=False):
	doc = _document("Purchase Invoice", name, company, lock=lock)
	if not doc.retail_expense_kind or doc.is_return or doc.update_stock:
		_fail("invalid_expense", "Выберите зарегистрированный расход.")
	return doc


def _submit_expense(company, data):
	_payload(data, "invoice")
	doc = _expense_invoice(company, data["invoice"], lock=True)
	if doc.docstatus:
		_fail("invalid_expense", "Документ уже проведён или отменён.", 409)
	if len(doc.items) != 1 or doc.taxes or doc.currency != frappe.get_cached_value("Company", company, "default_currency"):
		_fail("native_workflow", "Проведите сложный счёт через ERPNext.", 409)
	_category_account(company, doc.items[0].expense_account, doc.retail_expense_kind)
	_save(doc, submit=True)
	return {"doctype": doc.doctype, "name": doc.name, "total": doc.base_grand_total}


def _pay_expense(company, data):
	_payload(data, "invoice payment")
	doc = _expense_invoice(company, data["invoice"], lock=True)
	amount, mode, ref, date = _payment_values(data["payment"])
	payment = _make_payment(doc, amount, mode, ref, date)
	return {"doctype": payment.doctype, "name": payment.name, "invoice": doc.name}


def _save_expense(company, data):
	doc, summary = _expense(company, data)
	_save(doc)
	if doc.taxes or finance.money(doc.base_grand_total) != finance.money(summary["amount"]):
		_fail("native_workflow", "Налоги или корректировки суммы оформите в штатном ERPNext.", 409)
	if data.get("attachment"):
		_attach(doc, data["attachment"])
	return {"doctype": doc.doctype, "name": doc.name, **summary}


def _attach(doc, attachment):
	_payload(attachment, "name content")
	name = _input(attachment["name"], 110)
	content = attachment["content"]
	if not isinstance(content, str) or len(content) > 7_000_000 or name != PurePath(name).name or "\\" in name:
		_fail("invalid_attachment", "Прикрепите файл размером до 5 МБ.")
	try:
		raw = base64.b64decode(content, validate=True)
	except (ValueError, binascii.Error):
		_fail("invalid_attachment", "Не удалось прочитать вложение.")
	signatures = {".pdf": b"%PDF-", ".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff",
		".jpeg": b"\xff\xd8\xff"}
	signature = signatures.get(PurePath(name).suffix.lower())
	if len(raw) > 5_242_880 or not signature or not raw.startswith(signature):
		_fail("invalid_attachment", "Допустимы PDF, PNG и JPEG размером до 5 МБ.")
	with _posting_permissions():
		frappe.get_doc({"doctype": "File", "file_name": name, "content": raw, "is_private": 1,
			"attached_to_doctype": doc.doctype, "attached_to_name": doc.name}).insert()


@_endpoint("GET", sensitive=True)
def attachment(**fields):
	_fields(fields, ("company", "invoice", "file"))
	company = finance.company(fields["company"])
	doc = _expense_invoice(company, fields["invoice"])
	file_name = frappe.db.get_value("File", {"name": _text(fields["file"]), "is_private": 1,
		"attached_to_doctype": doc.doctype, "attached_to_name": doc.name, "file_url": ["like", "/private/files/%"]}, "name")
	if not file_name:
		_fail("forbidden", "Вложение недоступно.", 403)
	file = frappe.get_doc("File", file_name)
	frappe.local.response.update(type="download", filename=file.file_name, filecontent=file.get_content())


def _category(company, data):
	_payload(data, "name title account kind archived")
	kind = data["kind"]
	if kind not in KINDS:
		_fail("invalid_category", "Выберите вид расхода.")
	account = _category_account(company, data["account"], kind)
	title = _input(data["title"], 120)
	if frappe.db.exists(finance.CATEGORY, {"company": company, "title": title, "name": ["!=", data["name"] or ""]}):
		_fail("duplicate_category", "Категория с таким названием уже существует.", 409)
	doc = (_document(finance.CATEGORY, data["name"], company, lock=True)
		if data["name"] else frappe.new_doc(finance.CATEGORY).update({"company": company}))
	if (not doc.is_new() and (doc.kind != kind or doc.account != account.name)
		and frappe.db.exists("Purchase Invoice", {"retail_expense_category": doc.name})):
		_fail("retained_category", "Для другого счёта или вида создайте новую категорию.", 409)
	doc.update({"title": title, "kind": kind, "account": account.name, "archived": int(data["archived"] is True)})
	doc.save(ignore_permissions=True)
	return {"name": doc.name, "title": doc.title}


def _seed_categories(company, data):
	_payload(data, "expense_account tax_account")
	expense = _category_account(company, data["expense_account"], "Operating")
	tax = _category_account(company, data["tax_account"], "Tax")
	existing = set(frappe.get_all(finance.CATEGORY, filters={"company": company}, pluck="title"))
	for title in DEFAULTS:
		if title not in existing:
			kind, account = ("Tax", tax) if title == "Налоги" else ("Operating", expense)
			_category(company, {"name": "", "title": title, "kind": kind, "account": account.name, "archived": False})
	return {"categories": len(DEFAULTS)}


def _journal(company, data, operation):
	_payload(data, "source target amount date basis store fee fee_account")
	source = _account(company, data["source"])
	target = _account(company, data["target"])
	if source.name == target.name:
		_fail("invalid_account", "Выберите два разных счёта.")
	if operation == "contribution":
		valid = source.root_type in ("Equity", "Liability") and source.account_type != "Payable" and target.account_type in MONEY_ACCOUNTS
	elif operation == "withdrawal":
		valid = target.root_type in ("Equity", "Liability") and target.account_type != "Payable" and source.account_type in MONEY_ACCOUNTS
	elif operation == "transfer":
		valid = source.account_type in MONEY_ACCOUNTS and target.account_type in MONEY_ACCOUNTS
	else:
		valid = (source.root_type == "Asset" and source.account_type in ("", None, "Current Asset")
			and target.account_type == "Bank")
	if not valid:
		_fail("invalid_account", "Проверьте назначение счетов операции.", 409)
	amount = _positive(data["amount"])
	fee = _money(data["fee"])
	if fee and (operation != "acquiring" or fee >= amount):
		_fail("invalid_fee", "Комиссия допустима только для эквайринга и должна быть меньше зачисляемой суммы.")
	center = _center(company, data["store"])
	doc = frappe.new_doc("Journal Entry").update({
		"voucher_type": "Journal Entry", "company": company, "posting_date": _date(data["date"]),
		"user_remark": _input(data["basis"], 500), "retail_finance_operation": operation,
	})
	doc.append("accounts", {"account": source.name, "credit_in_account_currency": amount, "cost_center": center})
	doc.append("accounts", {"account": target.name, "debit_in_account_currency": finance.money(amount) - finance.money(fee),
		"cost_center": center})
	if fee:
		account = _category_account(company, data["fee_account"], "Operating")
		doc.append("accounts", {"account": account.name, "debit_in_account_currency": fee, "cost_center": center})
	_save(doc, submit=True)
	return {"doctype": doc.doctype, "name": doc.name}


def _landed_cost(company, data, *, submit=False):
	_payload(data, "invoice receipt amount method date")
	source = _expense_invoice(company, data["invoice"], lock=submit)
	receipt = _document("Purchase Receipt", data["receipt"], company, lock=submit)
	if (source.docstatus != 1 or source.retail_expense_kind != "Capitalizable"
		or len(source.items) != 1 or source.taxes or receipt.docstatus != 1 or receipt.is_return
		or not receipt.items or any(item.is_fixed_asset or item.qty <= 0 for item in receipt.items)):
		_fail("invalid_landed_cost", "Выберите проведённый счёт закупочной услуги и обычное поступление.")
	account = _category_account(company, source.items[0].expense_account, "Capitalizable")
	amount = _positive(data["amount"])
	available = finance.money(source.base_total) - finance.money(get_claimed_landed_cost(source.name, for_update=submit))
	if finance.money(amount) > available:
		_fail("allocation_limit", "Сумма превышает нераспределённый остаток счёта.", 409)
	method = data["method"]
	if method not in ("Amount", "Qty"):
		_fail("invalid_method", "Распределите сумму по стоимости или количеству.")
	date = _date(data["date"])
	if date < max(source.posting_date, receipt.posting_date):
		_fail("invalid_date", "Дата распределения не может предшествовать документам-основаниям.")
	doc = frappe.new_doc("Landed Cost Voucher").update({
		"company": company, "posting_date": date, "distribute_charges_based_on": method,
	})
	doc.append("purchase_receipts", {"receipt_document_type": "Purchase Receipt", "receipt_document": receipt.name})
	doc.append("vendor_invoices", {"vendor_invoice": source.name, "amount": amount})
	doc.append("taxes", {"expense_account": account.name, "description": source.name,
		"amount": amount, "exchange_rate": 1})
	if submit:
		_save(doc, submit=True)
	else:
		with _posting_permissions():
			doc.validate()
	lines = [{"item": row.item_code, "current": finance.money(row.amount), "charge": finance.money(row.applicable_charges),
		"total": finance.money(finance.number(row.amount) + finance.number(row.applicable_charges))} for row in doc.items]
	return {"doctype": doc.doctype, "name": doc.name, "source": source.name, "receipt": receipt.name,
		"amount": amount, "available_before": available, "lines": lines}


@_endpoint("POST", sensitive=True)
def preview(**fields):
	_fields(fields, ("company", "operation", "data"))
	name = finance.company(fields["company"])
	operation = fields["operation"]
	if operation == "expense":
		return _expense(name, fields["data"])[1]
	if operation == "landed_cost":
		return _landed_cost(name, fields["data"])
	_fail("invalid_operation", "Операция недоступна для просмотра.")


@_endpoint("POST", retry=True, sensitive=True)
def post(**fields):
	_fields(fields, ("company", "operation", "key", "data"))
	name = finance.company(fields["company"])
	operation, data = fields["operation"], fields["data"]
	actions = {"expense": _save_expense, "submit_expense": _submit_expense, "pay_expense": _pay_expense,
		"category": _category, "seed_categories": _seed_categories}
	if operation in actions:
		execute = lambda: actions[operation](name, data)
	elif operation == "landed_cost":
		execute = lambda: _landed_cost(name, data, submit=True)
	elif operation in ("contribution", "withdrawal", "transfer", "acquiring"):
		execute = lambda: _journal(name, data, operation)
	else:
		_fail("invalid_operation", "Выберите финансовую операцию.")
	return _mutate(name, fields["key"], operation, data, execute)


@_endpoint("GET", sensitive=True)
def options(**fields):
	_fields(fields, ("company",))
	allowed = finance.companies()
	name = finance.company(fields["company"]) if fields["company"] else allowed[0]
	currency = frappe.get_cached_value("Company", name, "default_currency")
	accounts = frappe.get_all("Account", filters={"company": name, "is_group": 0, "disabled": 0,
		"account_currency": currency}, fields=["name", "root_type", "account_type"], order_by="name")
	expenses = frappe.get_all("Purchase Invoice", filters={"company": name, "retail_expense_kind": ["!=", ""],
		"is_return": 0}, fields=["name", "posting_date", "supplier", "docstatus", "base_grand_total",
		"outstanding_amount", "remarks", "retail_expense_category", "retail_expense_kind", "claimed_landed_cost_amount", "modified"],
		order_by="posting_date desc, name desc", limit=200)
	modes = frappe.get_all("Mode of Payment Account", filters={"company": name, "parenttype": "Mode of Payment",
		"default_account": ["in", [row.name for row in accounts if row.account_type in MONEY_ACCOUNTS]]},
		pluck="parent")
	return {"companies": allowed, "company": name, "currency": currency, "today": finance.today(),
		"stores": frappe.get_all(STORE, filters={"company": name}, fields=["name", "store_name", "active"],
			order_by="store_name"),
		"categories": frappe.get_all(finance.CATEGORY, filters={"company": name},
			fields=["name", "title", "account", "kind", "archived"], order_by="title"),
		"supplier_options": frappe.get_all("Supplier", filters={"disabled": 0, ARCHIVED: 0}, pluck="name", order_by="name"),
		"service_options": frappe.get_all("Item", filters={"disabled": 0, "is_stock_item": 0,
			"is_fixed_asset": 0, "is_purchase_item": 1}, pluck="name", order_by="name"),
		"receipts": frappe.get_all("Purchase Receipt", filters={"company": name, "docstatus": 1, "is_return": 0},
			pluck="name", order_by="posting_date desc, name desc", limit=200),
		"modes": frappe.get_all("Mode of Payment", filters={"enabled": 1, "name": ["in", list(set(modes))]},
			pluck="name", order_by="name"),
		"accounts": accounts, "expenses": expenses}


@_endpoint("GET", sensitive=True)
def detail(**fields):
	_fields(fields, ("company", "doctype", "name"))
	name = finance.company(fields["company"])
	dt = fields["doctype"]
	if dt not in ("Purchase Invoice", "Purchase Receipt", "Sales Invoice", "Payment Entry",
		"Journal Entry", "Stock Entry", "Stock Reconciliation", "Landed Cost Voucher"):
		_fail("invalid_document", "Вид документа недоступен.")
	doc = _document(dt, fields["name"], name)
	if doc.docstatus != 1 and not (dt == "Purchase Invoice" and doc.retail_expense_kind):
		_fail("invalid_document", "Документ недоступен.")
	entries = frappe.get_all("GL Entry", filters={"company": name, "voucher_type": dt,
		"voucher_no": doc.name, "is_cancelled": 0}, fields=["account", "cost_center", "debit", "credit"],
		order_by="account, name")
	refs = []
	if dt in ("Purchase Invoice", "Sales Invoice"):
		child = frappe.qb.DocType("Payment Entry Reference")
		payment = frappe.qb.DocType("Payment Entry")
		refs = (frappe.qb.from_(child).join(payment).on(payment.name == child.parent)
			.select(payment.name, payment.posting_date, child.allocated_amount)
			.where((payment.company == name) & (payment.docstatus == 1)
				& (child.reference_doctype == dt) & (child.reference_name == doc.name)).run(as_dict=True))
	files = frappe.get_all("File", filters={"is_private": 1, "attached_to_doctype": dt,
		"attached_to_name": doc.name, "file_url": ["like", "/private/files/%"]}, fields=["name", "file_name"]) if (
			dt == "Purchase Invoice" and doc.retail_expense_kind) else []
	return {"doctype": dt, "name": doc.name, "date": doc.get("posting_date"), "status": doc.docstatus,
		"files": files,
		"basis": doc.get("remarks") or doc.get("user_remark"), "total": doc.get("base_grand_total"),
		"outstanding": doc.get("outstanding_amount"), "accounts": entries, "payments": refs,
		"source": doc.get("return_against"), "author": doc.owner,
		"native": frappe.has_permission(dt, "read", doc=doc)}
