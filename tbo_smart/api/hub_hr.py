"""HR work from the TBO Support hub (docs/hub-leads-api.md §2.39).

The hub's HR pages read HRMS here and do HR's work here: they list a step's records and each
record type's own list, open a
form built from the doctype's own fields, create the record and approve, reject or submit it.
Every method runs as the acting user (hub_leads.acting_as) and is refused unless they hold an
HR role (hub_reports.HR_ROLES); within that, the user's own permissions and HRMS's validations
apply, exactly as on the desk. Only the HR doctypes below are reachable, salaries only for the
roles that may read them, and private text (leave reasons, grievance details) is never read.
"""

import frappe
from frappe import _
from frappe.model.workflow import apply_workflow, get_workflow_name
from frappe.utils import cint

from tbo_smart.api.hub_leads import acting_as
from tbo_smart.api.hub_reports import HR_ROLES, MAX_ROWS, SALARY_ROLES, has, parse_list
from tbo_smart.api.mobile.manager import decide_approval, pick_workflow_action

# what the hub's HR pages list
READ_DOCTYPES = {
	"Job Opening",
	"Job Applicant",
	"Interview",
	"Job Offer",
	"Employee",
	"Employee Onboarding",
	"Task",
	"Attendance",
	"Shift Request",
	"Leave Application",
	"Appraisal Cycle",
	"Appraisal",
	"Goal",
	"Employee Performance Feedback",
	"Employee Grievance",
	"Expense Claim",
	"Employee Advance",
	"Travel Request",
	"Loan",
	"Employee Separation",
	"Full and Final Statement",
	"Salary Slip",
	"Additional Salary",
}
# what HR may create from the hub, by the step of the employee journey it belongs to
CREATE_DOCTYPES = {
	"Job Requisition",
	"Job Opening",
	"Job Applicant",
	"Interview",
	"Job Offer",
	"Employee Onboarding",
	"Employee",
	"Attendance",
	"Attendance Request",
	"Shift Assignment",
	"Shift Request",
	"Leave Application",
	"Leave Allocation",
	"Compensatory Leave Request",
	"Appraisal",
	"Goal",
	"Employee Performance Feedback",
	"Employee Grievance",
	"Expense Claim",
	"Employee Advance",
	"Travel Request",
	"Employee Separation",
	"Full and Final Statement",
	"Additional Salary",
	"Salary Structure Assignment",
}
# salaries: only for the roles that may read them (hub_reports.SALARY_ROLES)
PAY_DOCTYPES = {"Salary Slip", "Additional Salary", "Salary Structure Assignment"}
# never read for the hub, whoever asks: reasons, grievance details, bank and pay details
PRIVATE_FIELDS = {
	"description",
	"reason",
	"cause_of_grievance",
	"resolution_detail",
	"bank_ac_no",
	"iban",
	"ctc",
}
STANDARD_FIELDS = {"name", "creation", "modified", "owner", "docstatus"}
# the approvals the mobile app already decides (manager.decide_approval), by doctype
APPROVAL_KINDS = {
	"Leave Application": "leave",
	"Expense Claim": "expense",
	"Employee Advance": "advance",
}
# other doctypes approved by setting a status, then submitting
STATUS_APPROVALS = {"Shift Request": "status"}
# the field types a form offers
INPUT_TYPES = {
	"Data",
	"Select",
	"Link",
	"Date",
	"Datetime",
	"Time",
	"Check",
	"Int",
	"Float",
	"Currency",
	"Percent",
	"Small Text",
	"Text",
	"Long Text",
	"Phone",
}
SEARCH_LIMIT = 20
# a record type's own list on the hub: its latest records, and at most this many columns
LIST_LIMIT = 100
LIST_COLUMNS = 6
# what a list column can show
LIST_TYPES = INPUT_TYPES - {"Small Text", "Text", "Long Text"}


def allow(doctype: str, allowed: set) -> None:
	"""Refuse a doctype outside `allowed`, and salaries to anyone who may not read them."""
	if doctype not in allowed:
		frappe.throw(_("{0} isn't open to the hub.").format(doctype), frappe.PermissionError)
	if doctype in PAY_DOCTYPES and not set(frappe.get_roles()) & SALARY_ROLES:
		frappe.throw(_("Salaries are for HR Managers."), frappe.PermissionError)


# ---------- reading ----------


