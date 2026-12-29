"""Daily call batches (docs/call-batches.md): the leads one salesperson must call in a time slot.

A TBO Lead Department with `call_batches_enabled` hands each member a TBO Call Batch at the
start of every slot (`clock`), filled in priority order (`fill`); a call is recorded as one of
six outcomes (`outcomes`) and the hub reads the queue and the managers' report (`reads`).
This module holds what they share: names, the department's rules and who works today.
"""

from datetime import datetime, time, timedelta

import frappe
from frappe import _
from frappe.desk.form.assign_to import _add as add_assignment
from frappe.utils import cint, get_datetime, get_time, getdate

from tbo_smart.smart_leads.utils import is_weekly_off

BATCH = "TBO Call Batch"
ITEM = "TBO Call Batch Item"
SLOT = "TBO Call Slot"
ACTIVE, CLOSED = "Active", "Closed"

CONNECTED, NOT_ANSWERED, BUSY = "Connected", "Not answered", "Busy"
CALL_BACK, NOT_INTERESTED, WRONG_NUMBER = "Call back", "Not interested", "Wrong number"
OUTCOMES = (CONNECTED, NOT_ANSWERED, BUSY, CALL_BACK, NOT_INTERESTED, WRONG_NUMBER)
UNREACHED = (NOT_ANSWERED, BUSY)
# the person at the other end picked up
ANSWERED = (CONNECTED, CALL_BACK, NOT_INTERESTED)

# why a lead is in a batch, best first; 1, 2 and 4 (a follow-up due, yesterday's retry, gone
# quiet) are on the items of the batches made before only new leads were handed out
NEVER_CALLED, PULLED = 3, 5
# given by hand on Assign leads: in the queue at once and at any open stage (handout.queue_handed)
HANDED = 6
REASONS = {
	NEVER_CALLED: "Never called",
	PULLED: "New lead for you",
	HANDED: "Assigned to you",
}
RETRY_AFTER = timedelta(hours=2)
OVERDUE_DAYS = 7
DEFAULT_CAP = 100
DEFAULT_OVERDUE_LIMIT = 10
DEFAULT_SLOTS = (
	{"label": "Morning", "start_time": time(10), "end_time": time(13), "size": 40},
	{"label": "Afternoon", "start_time": time(14), "end_time": time(16), "size": 30},
	{"label": "Evening", "start_time": time(16), "end_time": time(18), "size": 30},
)
# the department's campaign filter and the Lead column each narrows (lead-categories adds the
# last one; a column that is not there yet is skipped)
CAMPAIGN_COLUMNS = {
	"industry": "industry",
	"state": "state",
	"district": "tbo_district",
	"product": "tbo_product",
}


def slots_of(department) -> list[frappe._dict]:
	"""The department's slots by start time: {label, start (time), end (time), size}; the default
	three when it has none."""
	rows = [
		frappe._dict(
			label=row.label, start=get_time(row.start_time), end=get_time(row.end_time), size=cint(row.size)
		)
		for row in department.get("call_slots") or []
	] or [
		frappe._dict(label=row["label"], start=row["start_time"], end=row["end_time"], size=row["size"])
		for row in DEFAULT_SLOTS
	]
	return sorted(rows, key=lambda slot: slot.start)


def slot_window(slot, day) -> tuple[datetime, datetime]:
	day = getdate(day)
	return datetime.combine(day, slot.start), datetime.combine(day, slot.end)


def daily_cap(department, user: str) -> int:
	"""A member's own cap when set, else the department's; never below what their call plan hands
	them in a day (§11)."""
	from tbo_smart.sales.call_batches.plans import plan_total

	cap = cint(department.daily_call_cap) or DEFAULT_CAP
	for row in department.get("members") or []:
		if row.user == user and cint(row.get("daily_call_cap")):
			cap = cint(row.daily_call_cap)
	return max(cap, plan_total(department, user))


def overdue_limit(department) -> int:
	value = department.overdue_block_limit
	return DEFAULT_OVERDUE_LIMIT if value is None else cint(value)


def batch_departments(user: str | None = None) -> list:
	"""Active departments that hand out batches (those `user` is a member of, when named)."""
	names = frappe.get_all(
		"TBO Lead Department", filters={"is_active": 1, "call_batches_enabled": 1}, pluck="name"
	)
	departments = [frappe.get_doc("TBO Lead Department", name) for name in names]
	if user:
		departments = [d for d in departments if user in (row.user for row in d.members)]
	return departments


def is_off_today(user: str, day) -> str | None:
	"""Why `user` does not work on `day` (a holiday, a weekly off or approved leave), else None.
	Without an employee record or a holiday list only the site country's weekend is off (Sunday
	in India, Friday and Saturday in Saudi Arabia)."""
	day = getdate(day)
	employee = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"}, "name")
	if not employee:
		return "weekly off" if is_weekly_off(day) else None
	if frappe.db.exists("DocType", "Leave Application") and frappe.db.exists(
		"Leave Application",
		{
			"employee": employee,
			"docstatus": 1,
			"status": "Approved",
			"from_date": ("<=", day),
			"to_date": (">=", day),
			"half_day": 0,
		},
	):
		return "on leave"
	from erpnext.setup.doctype.employee.employee import get_holiday_list_for_employee

	holiday_list = get_holiday_list_for_employee(employee, raise_exception=False)
	if not holiday_list:
		return "weekly off" if is_weekly_off(day) else None
	if frappe.db.exists("Holiday", {"parent": holiday_list, "holiday_date": day}):
		return "holiday"
	return None


def when(value) -> datetime | None:
	return get_datetime(value) if value else None


def assign_undated(lead: str, user: str, note: str) -> None:
	"""Assign `lead` to `user` with an undated ToDo. A dated open ToDo reads as a follow-up due
	(follow_ups_due), so a handed lead would jump every later batch. Passing no date is not
	enough: the ToDo's `date` defaults to Today on insert, so it is cleared after."""
	add_assignment(
		{
			"assign_to": [user],
			"doctype": "Lead",
			"name": lead,
			"assigned_by": frappe.session.user,
			"description": _(note),
		},
		ignore_permissions=True,
	)
	frappe.db.set_value(
		"ToDo",
		{
			"reference_type": "Lead",
			"reference_name": lead,
			"allocated_to": user,
			"status": "Open",
			"description": ("like", f"%{_(note)}%"),
		},
		"date",
		None,
		update_modified=False,
	)
