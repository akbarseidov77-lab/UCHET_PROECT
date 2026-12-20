"""Delegated management of cashier accounts. Business scope is assigned by a system administrator."""

from collections import defaultdict
from functools import partial

import frappe
from frappe.sessions import get_sessions_to_clear
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import get_payments, get_session_invoices
from frappe.utils import now_datetime, validate_email_address
from frappe.utils.password import remove_encrypted_password

from retail_management.cashier import _endpoint, _fail, _fields, _hash, _posting_permissions, _text
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.localization import OWNER_ROLE
from retail_management.staff_schema import OUTLET_FIELD

EVENT = "Retail Staff Event"


def _companies():
	user = frappe.session.user
	if (user in ("Guest", "Administrator") or OWNER_ROLE not in frappe.get_roles(user)
		or not frappe.db.get_value("User", user, "enabled")):
		_fail("forbidden", "Раздел доступен только владельцу магазина.", 403)
	companies = frappe.get_all("User Permission", filters={"user": user, "allow": "Company",
		"apply_to_all_doctypes": 1}, pluck="for_value")
	if not companies:
		_fail("forbidden", "Администратор должен назначить владельцу организацию.", 403)
	return companies


def _assignments(user):
	names = frappe.get_all("POS Profile User", filters={"user": user, "parenttype": "POS Profile"}, pluck="parent")
	return frappe.get_all("POS Profile", filters={"name": ["in", names]},
		fields=["name", "company", "warehouse", "disabled", OUTLET_FIELD])


def _snapshot(user, profile):
	return {"name": user.full_name, "enabled": bool(user.enabled), "role": CASHIER_ROLE,
		"outlet": profile.get(OUTLET_FIELD) or profile.name}


def _authorize_target(user, companies, *, lock=False):
	if user in (frappe.session.user, "Administrator", "Guest") or not frappe.db.get_value(
		"User", user, "name", for_update=lock
	):
		_fail("forbidden", "Учётная запись недоступна.", 403)
	doc = frappe.get_doc("User", user)
	profiles = _assignments(user)
	# Strict explicit role list. Never edit another owner, administrator or mixed-role account.
	if ({row.role for row in doc.roles} != {CASHIER_ROLE} or doc.user_type != "System User"
		or doc.get("role_profiles") or doc.get("role_profile_name")
		or len(profiles) != 1 or profiles[0].company not in companies):
		_fail("forbidden", "Учётная запись недоступна.", 403)
	return doc, profiles[0]


def _template(name, companies):
	from retail_management.store_model import ensure_active

	profile = frappe.db.get_value("POS Profile", _text(name),
		["name", "company", "warehouse", "disabled", "update_stock", OUTLET_FIELD], as_dict=True)
	if (not profile or profile.company not in companies or profile.disabled or not profile.update_stock
		or profile.get(OUTLET_FIELD) or not profile.warehouse
		or not frappe.db.exists("Warehouse", {"name": profile.warehouse, "company": profile.company,
			"is_group": 0, "disabled": 0})):
		_fail("forbidden", "Торговая точка недоступна.", 403)
	frappe.db.get_value("Warehouse", profile.warehouse, "name", for_update=True)
	ensure_active(profile.warehouse, lock=True)
	return profile


def _name(value):
	value = _text(value, 80)
	if not all(char.isalpha() or char in " -’'" for char in value) or not any(char.isalpha() for char in value):
		_fail("invalid_fields", "Проверьте имя и фамилию.")
	return value


def _password(value):
	if not isinstance(value, str) or not 12 <= len(value) <= 72 or len(value.encode()) > 72 or not value.strip():
		_fail("invalid_password", "Укажите пароль длиной от 12 символов, не более 72 байт.")
	return value


def _record(user, action, company, outlet, before=None, after=None, reference=None, actor=None):
	frappe.get_doc({"doctype": EVENT, "target_user": user, "actor": actor or frappe.session.user,
		"company": company, "outlet": outlet, "action": action, "reference_id": reference,
		"before_state": frappe.as_json(before) if before is not None else None,
		"after_state": frappe.as_json(after) if after is not None else None}).insert(ignore_permissions=True)