@frappe.whitelist()
def get_hr_rows(
	doctype: str, fields: list | str, filters: list | str | None = None, acting_user: str | None = None
) -> dict:
	"""{rows} of one HR doctype the acting user may read, with the asked fields the site has
	(HRMS versions differ); {missing: true} when the site hasn't the doctype."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, READ_DOCTYPES)
		if not has(doctype):
			return {"missing": True}
		meta = frappe.get_meta(doctype)

		def readable(field: str) -> bool:
			return field not in PRIVATE_FIELDS and (field in STANDARD_FIELDS or meta.has_field(field))

		wanted = [f for f in parse_list(fields) or ["name"] if readable(f)]
		rows = frappe.get_list(
			doctype,
			fields=wanted,
			# a filter on a field the site hasn't is left out: the hub checks its rows again
			filters=[f for f in parse_list(filters) or [] if readable(f[0])],
			limit_page_length=MAX_ROWS,
			order_by="creation desc",
		)
		return {"rows": rows}


@frappe.whitelist()
def get_hr_list(doctype: str, acting_user: str | None = None) -> dict:
	"""One record type's own list for the hub: {doctype, columns: [{fieldname, label, fieldtype}],
	rows, actions, can_create}. The columns are its title and the fields HRMS lists (never private
	text), with status where it has one; the rows its latest LIST_LIMIT the acting user may read;
	`actions` what act_on_hr_record does to one still in draft."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, READ_DOCTYPES | CREATE_DOCTYPES)
		if not has(doctype):
			return {"doctype": doctype, "missing": True}
		meta = frappe.get_meta(doctype)
		columns = list_columns(meta)
		fields = ["name", "docstatus", "modified", *(c["fieldname"] for c in columns)]
		rows = frappe.get_list(
			doctype,
			fields=list(dict.fromkeys(fields)),
			limit_page_length=LIST_LIMIT,
			order_by="modified desc",
		)
		return {
			"doctype": doctype,
			"columns": columns,
			"rows": rows,
			"actions": list_actions(doctype, meta),
			"can_create": doctype in CREATE_DOCTYPES and bool(frappe.has_permission(doctype, "create")),
		}


def list_columns(meta) -> list[dict]:
	"""The title field, then the fields HRMS shows in its list view, then status."""
	usable = [
		f
		for f in meta.fields
		if f.fieldtype in LIST_TYPES and not f.hidden and f.fieldname not in PRIVATE_FIELDS
	]
	picked = [f for f in usable if f.fieldname == meta.title_field]
	picked += [f for f in usable if f.in_list_view and f not in picked]
	picked += [f for f in usable if f.fieldname == "status" and f not in picked]
	return [
		{"fieldname": f.fieldname, "label": _(f.label or f.fieldname), "fieldtype": f.fieldtype}
		for f in picked[:LIST_COLUMNS]
	]


def list_actions(doctype: str, meta) -> list[str]:
	"""What act_on_hr_record does to a draft of `doctype`: approve and reject where it has an
	approval (its own, a status or a workflow), else submit where it is submittable."""
	if doctype in APPROVAL_KINDS or doctype in STATUS_APPROVALS or get_workflow_name(doctype):
		return ["approve", "reject"]
	return ["submit"] if meta.is_submittable else []


# ---------- the form ----------


