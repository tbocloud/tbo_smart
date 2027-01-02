"""Deleting a job applicant or a job opening with everything made while hiring
(docs/hub-leads-api.md §2.39). The ERP refuses to delete a record others link to, so an applicant
once interviewed could never be deleted: the hub shows what would go (`delete_plan`), and on HR's
word `delete_with_records` deletes it all, or nothing when any part is refused. Only the records
listed here go; anything else linked to them (an Employee, an onboarding, an appointment letter)
still stops it."""

import hashlib

import frappe
from frappe import _
from frappe.utils import cstr, formatdate

HIRING_ROOTS = {"Job Applicant", "Job Opening"}
# the hub waits 20 seconds for an answer; 200 records took 2 on a laptop
MAX_RECORDS = 500


def delete_plan(doctype: str, name: str) -> dict:
	"""What deleting this applicant or opening takes with it: {title, groups: [{doctype, rows:
	[{name, label}]}], blocked: why it can't be deleted or None, key}; `key` goes back with the
	delete, which is refused when the records are no longer these."""
	doc = frappe.get_doc(doctype, name)
	doc.check_permission("delete")
	groups = find_records(doctype, name)
	return {
		"title": doc.get_title() or name,
		"groups": [{"doctype": kind, "rows": rows} for kind, rows in groups.items() if rows],
		"blocked": why_blocked(groups),
		"key": plan_key(groups),
	}


def delete_with_records(doctype: str, name: str, key: str) -> dict:
	"""Delete the applicant or opening with the records of its plan: {doctype: [name]}. A refusal
	part way raises, so the request saves nothing."""
	groups = find_records(doctype, name)
	if blocked := why_blocked(groups):
		frappe.throw(blocked)
	if key != plan_key(groups):
		frappe.throw(
			_("The records changed since they were listed. Nothing was deleted; look at the list again.")
		)
	files = names(groups["File"])
	if files:
		# Frappe 15 removes a file from the disk with its record, so a delete refused after that
		# would have lost the CVs: off their records first, deleted once the rest is committed
		frappe.db.set_value(
			"File", {"name": ["in", files]}, {"attached_to_doctype": None, "attached_to_name": None}
		)
	# HRMS lets only interviewers delete their feedback, so it goes without asking: a user who may
	# not delete the interview either is refused there, which undoes this
	for kind in ("Interview Feedback", "Interview", "Job Offer", "Job Applicant", "Job Opening"):
		for row in groups[kind]:
			delete_record(kind, row["name"], ignore_permissions=kind == "Interview Feedback")
	if files:
		frappe.enqueue(delete_files, files=files, enqueue_after_commit=True, now=frappe.flags.in_test)
	return {kind: names(rows) for kind, rows in groups.items() if rows}


def find_records(doctype: str, name: str) -> dict[str, list]:
	"""{doctype: [{name, label}]}, the newest first, so an amendment goes before what it amends.
	Read past the user's permissions: a record they can't see must be listed, not trip the delete."""
	if doctype == "Job Opening":
		openings = rows_of(doctype, {"name": name}, lambda r: r.job_title, ["job_title"])
		applicants = applicant_rows({"job_title": name})
	else:
		openings = []
		applicants = applicant_rows({"name": name})
	people = {"job_applicant": ["in", names(applicants)]}
	whose = {row["name"]: row["label"] for row in applicants}
	kind = "interview_type" if frappe.get_meta("Interview").has_field("interview_type") else "interview_round"
	interviews = rows_of(
		"Interview",
		people,
		lambda r: told(whose.get(r.job_applicant), r[kind], r.scheduled_on and formatdate(r.scheduled_on)),
		["job_applicant", kind, "scheduled_on"],
	)
	interviewed = {row["name"]: row["label"] for row in interviews}
	offers = rows_of("Job Offer", people, lambda r: whose.get(r.job_applicant), ["job_applicant"])
	offered = {row["name"]: row["label"] for row in offers}
	groups = {
		"Job Opening": openings,
		"Job Applicant": applicants,
		"Interview": interviews,
		"Interview Feedback": rows_of(
			"Interview Feedback",
			{"interview": ["in", names(interviews)]},
			lambda r: told(interviewed.get(r.interview), r.interviewer),
			["interview", "interviewer"],
		),
		"Job Offer": offers,
		# its offer's on_trash deletes it (tbo_joining_details.delete_with_offer)
		"TBO Joining Details": rows_of(
			"TBO Joining Details", {"name": ["in", names(offers)]}, lambda r: offered.get(r.name)
		),
	}
	groups["File"] = [
		row
		for kind, rows in groups.items()
		for row in rows_of(
			"File",
			{"attached_to_doctype": kind, "attached_to_name": ["in", names(rows)]},
			lambda r: r.file_name,
			["file_name"],
		)
	]
	return groups


def told(*parts) -> str:
	return " · ".join(part for part in parts if part)


def applicant_rows(filters: dict) -> list[dict]:
	return rows_of("Job Applicant", filters, lambda r: r.applicant_name, ["applicant_name"])


def rows_of(doctype: str, filters: dict, label, fields: list | None = None) -> list[dict]:
	if any(value == ["in", []] for value in filters.values()):
		return []
	rows = frappe.get_all(
		doctype, filters=filters, fields=["name", *(fields or [])], order_by="creation desc, name desc"
	)
	return [{"name": row.name, "label": cstr(label(row)) or row.name} for row in rows]


def names(rows: list[dict]) -> list[str]:
	return [row["name"] for row in rows]


def why_blocked(groups: dict) -> str | None:
	"""Why nothing may be deleted: someone was hired, or there is too much for one request."""
	employees = {}
	meta = frappe.get_meta("Employee")
	# HRMS 16 links the employee to the offer too
	for field, kind in (("job_applicant", "Job Applicant"), ("job_offer", "Job Offer")):
		linked = names(groups[kind])
		if linked and meta.has_field(field):
			employees.update(
				frappe.get_all(
					"Employee",
					filters={field: ["in", linked]},
					fields=["name", "employee_name"],
					as_list=True,
				)
			)
	if employees:
		hired = ", ".join(f"{person} ({name})" for name, person in sorted(employees.items()))
		return _(
			"An employee was already created: {0}. Their hiring records are kept, so nothing can be deleted."
		).format(hired)
	total = sum(len(rows) for rows in groups.values())
	if total > MAX_RECORDS:
		return _(
			"This would delete {0} records, more than the {1} that can go at once. Delete some of the applicants first."
		).format(total, MAX_RECORDS)
	return None


def plan_key(groups: dict) -> str:
	listed = sorted((kind, row["name"]) for kind, rows in groups.items() for row in rows)
	return hashlib.sha256(frappe.as_json(listed).encode()).hexdigest()


def delete_record(doctype: str, name: str, ignore_permissions: bool = False) -> None:
	"""Delete it, cancelled first when submitted."""
	# HRMS says things as it cancels; the hub shows the first message, which must be the refusal
	frappe.clear_messages()
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus == 1:
		doc.flags.ignore_permissions = ignore_permissions
		doc.cancel()
	frappe.delete_doc(doctype, name, ignore_permissions=ignore_permissions)


def delete_files(files: list[str]) -> None:
	for name in files:
		frappe.delete_doc("File", name, ignore_permissions=True)
