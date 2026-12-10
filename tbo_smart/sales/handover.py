"""Handing a lead over to another lead department (docs/lead-departments.md, Handover).

The lead's owner, a head of its department or a manager (System Manager, Sales Manager) moves
the lead to another active department, gives it to one of that department's members and says
why. The lead is flagged (tbo_handed_over, from, by, on, reason) so a manager can list every
lead that moved; its open follow-ups go to the new owner and the move is noted on the lead."""

import frappe
from frappe import _
from frappe.utils import now_datetime

from tbo_smart.sales import departments
from tbo_smart.sales.activities import add_note

MAX_REASON = 500


def can_hand_over(lead) -> bool:
	"""The session user may hand `lead` (a Lead doc or row) over: its owner, a head of its
	department or a manager."""
	user = frappe.session.user
	return bool(
		lead.get("lead_owner") == user
		or departments.can_manage()
		or departments.is_head(lead.get("tbo_department"))
	)


def members_of(department: str) -> list[dict]:
	"""[{user, full_name}] the lead may go to: the department's members, or its heads when it
	has no members."""
	return departments.user_rows(department, "members") or departments.user_rows(department, "heads")


def choices(lead) -> list[dict]:
	"""[{name, lead_type, members}] the departments `lead` may go to: every active one but its
	own that has someone to own it."""
	rows = frappe.get_all(
		departments.DEPARTMENT,
		filters={"is_active": 1, "name": ("!=", lead.get("tbo_department") or "")},
		fields=["name", "lead_type"],
		order_by="name asc",
	)
	found = []
	for row in rows:
		people = members_of(row.name)
		if people:
			found.append({"name": row.name, "lead_type": row.lead_type, "members": people})
	return found


def hand_over(name: str, department: str, owner: str, reason: str) -> None:
	"""Moves lead `name` to `department`, owned by `owner` (one of its members), for `reason`."""
	lead = frappe.get_doc("Lead", name)
	if not can_hand_over(lead):
		frappe.throw(
			_("Only the lead's owner, a head of its department or a manager can hand it over."),
			frappe.PermissionError,
		)
	department = (department or "").strip()
	owner = (owner or "").strip()
	reason = " ".join((reason or "").split())
	if not reason:
		frappe.throw(_("Say why the lead is handed over."))
	if len(reason) > MAX_REASON:
		frappe.throw(_("Keep the reason under {0} characters.").format(MAX_REASON))
	if not department or department == lead.get("tbo_department"):
		frappe.throw(_("Pick another department to hand the lead to."))
	row = frappe.db.get_value(departments.DEPARTMENT, department, ["is_active", "lead_type"], as_dict=True)
	if not row or not row.is_active:
		frappe.throw(_("{0} is not an active department.").format(department))
	if owner not in {person["user"] for person in members_of(department)}:
		frappe.throw(_("{0} is not a member of {1}.").format(owner, department))

	before = {"department": lead.get("tbo_department"), "owner": lead.get("lead_owner")}
	lead.update(
		{
			"tbo_department": department,
			"lead_owner": owner,
			"tbo_lead_type": row.lead_type or lead.get("tbo_lead_type"),
			# a product belongs to a department: the new one picks its own
			"tbo_product": None,
			"tbo_handed_over": 1,
			"tbo_handed_over_from": before["department"],
			"tbo_handed_over_by": frappe.session.user,
			"tbo_handed_over_on": now_datetime(),
			"tbo_handover_reason": reason,
		}
	)
	# the permission to move it was checked above; the old owner may not write it any more
	lead.flags.ignore_permissions = True
	lead.save()
	move_open_follow_ups(name, before["owner"], owner)
	add_note(
		"Lead",
		name,
		_("Handed over from {0} to {1} ({2}). Reason: {3}").format(
			before["department"] or _("no department"),
			department,
			frappe.utils.get_fullname(owner),
			reason,
		),
	)


def move_open_follow_ups(lead: str, old_owner: str | None, new_owner: str) -> None:
	"""The lead's open ToDos that were the old owner's now go to the new owner."""
	if not old_owner or old_owner == new_owner:
		return
	for todo in frappe.get_all(
		"ToDo",
		filters={
			"reference_type": "Lead",
			"reference_name": lead,
			"status": "Open",
			"allocated_to": old_owner,
		},
		pluck="name",
	):
		# saved as a ToDo, so the lead's assignment follows it too
		doc = frappe.get_doc("ToDo", todo)
		doc.allocated_to = new_owner
		doc.save(ignore_permissions=True)
