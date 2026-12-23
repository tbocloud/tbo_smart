"""HR policies in the app: the session employee's company's policies, and acknowledging one.

Only submitted policies of the employee's own company (and department, when the policy
names one) whose posting date has come. Desk side: tbo_smart.hr_policy.
"""

import frappe
from frappe import _
from frappe.core.utils import html2text
from frappe.utils import cint, getdate, nowdate

from tbo_smart.api.mobile.utils import get_session_employee
from tbo_smart.hr_policy import ACKNOWLEDGEMENT, POLICY, acknowledge, is_for_employee

LIST_FIELDS = [
	"name",
	"title",
	"version",
	"posting_date",
	"effective_from",
	"acknowledgement_required",
	"department",
	"attachment",
]


@frappe.whitelist()
def get_policies() -> list[dict]:
	"""My company's policies: waiting for my acknowledgement first, then newest first."""
	employee = get_session_employee(["department"])
	policies = frappe.get_all(
		POLICY,
		filters={"docstatus": 1, "company": employee.company, "posting_date": ("<=", nowdate())},
		fields=LIST_FIELDS,
		order_by="posting_date desc, creation desc",
	)
	policies = [p for p in policies if not p.department or p.department == employee.department]
	done = my_acknowledgements(employee.name, [p.name for p in policies])
	rows = [serialize(p, done.get(p.name)) for p in policies]
	return sorted(rows, key=lambda row: not row["pending"])


@frappe.whitelist()
def get_policy(name: str) -> dict:
	"""One policy, with its text."""
	employee = get_session_employee(["department"])
	policy = visible_policy(name, employee)
	row = serialize(policy, my_acknowledgements(employee.name, [policy.name]).get(policy.name))
	row["text"] = policy_text(policy.policy)
	return row


@frappe.whitelist(methods=["POST"])
def acknowledge_policy(name: str, device: str | None = None) -> dict:
	"""I have read and agree to the policy. Once only."""
	employee = get_session_employee(["department"])
	policy = visible_policy(name, employee)
	acknowledge(policy, employee, device)
	return get_policy(name)


def visible_policy(name: str, employee: frappe._dict):
	"""The policy, or the same not-found for one that doesn't exist and one that isn't mine."""
	if not frappe.db.exists(POLICY, name):
		frappe.throw(_("Policy {0} not found.").format(name), frappe.DoesNotExistError)
	policy = frappe.get_doc(POLICY, name)
	if not is_for_employee(policy, employee):
		frappe.throw(_("Policy {0} not found.").format(name), frappe.DoesNotExistError)
	return policy


def my_acknowledgements(employee: str, policies: list[str]) -> dict:
	if not policies:
		return {}
	rows = frappe.get_all(
		ACKNOWLEDGEMENT,
		filters={"employee": employee, "policy": ("in", policies)},
		fields=["policy", "acknowledged_on"],
	)
	return {row.policy: row.acknowledged_on for row in rows}


def serialize(policy, acknowledged_on) -> dict:
	required = bool(cint(policy.acknowledgement_required))
	return {
		"id": policy.name,
		"title": policy.title,
		"version": cint(policy.version) or 1,
		"posting_date": getdate(policy.posting_date),
		"effective_from": getdate(policy.effective_from) if policy.effective_from else None,
		"acknowledgement_required": required,
		"acknowledged_on": acknowledged_on,
		"pending": required and not acknowledged_on,
		"attachment": policy.attachment or None,
	}


def policy_text(html: str | None) -> str:
	"""The policy as plain text with its paragraphs, for the app to show."""
	return html2text(html or "", wrap=False).strip()