def _grant(user, outlet, previous=None, *, owner=False):
	with _posting_permissions():
		if previous:
			old = frappe.get_doc("POS Profile", previous.name)
			old.set("applicable_for_users", [row for row in old.applicable_for_users if row.user != user])
			if previous.get(OUTLET_FIELD):
				old.disabled = 1
			old.save()
		# Separate shift/profile per cashier, shared warehouse. Never move a historical profile.
		name = "Retail POS " + _hash([user, outlet.name])[:24]
		if frappe.db.exists("POS Profile", name):
			profile = frappe.get_doc("POS Profile", name)
			if profile.get(OUTLET_FIELD) != outlet.name or profile.warehouse != outlet.warehouse:
				_fail("configuration", "Профиль кассира требует проверки администратором.", 409)
			profile.disabled = 0
			profile.set("applicable_for_users", [{"user": user, "default": 1}])
			profile.save()
		else:
			profile = frappe.copy_doc(frappe.get_doc("POS Profile", outlet.name))
			profile.name = name
			profile.flags.name_set = True
			profile.set(OUTLET_FIELD, outlet.name)
			profile.set("applicable_for_users", [{"user": user, "default": 1}])
			profile.insert()
		if owner:
			return profile
		for permission in frappe.get_all("User Permission", filters={"user": user,
			"allow": ["in", ["POS Profile", "Warehouse"]]}, pluck="name"):
			frappe.delete_doc("User Permission", permission)
		for doctype, value in (("Warehouse", outlet.warehouse), ("POS Profile", name)):
			frappe.get_doc({"doctype": "User Permission", "user": user, "allow": doctype,
				"for_value": value, "apply_to_all_doctypes": 1}).insert()
	return profile


def _revoke(user):
	# Core clear_sessions commits inside delete_session. Keep persistent revocation in this transaction,
	# then invalidate cached sessions only after commit.
	sids = get_sessions_to_clear(user=user, force=True)
	frappe.db.delete("Sessions", {"user": user})
	frappe.db.set_value("User", user, {"api_key": None, "reset_password_key": None,
		"last_reset_password_key_generated_on": None})
	remove_encrypted_password("User", user, "api_secret")
	frappe.db.set_value("OAuth Bearer Token", {"user": user, "status": "Active"}, "status", "Revoked")
	frappe.db.set_value("OAuth Authorization Code", {"user": user, "validity": "Valid"}, "validity", "Invalid")
	frappe.db.after_commit.add(partial(_invalidate, user, sids))


def _invalidate(user, sids):
	for sid in sids:
		frappe.cache.hdel("session", sid)
	frappe.clear_cache(user=user)


@_endpoint("POST", retry=True, sensitive=True)
def create(**fields):
	_fields(fields, ("first_name", "last_name", "email", "outlet", "password"))
	companies = _companies()
	outlet = _template(fields["outlet"], companies)
	email = _text(fields["email"]).lower()
	if not validate_email_address(email) or any(char.isspace() or char in ",;" for char in email):
		_fail("invalid_fields", "Укажите один корректный адрес электронной почты.")
	if frappe.db.exists("User", {"email": email}) or frappe.db.exists("User", email):
		_fail("duplicate_user", "Этот адрес нельзя использовать для новой учётной записи.", 409)
	values = {"doctype": "User", "first_name": _name(fields["first_name"]), "last_name": _name(fields["last_name"]),
		"email": email, "user_type": "System User", "language": "ru", "enabled": 1, "send_welcome_email": 0,
		"new_password": _password(fields["password"]), "roles": [{"role": CASHIER_ROLE}]}
	try:
		with _posting_permissions():
			doc = frappe.get_doc(values).insert()
	except frappe.DuplicateEntryError:
		_fail("duplicate_user", "Этот адрес нельзя использовать для новой учётной записи.", 409)
	except frappe.ValidationError:
		_fail("invalid_account", "Проверьте адрес и требования сайта к сложности пароля.")
	profile = _grant(doc.name, outlet)
	_record(doc.name, "created", outlet.company, outlet.name, after=_snapshot(doc, profile))
	return {"user": doc.name}


