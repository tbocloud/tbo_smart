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
	"Leave Allocation",
	"Compensatory Leave Request",
	"Leave Encashment",
	"Leave Policy",
	"Holiday List",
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
	"Leave Encashment",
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
# the small setup records a form's Link field may create on the spot, when the site has none
# that fits (an Interview Type for a new Interview): each fills in with its own form
SETUP_DOCTYPES = {
	"Interview Type",
	"Designation",
	"Employment Type",
	"Leave Type",
	"Shift Type",
	"Expense Claim Type",
	"Skill",
}
# a Link field offering only the records that fit what the form already holds, as the desk's
# own form does: {(doctype, fieldname): {target field: value, or {"field": form fieldname}}}
LINK_FILTERS = {
	("Employee Onboarding", "job_offer"): {"job_applicant": {"field": "job_applicant"}, "docstatus": 1},
}
# the rows a form fills in itself, as the desk's form does in its grid, besides every required
# table (an Interview Type's expected skills): {doctype: table fieldname}
FORM_TABLES = {"Expense Claim": "expenses"}
# a row's field the desk's form fills from another of the row as it is typed, left off the form
# and filled the same way: {(row doctype, fieldname): fieldname it copies}
ROW_COPIES = {("Expense Claim Detail", "sanctioned_amount"): "amount"}
# a required field HRMS sets itself as the record is saved, left off the form while it does
# (a claim's rate is 1, in the company's currency, unless multi-currency claims are on)
SAVE_FILLED = {
	("Expense Claim", "exchange_rate"): lambda: not multi_currency_claims(),
}
# a field fetched from another record that the form asks for all the same while this holds:
# a claim in another currency needs one, and an employee without a salary currency gives none
ASKED_FETCHED = {
	("Expense Claim", "currency"): lambda: multi_currency_claims(),
}
# a template whose activities the desk copies into the record as it is picked
BOARDING_TEMPLATES = {
	"Employee Onboarding": ("employee_onboarding_template", "Employee Onboarding Template"),
	"Employee Separation": ("employee_separation_template", "Employee Separation Template"),
}
# a record made from another, as the desk's Create menu makes it: {(from, to): mapper}
MAPPERS = {
	(
		"Employee Onboarding",
		"Employee",
	): "hrms.hr.doctype.employee_onboarding.employee_onboarding.make_employee",
}
# what a submitted record offers, besides being opened: {doctype: {action: check on its row}}
DONE_ACTIONS = {
	"Employee Onboarding": {
		"create_employee": lambda row: not row.get("employee"),
		"complete": lambda row: row.get("boarding_status") in ("Pending", "In Process"),
	},
}
DONE_ACTION_FIELDS = {"Employee Onboarding": ["employee", "boarding_status"]}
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
def get_hr_list(
	doctype: str,
	filters: dict | str | None = None,
	search: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""One record type's own list for the hub: {doctype, columns: [{fieldname, label, fieldtype,
	options}], rows, actions, can_create, submittable}. The columns are its title and the fields
	HRMS lists (never private text), with status where it has one; the rows its latest LIST_LIMIT
	the acting user may read, narrowed by `filters` ({column: value}, and docstatus) and `search`
	(in the ID and title); `actions` what act_on_hr_record does to one still in draft, and each
	submitted row's `done_actions` what it offers after (DONE_ACTIONS)."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, READ_DOCTYPES | CREATE_DOCTYPES | SETUP_DOCTYPES)
		if not has(doctype):
			return {"doctype": doctype, "missing": True}
		meta = frappe.get_meta(doctype)
		columns = list_columns(meta)
		extra = [f for f in DONE_ACTION_FIELDS.get(doctype, []) if meta.has_field(f)]
		fields = ["name", "docstatus", "modified", *(c["fieldname"] for c in columns), *extra]
		rows = frappe.get_list(
			doctype,
			fields=list(dict.fromkeys(fields)),
			filters=list_filters(columns, filters),
			or_filters=search_filters(meta, search),
			limit_page_length=LIST_LIMIT,
			order_by="modified desc",
		)
		checks = DONE_ACTIONS.get(doctype, {})
		for row in rows:
			if cint(row.docstatus) == 1 and checks:
				row["done_actions"] = [action for action, fits in checks.items() if fits(row)]
		return {
			"doctype": doctype,
			"columns": columns,
			"rows": rows,
			"actions": list_actions(doctype, meta),
			"submittable": bool(meta.is_submittable),
			"can_create": doctype in CREATE_DOCTYPES | SETUP_DOCTYPES
			and bool(frappe.has_permission(doctype, "create")),
		}