@frappe.whitelist()
def get_hr_form(doctype: str, acting_user: str | None = None) -> dict:
	"""What a form for a new `doctype` asks: {doctype, submittable, fields: [{fieldname, label,
	fieldtype, options, reqd, default, description}]}: the fields to fill (required ones first,
	then those HRMS lists, filters by or marks bold), with the defaults a new record starts with."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, CREATE_DOCTYPES)
		if not has(doctype):
			frappe.throw(_("{0} isn't installed on this site.").format(doctype))
		if not frappe.has_permission(doctype, "create"):
			frappe.throw(_("You may not create {0}.").format(_(doctype)), frappe.PermissionError)
		meta = frappe.get_meta(doctype)
		blank = frappe.new_doc(doctype)
		fields = [
			{
				"fieldname": f.fieldname,
				"label": _(f.label or f.fieldname),
				"fieldtype": f.fieldtype,
				"options": f.options,
				"reqd": cint(f.reqd),
				"default": str(blank.get(f.fieldname)) if blank.get(f.fieldname) is not None else None,
				"description": _(f.description) if f.description else None,
			}
			for f in form_fields(meta)
		]
		return {
			"doctype": doctype,
			"submittable": bool(meta.is_submittable),
			"fields": sorted(fields, key=lambda f: -f["reqd"]),
		}


def form_fields(meta) -> list:
	"""The fields a person fills: editable inputs that are required, listed, filtered by or bold;
	not those filled from another record (fetch_from) or shown only on a condition."""
	return [
		f
		for f in meta.fields
		if f.fieldtype in INPUT_TYPES
		and not f.hidden
		and not f.read_only
		and not f.fetch_from
		and f.fieldname not in PRIVATE_FIELDS | {"naming_series", "amended_from"}
		and (f.reqd or f.in_list_view or f.in_standard_filter or f.bold)
		and (f.reqd or not f.depends_on)
	]


@frappe.whitelist()
def search_hr_link(doctype: str, txt: str = "", acting_user: str | None = None) -> list[dict]:
	"""[{value, label}] of the records of `doctype` matching `txt` that the acting user may read,
	for a Link field of one of the forms."""
	with acting_as(acting_user, HR_ROLES):
		if doctype not in link_targets():
			frappe.throw(_("{0} isn't open to the hub.").format(doctype), frappe.PermissionError)
		meta = frappe.get_meta(doctype)
		title = meta.title_field if meta.title_field and meta.has_field(meta.title_field) else None
		like = f"%{txt.strip()}%"
		or_filters = [["name", "like", like]] + ([[title, "like", like]] if title else [])
		rows = frappe.get_list(
			doctype,
			fields=["name", *([title] if title else [])],
			or_filters=or_filters if txt.strip() else None,
			limit_page_length=SEARCH_LIMIT,
			order_by="modified desc",
		)
		return [{"value": r.name, "label": r.get(title) if title and r.get(title) else r.name} for r in rows]


def link_targets() -> set:
	"""The doctypes the forms' Link fields point at."""
	targets = set()
	for doctype in CREATE_DOCTYPES:
		if has(doctype):
			targets |= {f.options for f in form_fields(frappe.get_meta(doctype)) if f.fieldtype == "Link"}
	return targets


# ---------- doing ----------


@frappe.whitelist(methods=["POST"])
def create_hr_record(
	doctype: str, values: dict | str, submit: int = 0, acting_user: str | None = None
) -> dict:
	"""Create a record from a form's `values` (only its own fields are taken), submitted too
	when `submit` and the doctype is submittable. Returns {doctype, name, docstatus}."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, CREATE_DOCTYPES)
		values = frappe.parse_json(values) if isinstance(values, str) else values or {}
		meta = frappe.get_meta(doctype)
		allowed = {f.fieldname for f in form_fields(meta)}
		doc = frappe.new_doc(doctype)
		doc.update({k: v for k, v in values.items() if k in allowed and v not in (None, "")})
		doc.insert()
		if cint(submit) and meta.is_submittable:
			doc.submit()
		return {"doctype": doctype, "name": doc.name, "docstatus": doc.docstatus}


@frappe.whitelist(methods=["POST"])
def act_on_hr_record(
	doctype: str, name: str, action: str, reason: str | None = None, acting_user: str | None = None
) -> dict:
	"""approve, reject or submit a draft. Leave, expense claims and advances go through the
	mobile app's approval path (its workflow, approver and own-record rules); a Shift Request
	takes the status, then is submitted; anything else is submitted. A rejection needs a reason.
	Returns {doctype, name, docstatus}."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, CREATE_DOCTYPES | READ_DOCTYPES)
		if action not in ("approve", "reject", "submit"):
			frappe.throw(_("Action must be approve, reject or submit."))
		approve = action != "reject"
		if action != "submit" and doctype in APPROVAL_KINDS:
			decide_approval(APPROVAL_KINDS[doctype], name, approve, reason)
			return {
				"doctype": doctype,
				"name": name,
				"docstatus": frappe.db.get_value(doctype, name, "docstatus"),
			}
		if not approve and not (reason or "").strip():
			frappe.throw(_("Give a reason for the rejection."))
		doc = frappe.get_doc(doctype, name)
		if doc.docstatus != 0:
			frappe.throw(_("{0} {1} has already been decided.").format(_(doctype), name))
		if action != "submit" and get_workflow_name(doctype):
			apply_workflow(doc.as_dict(), pick_workflow_action(doc, approve))
			doc.reload()
		elif action != "submit" and doctype in STATUS_APPROVALS:
			doc.set(STATUS_APPROVALS[doctype], "Approved" if approve else "Rejected")
			doc.submit()
		elif action == "submit" or approve:
			doc.submit()
		else:
			frappe.throw(_("{0} can't be rejected here: it has no approval.").format(_(doctype)))
		if reason:
			doc.add_comment(
				"Comment", text=_("{0}: {1}").format(_("Approved") if approve else _("Rejected"), reason)
			)
		return {"doctype": doctype, "name": doc.name, "docstatus": doc.docstatus}