@_endpoint("POST", retry=True, sensitive=True)
def rename(**fields):
	_fields(fields, ("user", "first_name", "last_name"))
	doc, profile = _authorize_target(_text(fields["user"]), _companies(), lock=True)
	before = _snapshot(doc, profile)
	doc.update({"first_name": _name(fields["first_name"]), "last_name": _name(fields["last_name"])})
	# Keep login, document IDs and links unchanged.
	frappe.db.set_value("User", doc.name, {"first_name": doc.first_name, "last_name": doc.last_name,
		"full_name": " ".join(filter(None, [doc.first_name, doc.middle_name, doc.last_name]))})
	doc.reload()
	frappe.db.after_commit.add(partial(frappe.clear_cache, user=doc.name))
	_record(doc.name, "renamed", profile.company, before["outlet"], before, _snapshot(doc, profile))
	return {"saved": True}


@_endpoint("POST", retry=True)
def move(**fields):
	_fields(fields, ("user", "outlet"))
	companies = _companies()
	doc, previous = _authorize_target(_text(fields["user"]), companies, lock=True)
	outlet = _template(fields["outlet"], companies)
	if outlet.company != previous.company:
		_fail("forbidden", "Перевод между организациями недоступен.", 403)
	before = _snapshot(doc, previous)
	if outlet.name == before["outlet"]:
		return {"saved": True}
	if frappe.db.exists("POS Opening Entry", {"user": doc.name, "status": "Open", "docstatus": 1}):
		_fail("shift_open", "Перед переводом сотрудник должен закрыть смену.", 409)
	profile = _grant(doc.name, outlet, previous)
	_revoke(doc.name)
	_record(doc.name, "moved", outlet.company, outlet.name, before, _snapshot(doc, profile))
	return {"saved": True}


@_endpoint("POST", retry=True, sensitive=True)
def access(**fields):
	_fields(fields, ("user", "enabled"))
	if type(fields["enabled"]) is not bool:
		_fail("invalid_fields", "Укажите состояние учётной записи.")
	doc, profile = _authorize_target(_text(fields["user"]), _companies(), lock=True)
	before = _snapshot(doc, profile)
	if fields["enabled"]:
		from retail_management.store_model import ensure_active

		frappe.db.get_value("Warehouse", profile.warehouse, "name", for_update=True)
		ensure_active(profile.warehouse, lock=True)
	if before["enabled"] == fields["enabled"]:
		return {"saved": True}
	doc.enabled = int(fields["enabled"])
	# User.save on a disable invokes logout (implicit commit in this Frappe version).
	frappe.db.set_value("User", doc.name, "enabled", doc.enabled)
	_revoke(doc.name)
	_record(doc.name, "enabled" if doc.enabled else "blocked", profile.company, before["outlet"],
		before, _snapshot(doc, profile))
	return {"saved": True}


@_endpoint("POST", retry=True, sensitive=True)
def password(**fields):
	_fields(fields, ("user", "password"))
	doc, profile = _authorize_target(_text(fields["user"]), _companies(), lock=True)
	if not doc.enabled:
		_fail("disabled", "Сначала активируйте учётную запись.", 409)
	doc.new_password = _password(fields["password"])
	try:
		with _posting_permissions():
			doc.save()
	except frappe.ValidationError:
		_fail("invalid_password", "Пароль не соответствует требованиям сайта к сложности.")
	_revoke(doc.name)
	_record(doc.name, "password_reset", profile.company, profile.get(OUTLET_FIELD) or profile.name)
	return {"saved": True}


