"""How an interview is held (docs/hub-leads-api.md §2.39): online with a meeting link, or offline
at a place. HRMS's Interview says neither, so these fields are added to it; the hub asks them as
it schedules an interview and puts them in its emails."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cstr, get_time

MODE_FIELD = "tbo_interview_mode"
LINK_FIELD = "tbo_meeting_link"
PLACE_FIELD = "tbo_interview_place"
TIME_FIELDS = ("scheduled_on", "from_time", "to_time")


def setup_interviews() -> None:
	"""The Interview fields, on install and every migrate; nothing on a site without HRMS."""
	if frappe.db.exists("DocType", "Interview"):
		create_custom_fields(get_interview_fields(), ignore_validate=True)


def move_interview(doc) -> None:
	"""Let a saved interview, still to be held, take the date and times on `doc` as it is saved.
	HRMS keeps them as first set but for its own Reschedule, which writes them this way and emails
	everyone; the hub sends its own emails instead."""
	doc.check_permission("write")
	kept = frappe.db.get_value(doc.doctype, doc.name, [*TIME_FIELDS, "status"], as_dict=True)
	if kept.status == "Pending" and moment(doc) != moment(kept):
		frappe.db.set_value(
			doc.doctype, doc.name, {f: doc.get(f) for f in TIME_FIELDS}, update_modified=False
		)
		kept = frappe.db.get_value(doc.doctype, doc.name, TIME_FIELDS, as_dict=True)
	if moment(doc) == moment(kept):
		# as stored: HRMS compares them as text, and a page's "09:00" isn't its "9:00:00"
		doc.update({f: kept[f] for f in TIME_FIELDS})


def moment(row) -> tuple:
	return tuple(
		cstr(row.get(f)) if f == "scheduled_on" else row.get(f) and get_time(cstr(row.get(f)))
		for f in TIME_FIELDS
	)


def get_interview_fields() -> dict:
	online = f"eval:doc.{MODE_FIELD}=='Online'"
	offline = f"eval:doc.{MODE_FIELD}=='Offline'"
	return {
		"Interview": [
			{
				"fieldname": MODE_FIELD,
				"fieldtype": "Select",
				"label": "Online or offline",
				"options": "\nOnline\nOffline",
				"insert_after": "to_time",
				# asked of a new one only, so interviews made before this field can still be saved
				"mandatory_depends_on": "eval:doc.__islocal",
			},
			{
				"fieldname": LINK_FIELD,
				"fieldtype": "Data",
				"options": "URL",
				"label": "Meeting link",
				"insert_after": MODE_FIELD,
				"depends_on": online,
				"mandatory_depends_on": online,
			},
			{
				"fieldname": PLACE_FIELD,
				"fieldtype": "Data",
				"label": "Place",
				"insert_after": LINK_FIELD,
				"depends_on": offline,
				"mandatory_depends_on": offline,
			},
		]
	}
