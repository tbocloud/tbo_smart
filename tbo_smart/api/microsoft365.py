"""Microsoft 365 accounts from the Employee form and the hub's employee page
(docs/microsoft-365.md, docs/hub-leads-api.md §2.40).

On the desk the user acts as themselves; the hub's integration user names the HR person it acts
for (`acting_user`, hub_leads.acting_as). Only HR Manager creates an account; HR Manager or
System Manager refreshes its status (tbo_smart.microsoft365).
"""

import frappe

from tbo_smart import microsoft365
from tbo_smart.api.hub_leads import acting_as

ROLES = set(microsoft365.CREATE_ROLES) | set(microsoft365.REFRESH_ROLES)


@frappe.whitelist()
def get_m365_account(employee: str, acting_user: str | None = None) -> dict | None:
	"""The employee's account for the form and the hub ({user_id, status, email, suggestion,
	domain, license, can_create, can_refresh}), or None when the feature is off or the user may
	do nothing with it, so nothing is shown."""
	with acting_as(acting_user, ROLES):
		if not microsoft365.settings().enabled:
			return None
		doc = frappe.get_doc("Employee", employee)
		doc.check_permission("read")
		account = microsoft365.account(doc)
		return account if account["can_create"] or account["user_id"] else None


@frappe.whitelist(methods=["POST"])
def create_m365_account(employee: str, username: str, acting_user: str | None = None) -> dict:
	"""Create the account with Business Basic: {upn, user_id, status, licensed, license_error,
	temporary_password, grace_seat}. The password is shown to HR once and never stored."""
	with acting_as(acting_user, ROLES):
		return microsoft365.create_account(employee, username)


@frappe.whitelist(methods=["POST"])
def refresh_m365_status(employee: str, acting_user: str | None = None) -> str:
	"""Active once IT has assigned Business Basic by hand, else License pending."""
	with acting_as(acting_user, ROLES):
		return microsoft365.refresh_status(employee)
