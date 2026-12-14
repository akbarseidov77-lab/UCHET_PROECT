import frappe

from retail_management.cashier import _fail, _text
from retail_management.cashier_access import CASHIER_ROLE
from retail_management.localization import OWNER_ROLE
from retail_management.purchase_schema import ROLE


def companies(role=ROLE, denied="Раздел доступен владельцу или уполномоченному закупщику."):
	user = frappe.session.user
	roles = set(frappe.get_roles(user))
	if (user in ("Guest", "Administrator") or CASHIER_ROLE in roles or not roles & {OWNER_ROLE, role}
		or not frappe.db.get_value("User", user, "enabled")):
		_fail("forbidden", denied, 403)
	allowed = frappe.get_all("User Permission", filters={"user": user, "allow": "Company",
		"apply_to_all_doctypes": 1}, pluck="for_value", order_by="for_value")
	if not allowed:
		_fail("forbidden", "Администратор должен назначить организацию.", 403)
	return allowed


def company(value, **scope):
	name = _text(value)
	if name not in companies(**scope):
		_fail("forbidden", "Организация недоступна.", 403)
	return name
