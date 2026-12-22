"""HR policies: who a policy is for, notifying them, and who has acknowledged it.

A submitted TBO HR Policy goes to the active employees of its company (and department,
when one is set) on its posting date, as a Notification Log, which reaches their phones
through tbo_smart.push. Each employee acknowledges it once (TBO HR Policy Acknowledgement).
A new version is an amendment, so everyone acknowledges again.
"""

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, getdate, now_datetime, nowdate

POLICY = "TBO HR Policy"
ACKNOWLEDGEMENT = "TBO HR Policy Acknowledgement"
EMPLOYEE_FIELDS = ["name", "employee_name", "user_id", "department"]


def target_employees(policy) -> list[frappe._dict]:
	"""The active employees a policy is for, by name."""
	filters = {"company": policy.company, "status": "Active"}
	if policy.get("department"):
		filters["department"] = policy.department
	return frappe.get_all("Employee", filters=filters, fields=EMPLOYEE_FIELDS, order_by="employee_name asc")


def acknowledged_employees(policy_name: str) -> dict[str, frappe._dict]:
	"""employee -> its acknowledgement of the policy."""
	rows = frappe.get_all(
		ACKNOWLEDGEMENT,
		filters={"policy": policy_name},
		fields=["employee", "employee_name", "acknowledged_on"],
	)
	return {row.employee: row for row in rows}


def refresh_counts(policy_name: str) -> None:
	"""Acknowledged and pending counts on the policy, from the employees it is for today."""
	policy = frappe.get_doc(POLICY, policy_name)
	targets = {row.name for row in target_employees(policy)}
	done = set(acknowledged_employees(policy_name))
	policy.db_set(
		{"acknowledged_count": len(done), "pending_count": len(targets - done)}, update_modified=False
	)


def is_for_employee(policy, employee: frappe._dict) -> bool:
	"""Submitted, posted, of the employee's company and (when set) department."""
	return (
		policy.docstatus == 1
		and policy.company == employee.company
		and getdate(policy.posting_date) <= getdate(nowdate())
		and (not policy.get("department") or policy.department == employee.get("department"))
	)


def acknowledge(policy, employee: frappe._dict, device: str | None = None) -> frappe._dict:
	"""Records the employee's acknowledgement once; a second one is refused."""
	if not cint(policy.acknowledgement_required):
		frappe.throw(_("This policy doesn't need an acknowledgement."))
	if frappe.db.exists(ACKNOWLEDGEMENT, {"policy": policy.name, "employee": employee.name}):
		frappe.throw(_("You have already acknowledged this policy."), frappe.DuplicateEntryError)
	doc = frappe.get_doc(
		{
			"doctype": ACKNOWLEDGEMENT,
			"policy": policy.name,
			"employee": employee.name,
			"user": frappe.session.user,
			"acknowledged_on": now_datetime(),
			"device": (device or "")[:140] or None,
		}
	)
	doc.insert(ignore_permissions=True)
	refresh_counts(policy.name)
	return doc


# ---------- Notifications ----------


def queue_notify(policy_name: str, reminder: bool = False) -> None:
	frappe.enqueue(
		"tbo_smart.hr_policy.notify_policy",
		queue="long",
		enqueue_after_commit=True,
		policy_name=policy_name,
		reminder=reminder,
	)


def notify_policy(policy_name: str, reminder: bool = False) -> int:
	"""Background job: an alert to each employee the policy is for (a reminder: only those
	who haven't acknowledged it). Returns how many were notified."""
	policy = frappe.get_doc(POLICY, policy_name)
	if policy.docstatus != 1:
		return 0
	done = set(acknowledged_employees(policy.name)) if reminder else set()
	if reminder:
		subject = _("Reminder: please read and acknowledge {0}.").format(policy.title)
	elif cint(policy.acknowledgement_required):
		subject = _("New HR policy: {0}. Tap to read and acknowledge.").format(policy.title)
	else:
		subject = _("New HR policy: {0}. Tap to read it.").format(policy.title)
	sent = 0
	for employee in target_employees(policy):
		if not employee.user_id or employee.name in done:
			continue
		try:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": employee.user_id,
					"from_user": policy.owner,
					"type": "Alert",
					"document_type": POLICY,
					"document_name": policy.name,
					"subject": subject,
				}
			).insert(ignore_permissions=True)
			sent += 1
		except Exception:
			frappe.log_error(title=f"TBO HR Policy: notify {employee.name} failed")
	policy.db_set("reminded_on" if reminder else "notified_on", now_datetime(), update_modified=False)
	refresh_counts(policy.name)
	return sent


def run_policy_notifications() -> None:
	"""Daily: policies whose posting date has come, then one reminder after the policy's days."""
	today = getdate(nowdate())
	for name in frappe.get_all(
		POLICY,
		filters={"docstatus": 1, "notified_on": ("is", "not set"), "posting_date": ("<=", today)},
		pluck="name",
	):
		notify_policy(name)
	for row in frappe.get_all(
		POLICY,
		filters={
			"docstatus": 1,
			"acknowledgement_required": 1,
			"reminder_after_days": (">", 0),
			"notified_on": ("is", "set"),
			"reminded_on": ("is", "not set"),
			"pending_count": (">", 0),
		},
		fields=["name", "notified_on", "reminder_after_days"],
	):
		if add_to_date(row.notified_on, days=cint(row.reminder_after_days)) <= now_datetime():
			notify_policy(row.name, reminder=True)


# ---------- Desk ----------


@frappe.whitelist()
def get_acknowledgement_status(policy: str) -> dict:
	"""Acknowledged and pending employees of a policy, for its form."""
	doc = frappe.get_doc(POLICY, policy)
	doc.check_permission("read")
	if not frappe.has_permission(ACKNOWLEDGEMENT, "read"):
		frappe.throw(_("Only HR can see who has acknowledged a policy."), frappe.PermissionError)
	done = acknowledged_employees(doc.name)
	with_app = set(frappe.get_all("TBO Mobile Device", pluck="user", distinct=True))
	acknowledged, pending = [], []
	for employee in target_employees(doc):
		row = {
			"employee": employee.name,
			"employee_name": employee.employee_name,
			"department": employee.department,
			"has_app": bool(employee.user_id and employee.user_id in with_app),
		}
		if employee.name in done:
			acknowledged.append({**row, "acknowledged_on": done[employee.name].acknowledged_on})
		else:
			pending.append(row)
	return {"acknowledged": acknowledged, "pending": pending, "notified_on": doc.notified_on}


@frappe.whitelist(methods=["POST"])
def send_reminder(policy: str) -> dict:
	"""Desk button: remind the pending employees now."""
	doc = frappe.get_doc(POLICY, policy)
	doc.check_permission("write")
	if doc.docstatus != 1:
		frappe.throw(_("Submit the policy first."))
	if not doc.notified_on:
		frappe.throw(_("Employees haven't been notified yet: they will be on {0}.").format(doc.posting_date))
	queue_notify(doc.name, reminder=True)
	return {"queued": True}