def list_filters(columns: list[dict], filters: dict | str | None) -> list:
	"""[[field, "=", value]] for the asked filters on the list's own columns (and docstatus);
	any other field is left out, so private text can't be probed."""
	asked = frappe.parse_json(filters) if isinstance(filters, str) else filters or {}
	allowed = {c["fieldname"] for c in columns} | {"docstatus"}
	return [
		[field, "=", value] for field, value in asked.items() if field in allowed and value not in (None, "")
	]


def search_filters(meta, search: str | None) -> list | None:
	"""Words in the ID or the title."""
	if not (search or "").strip():
		return None
	like = f"%{search.strip()}%"
	title = meta.title_field if meta.title_field and meta.has_field(meta.title_field) else None
	return [["name", "like", like]] + ([[title, "like", like]] if title else [])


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
		{
			"fieldname": f.fieldname,
			"label": _(f.label or f.fieldname),
			"fieldtype": f.fieldtype,
			"options": f.options if f.fieldtype in ("Select", "Link") else None,
		}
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
def get_hr_form(
	doctype: str,
	from_doctype: str | None = None,
	from_name: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""What a form for a new `doctype` asks: {doctype, submittable, fields: [{fieldname, label,
	fieldtype, options, reqd, default, description, can_create, link_filters}], tables:
	[{fieldname, label, reqd, fields}]}: the fields to fill (required ones first, then those HRMS
	lists, filters by or marks bold), with the defaults a new record starts with, or those of the
	record mapped from `from_doctype` `from_name` (an Employee from its onboarding, MAPPERS). A
	doctype named by hand (Prompt) asks its name first (`__newname`); a Link field says whether its
	record may be created on the spot and which of its records fit (LINK_FILTERS). `tables` are the
	rows the form fills in (FORM_TABLES: an expense claim's expenses), each field with the
	default a new row starts with."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, CREATE_DOCTYPES | SETUP_DOCTYPES)
		if not has(doctype):
			frappe.throw(_("{0} isn't installed on this site.").format(doctype))
		if not frappe.has_permission(doctype, "create"):
			frappe.throw(_("You may not create {0}.").format(_(doctype)), frappe.PermissionError)
		meta = frappe.get_meta(doctype)
		blank = mapped_doc(doctype, from_doctype, from_name) if from_doctype else frappe.new_doc(doctype)
		creatable = creatable_setup()
		fields = [form_field(doctype, f, blank, creatable) for f in form_fields(meta)]
		if named_by_hand(meta):
			fields.insert(
				0,
				{
					"fieldname": "__newname",
					"label": _("{0} name").format(_(doctype)),
					"fieldtype": "Data",
					"options": None,
					"reqd": 1,
					"default": None,
					"description": None,
					"can_create": False,
					"link_filters": None,
				},
			)
		return {
			"doctype": doctype,
			"submittable": bool(meta.is_submittable),
			"fields": sorted(fields, key=lambda f: -f["reqd"]),
			"tables": [form_table(table, blank, creatable) for table in form_tables(meta)],
		}


def form_field(doctype: str, f, blank, creatable: set) -> dict:
	"""A field of the form, with the value `blank` (the new record or row) starts with."""
	value = blank.get(f.fieldname)
	return {
		"fieldname": f.fieldname,
		"label": _(f.label or f.fieldname),
		"fieldtype": f.fieldtype,
		"options": f.options,
		"reqd": cint(f.reqd or f.fieldname == naming_field(frappe.get_meta(doctype))),
		"default": str(value) if value is not None else None,
		"description": _(f.description) if f.description else None,
		"can_create": f.fieldtype == "Link" and f.options in creatable,
		"link_filters": LINK_FILTERS.get((doctype, f.fieldname)),
	}


def form_table(table, doc, creatable: set) -> dict:
	"""A table of rows the form fills in: its fields, with the defaults a new row of `doc` starts
	with."""
	row = frappe.new_doc(table.options, parent_doc=doc, parentfield=table.fieldname)
	return {
		"fieldname": table.fieldname,
		"label": _(table.label or table.fieldname),
		"reqd": cint(table.reqd),
		"fields": [
			form_field(table.options, f, row, creatable) for f in form_fields(frappe.get_meta(table.options))
		],
	}


def form_tables(meta) -> list:
	"""The doctype's tables the form fills in: the required ones, which the record can't be saved
	without, and FORM_TABLES; each only when its rows have a field to fill."""
	return [
		f
		for f in meta.fields
		if f.fieldtype == "Table"
		and (f.reqd or FORM_TABLES.get(meta.name) == f.fieldname)
		and form_fields(frappe.get_meta(f.options))
	]


def creatable_setup() -> set:
	"""The SETUP_DOCTYPES the acting user may create."""
	return {
		doctype for doctype in SETUP_DOCTYPES if has(doctype) and frappe.has_permission(doctype, "create")
	}


def multi_currency_claims() -> bool:
	"""Whether expense claims may be in another currency. An HRMS with the exchange rate but
	before the setting (v16 until Aug 2026) always allows it, so the form asks for the rate."""
	if not frappe.get_meta("HR Settings").has_field("enable_multi_currency_expense_claim"):
		return True
	return bool(frappe.db.get_single_value("HR Settings", "enable_multi_currency_expense_claim"))


def named_by_hand(meta) -> bool:
	return (meta.autoname or "").lower() == "prompt"


def naming_field(meta) -> str | None:
	"""The field a doctype is named by (autoname field:<fieldname>, e.g. an Interview Type's name),
	which the form asks for first, whatever its own settings."""
	autoname = meta.autoname or ""
	return autoname[len("field:") :] if autoname.startswith("field:") else None


def mapped_doc(doctype: str, from_doctype: str, from_name: str):
	"""The new `doctype` the desk's Create menu makes from `from_name` (MAPPERS), with the same
	checks (an Employee only once the onboarding's required tasks are done)."""
	mapper = MAPPERS.get((from_doctype, doctype))
	if not mapper:
		frappe.throw(_("{0} can't be made from {1} here.").format(_(doctype), _(from_doctype)))
	frappe.has_permission(from_doctype, "read", from_name, throw=True)
	return frappe.get_attr(mapper)(from_name)


def form_fields(meta) -> list:
	"""The fields a person fills: editable inputs that are required, listed, filtered by, bold or
	name the record (naming_field); not those filled from another record (fetch_from, unless
	ASKED_FETCHED) or of the row (ROW_COPIES), those HRMS fills as it saves (SAVE_FILLED) or those shown only on a
	condition."""
	named_by = naming_field(meta)
	return [
		f
		for f in meta.fields
		if f.fieldtype in INPUT_TYPES
		and not f.hidden
		and not f.read_only
		and (not f.fetch_from or ASKED_FETCHED.get((meta.name, f.fieldname), lambda: False)())
		and f.fieldname not in PRIVATE_FIELDS | {"naming_series", "amended_from"}
		and (f.reqd or f.in_list_view or f.in_standard_filter or f.bold or f.fieldname == named_by)
		and (f.reqd or f.fieldname == named_by or not f.depends_on)
		and (meta.name, f.fieldname) not in ROW_COPIES
		and not SAVE_FILLED.get((meta.name, f.fieldname), lambda: False)()
	]


@frappe.whitelist()
def search_hr_link(
	doctype: str,
	txt: str = "",
	filters: dict | str | None = None,
	acting_user: str | None = None,
) -> list[dict]:
	"""[{value, label}] of the records of `doctype` matching `txt` that the acting user may read,
	for a Link field of one of the forms or a list's filter; `filters` ({field: value}, the form's
	LINK_FILTERS) narrow them to those that fit, on the doctype's own fields and docstatus."""
	with acting_as(acting_user, HR_ROLES):
		if doctype not in link_targets():
			frappe.throw(_("{0} isn't open to the hub.").format(doctype), frappe.PermissionError)
		meta = frappe.get_meta(doctype)
		asked = frappe.parse_json(filters) if isinstance(filters, str) else filters or {}
		fits = [
			[field, "=", value]
			for field, value in asked.items()
			if (field == "docstatus" or meta.has_field(field)) and field not in PRIVATE_FIELDS
		]
		title = meta.title_field if meta.title_field and meta.has_field(meta.title_field) else None
		like = f"%{txt.strip()}%"
		or_filters = [["name", "like", like]] + ([[title, "like", like]] if title else [])
		rows = frappe.get_list(
			doctype,
			fields=["name", *([title] if title else [])],
			filters=fits,
			or_filters=or_filters if txt.strip() else None,
			limit_page_length=SEARCH_LIMIT,
			order_by="modified desc",
		)
		return [{"value": r.name, "label": r.get(title) if title and r.get(title) else r.name} for r in rows]


def link_targets() -> set:
	"""The doctypes the forms' Link fields and the lists' Link columns point at; worked out
	once a request, as every keystroke in a Link field searches."""
	if getattr(frappe.local, "hub_hr_link_targets", None) is None:
		frappe.local.hub_hr_link_targets = find_link_targets()
	return frappe.local.hub_hr_link_targets


def find_link_targets() -> set:
	targets = set()
	for doctype in CREATE_DOCTYPES | SETUP_DOCTYPES:
		if has(doctype):
			meta = frappe.get_meta(doctype)
			metas = [meta] + [frappe.get_meta(t.options) for t in form_tables(meta)]
			targets |= {f.options for m in metas for f in form_fields(m) if f.fieldtype == "Link"}
	for doctype in READ_DOCTYPES | CREATE_DOCTYPES:
		if has(doctype):
			targets |= {
				c["options"] for c in list_columns(frappe.get_meta(doctype)) if c["fieldtype"] == "Link"
			}
	return targets


# ---------- doing ----------


@frappe.whitelist(methods=["POST"])
def create_hr_record(
	doctype: str,
	values: dict | str,
	submit: int = 0,
	from_doctype: str | None = None,
	from_name: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Create a record from a form's `values` (only its own fields are taken, and its tables'
	rows: [{field: value}]), submitted too when `submit` and the doctype is submittable; made from `from_doctype` `from_name` when given
	(MAPPERS), as the desk's Create menu does. A boarding record picks up its template's
	activities, as the desk's form copies them in. Returns {doctype, name, docstatus}."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, CREATE_DOCTYPES | SETUP_DOCTYPES)
		if not has(doctype):
			frappe.throw(_("{0} isn't installed on this site.").format(doctype))
		values = frappe.parse_json(values) if isinstance(values, str) else values or {}
		meta = frappe.get_meta(doctype)
		allowed = {f.fieldname for f in form_fields(meta)}
		doc = mapped_doc(doctype, from_doctype, from_name) if from_doctype else frappe.new_doc(doctype)
		doc.update({k: v for k, v in values.items() if k in allowed and v not in (None, "")})
		for table in form_tables(meta):
			for row in values.get(table.fieldname) or []:
				doc.append(table.fieldname, table_row(table.options, row))
		if named_by_hand(meta):
			doc.set("__newname", (values.get("__newname") or "").strip())
		copy_template_activities(doc)
		doc.insert()
		if cint(submit) and meta.is_submittable:
			doc.submit()
		return {"doctype": doctype, "name": doc.name, "docstatus": doc.docstatus}


def table_row(doctype: str, values: dict) -> dict:
	"""A row from the form's values: only its own fields, with those the desk's form copies from
	another of the row (ROW_COPIES) filled the same way."""
	allowed = {f.fieldname for f in form_fields(frappe.get_meta(doctype))}
	row = {k: v for k, v in (values or {}).items() if k in allowed and v not in (None, "")}
	for (row_doctype, fieldname), source in ROW_COPIES.items():
		if row_doctype == doctype and source in row:
			row[fieldname] = row[source]
	return row


def copy_template_activities(doc) -> None:
	"""An onboarding or separation's activities from its template, when it has none yet: the
	desk's form copies them in as the template is picked, and submitting makes them tasks."""
	template = BOARDING_TEMPLATES.get(doc.doctype)
	if not template or doc.get("activities") or not doc.get(template[0]):
		return
	from hrms.controllers.employee_boarding_controller import get_onboarding_details

	for activity in get_onboarding_details(doc.get(template[0]), template[1]):
		doc.append("activities", activity)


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
		if action == "complete" and doctype == "Employee Onboarding":
			return complete_onboarding(name)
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


def complete_onboarding(name: str) -> dict:
	"""The desk's Mark as Completed: every task of the onboarding done, its project too."""
	doc = frappe.get_doc("Employee Onboarding", name)
	doc.check_permission("write")
	if doc.docstatus != 1:
		frappe.throw(_("Submit the onboarding first."))
	doc.mark_onboarding_as_completed()
	return {"doctype": doc.doctype, "name": doc.name, "docstatus": doc.docstatus}
