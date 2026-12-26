"""How an interview is held (docs/hub-leads-api.md §2.39): online with a meeting link, or offline
at a place. HRMS's Interview says neither, so these fields are added to it; the hub asks them as
it schedules an interview and puts them in its emails."""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

MODE_FIELD = "tbo_interview_mode"
LINK_FIELD = "tbo_meeting_link"
PLACE_FIELD = "tbo_interview_place"


def setup_interviews() -> None:
	"""The Interview fields, on install and every migrate; nothing on a site without HRMS."""
	if frappe.db.exists("DocType", "Interview"):
		create_custom_fields(get_interview_fields(), ignore_validate=True)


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