@_endpoint("GET")
def listing(**fields):
	_fields(fields)
	companies = _companies()
	outlets = frappe.get_all("POS Profile", filters={"company": ["in", companies], OUTLET_FIELD: ["is", "not set"],
		"disabled": 0, "update_stock": 1}, fields=["name", "company"], order_by="name")
	from retail_management.store_model import STORE

	stores = {row.pos_template: row for row in frappe.get_all(STORE, filters={"company": ["in", companies]},
		fields=["pos_template", "store_name", "active"])}
	for outlet in outlets:
		outlet.label = stores[outlet.name].store_name if outlet.name in stores else outlet.name
	outlets = [outlet for outlet in outlets if outlet.name not in stores or stores[outlet.name].active]
	users = frappe.get_all("Has Role", filters={"role": CASHIER_ROLE, "parenttype": "User"}, pluck="parent")
	roles, profiles = defaultdict(set), defaultdict(list)
	for row in frappe.get_all("Has Role", filters={"parent": ["in", users], "parenttype": "User"},
		fields=["parent", "role"]):
		roles[row.parent].add(row.role)
	mixed = set(frappe.get_all("User Role Profile", filters={"parent": ["in", users],
		"parenttype": "User"}, pluck="parent"))
	assignments = frappe.get_all("POS Profile User", filters={"user": ["in", users], "parenttype": "POS Profile"},
		fields=["parent", "user"])
	by_profile = {profile.name: profile for profile in frappe.get_all("POS Profile",
		filters={"name": ["in", [row.parent for row in assignments]]}, fields=["name", "company", OUTLET_FIELD])}
	for row in assignments:
		if row.parent in by_profile:
			profiles[row.user].append(by_profile[row.parent])
	open_users = set(frappe.get_all("POS Opening Entry", filters={"status": "Open", "docstatus": 1,
		"user": ["in", users]}, pluck="user"))
	staff = []
	for doc in frappe.get_all("User", filters={"name": ["in", users], "user_type": "System User"},
		fields=["name", "full_name", "enabled", "role_profile_name", "email", "creation", "first_name",
			"last_name", "last_login"], order_by="full_name, name"):
		if (doc.name in mixed or doc.role_profile_name or roles[doc.name] != {CASHIER_ROLE}
			or len(profiles[doc.name]) != 1 or profiles[doc.name][0].company not in companies):
			continue
		staff.append({**_snapshot(doc, profiles[doc.name][0]), "user": doc.name, "email": doc.email,
			"created": doc.creation, "first_name": doc.first_name, "last_name": doc.last_name,
			"last_login": doc.last_login, "shift": doc.name in open_users})
		outlet = staff[-1]["outlet"]
		staff[-1]["outlet_label"] = stores[outlet].store_name if outlet in stores else outlet
	return {"outlets": outlets, "staff": staff}


@_endpoint("GET")
def history(**fields):
	_fields(fields, ("user",))
	companies = _companies()
	doc, _ = _authorize_target(_text(fields["user"]), companies)
	events = frappe.get_all(EVENT, filters={"target_user": doc.name, "company": ["in", companies]},
		fields=["creation", "actor", "action", "outlet", "reference_id", "before_state", "after_state"],
		order_by="creation desc", limit=50)
	sales = frappe.get_all("Sales Invoice", filters={"owner": doc.name, "company": ["in", companies],
		"docstatus": 1, "is_created_using_pos": 1}, fields=["name", "posting_date", "pos_profile", "grand_total", "currency"],
		order_by="posting_date desc, posting_time desc", limit=50)
	shifts = frappe.get_all("POS Opening Entry", filters={"user": doc.name, "company": ["in", companies],
		"docstatus": 1}, fields=["name", "period_start_date", "pos_profile", "status", "pos_closing_entry"],
		order_by="period_start_date desc", limit=30)
	for row in (*sales, *shifts):
		row.outlet = frappe.db.get_value("POS Profile", row.pos_profile, OUTLET_FIELD) or row.pos_profile
	for row in shifts:
		row.closed_at = frappe.db.get_value("POS Closing Entry", row.pos_closing_entry, "period_end_date") if row.pos_closing_entry else None
	return {"events": events, "sales": sales, "shifts": shifts}


@_endpoint("GET")
def shifts(**fields):
	from retail_management.returns import settlement_totals

	_fields(fields)
	companies = _companies()
	rows = frappe.get_all("POS Opening Entry", filters={"status": "Open", "docstatus": 1,
		"company": ["in", companies]}, fields=["name", "user", "pos_profile", "period_start_date"],
		order_by="period_start_date desc", limit=100)
	for row in rows:
		invoices = get_session_invoices(row.period_start_date, now_datetime(), row.pos_profile, row.user)
		profile = frappe.db.get_value("POS Profile", row.pos_profile, [OUTLET_FIELD, "currency"], as_dict=True)
		row.outlet = profile.get(OUTLET_FIELD) or row.pos_profile
		row.currency = profile.currency
		row.sales_count = sum(not invoice.is_return for invoice in invoices)
		takings = {p.mode_of_payment: p.amount for p in get_payments(invoices)}
		adjustments = settlement_totals(row.name)
		for mode, values in adjustments.items():
			takings[mode] = takings.get(mode, 0) + values["receipts"] - values["refunds"]
		row.payments = [{"mode": mode, "amount": amount} for mode, amount in takings.items()]
		row.total = sum(takings.values())
	return rows
