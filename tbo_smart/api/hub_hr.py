"""HR work from the TBO Support hub (docs/hub-leads-api.md §2.39).

The hub's HR pages read HRMS here and do HR's work here: they list a step's records and each
record type's own list, open any record laid out as the desk's form (every field the user may
read, its tabs, sections and tables), and create, edit, submit, cancel, amend or delete it, run
its workflow, attach files, and approve or reject it.
Every method runs as the acting user (hub_leads.acting_as) and is refused unless they hold an
HR role (hub_reports.HR_ROLES); within that, the user's own permissions and HRMS's validations
apply, exactly as on the desk. Only the HR doctypes below are reachable, salaries and pay and bank
details only for the roles that may read them; private text (leave reasons, grievance details)
stays out of lists and dashboards and shows on a record's own page, as on the desk. A call that
names the hub's company (`erp_company`) lists and searches that company's records only.
"""

import base64
import os

import frappe
from frappe import _
from frappe.model.workflow import apply_workflow, get_transitions, get_workflow_name
from frappe.utils import cint, now_datetime

from tbo_smart.api.hub_leads import acting_as
from tbo_smart.api.hub_reports import HR_ROLES, MAX_ROWS, SALARY_ROLES, has, parse_list
from tbo_smart.api.mobile.manager import decide_approval, pick_workflow_action
from tbo_smart.hiring_delete import HIRING_ROOTS, delete_plan, delete_with_records
from tbo_smart.interviews import move_interview
from tbo_smart.lead_pipeline.lead_files import MAX_FILE_BYTES, TYPES
from tbo_smart.sales import company_scope
from tbo_smart.tbo_smart.doctype.tbo_joining_details.tbo_joining_details import PERSONAL_FIELDS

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
	"Interview Round",
	"Job Applicant Source",
	"Grievance Type",
	"Purpose of Travel",
	"Skill",
	"Shift Location",
	"Branch",
	"Employee Grade",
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
# a claim in another currency needs one, and an employee without a salary currency gives none;
# HRMS 15 fetches an offer's required designation from an applicant who may have none
ASKED_FETCHED = {
	("Job Offer", "designation"): lambda: True,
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
	("Job Offer", "Employee"): "tbo_smart.api.hub_hr.employee_from_offer",
}
# what a submitted record offers, besides being opened: {doctype: {action: check on its row}}
DONE_ACTIONS = {
	"Employee Onboarding": {
		"create_employee": lambda row: not row.get("employee"),
		"complete": lambda row: row.get("boarding_status") in ("Pending", "In Process"),
	},
}
DONE_ACTION_FIELDS = {"Employee Onboarding": ["employee", "boarding_status"]}
# the rest of HRMS the hub's record pages and lists reach (v1.44): the employee journey's
# other records and the setup they rest on
MORE_DOCTYPES = {
	# hire
	"Staffing Plan",
	"Employee Referral",
	"Interview Feedback",
	"Appointment Letter",
	"Interview Round",
	"Job Applicant Source",
	"Job Offer Term Template",
	"Offer Term",
	"Appointment Letter Template",
	"Employee Onboarding Template",
	"TBO Joining Details",
	# employees
	"Employee Promotion",
	"Employee Transfer",
	"Employee Skill Map",
	"Department",
	"Designation",
	"Branch",
	"Employee Grade",
	"Employment Type",
	"Employee Group",
	"Skill",
	"Identification Document Type",
	"Employee Health Insurance",
	# attendance and shifts
	"Employee Checkin",
	"Attendance Request",
	"Shift Assignment",
	"Shift Schedule",
	"Shift Schedule Assignment",
	"Shift Type",
	"Shift Location",
	# leave
	"Leave Policy Assignment",
	"Leave Type",
	"Leave Period",
	"Leave Block List",
	# grow
	"Appraisal Template",
	"KRA",
	"Employee Feedback Criteria",
	"Training Program",
	"Training Event",
	"Training Feedback",
	"Training Result",
	"Grievance Type",
	# expenses
	"Vehicle Log",
	"Purpose of Travel",
	"Vehicle Service Item",
	"Expense Claim Type",
	# exit
	"Exit Interview",
	"Gratuity",
	"Employee Separation Template",
	"Gratuity Rule",
	# payroll
	"Payroll Entry",
	"Salary Structure",
	"Employee Incentive",
	"Retention Bonus",
	"Employee Benefit Application",
	"Employee Benefit Claim",
	"Employee Tax Exemption Declaration",
	"Employee Tax Exemption Proof Submission",
	"Employee Other Income",
	"Salary Withholding",
	"Salary Component",
	"Payroll Period",
	"Income Tax Slab",
	"Employee Tax Exemption Category",
	"Employee Tax Exemption Sub Category",
}
# salaries and pay: only for the roles that may read them (hub_reports.SALARY_ROLES)
PAY_DOCTYPES = {
	"Salary Slip",
	"Additional Salary",
	"Salary Structure Assignment",
	"Payroll Entry",
	"Salary Structure",
	"Salary Component",
	"Employee Incentive",
	"Retention Bonus",
	"Employee Benefit Application",
	"Employee Benefit Claim",
	"Employee Tax Exemption Declaration",
	"Employee Tax Exemption Proof Submission",
	"Employee Other Income",
	"Salary Withholding",
	"Income Tax Slab",
	"Gratuity",
	"Gratuity Rule",
}
# kept out of the hub's lists, dashboards and the older create form, whoever asks: reasons,
# grievance details, bank and pay details (a record's own page shows the text ones to whoever
# may read them on the desk, and PAY_FIELDS only to SALARY_ROLES)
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
# a record's pay and bank details: on its page only for SALARY_ROLES, and kept as they are when
# anyone else saves it
PAY_FIELDS = {
	"ctc",
	"salary_currency",
	"salary_mode",
	"bank_name",
	"bank_ac_no",
	"iban",
	"payroll_cost_center",
}
# every doctype the hub opens as a record (its record page): read, edited and acted on as the
# acting user's own permissions allow
RECORD_DOCTYPES = READ_DOCTYPES | CREATE_DOCTYPES | SETUP_DOCTYPES | MORE_DOCTYPES
# the desk form's buttons a record page offers, each a method of the record taking no
# arguments: {doctype: {method: (label, docstatus it shows in, permission it needs)}}
DOC_METHODS = {
	"Payroll Entry": {
		"fill_employee_details": ("Get Employees", 0, "write"),
		"create_salary_slips": ("Create Salary Slips", 1, "submit"),
		"submit_salary_slips": ("Submit Salary Slips", 1, "submit"),
	},
	"Appraisal Cycle": {
		"set_employees": ("Get Employees", 0, "write"),
		"create_appraisals": ("Create Appraisals", 0, "write"),
		"complete_cycle": ("Complete Cycle", 0, "write"),
	},
	"Shift Type": {"process_auto_attendance": ("Mark Attendance", 0, "write")},
}
# what only arranges the desk's form
BREAK_TYPES = {"Tab Break", "Section Break", "Column Break"}
# what the record page leaves out: it needs the desk's own scripts, or has nothing to fill
UNSHOWN_TYPES = {"Button", "HTML", "Image", "Fold", "Password", "Geolocation", "Signature", "Barcode", "Icon"}
TABLE_TYPES = {"Table", "Table MultiSelect"}
# a value the page sends as "" that is kept as text; any other type takes it as no value
TEXT_TYPES = {
	"Data",
	"Select",
	"Small Text",
	"Text",
	"Long Text",
	"Text Editor",
	"Markdown Editor",
	"HTML Editor",
	"Code",
	"Phone",
	"Autocomplete",
	"Color",
	"Read Only",
}
# what act_on_hr_doc does to a record
DOC_ACTIONS = {"cancel", "amend", "delete", "workflow"}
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
	if doctype in PAY_DOCTYPES and not may_see_pay():
		frappe.throw(_("Salaries are for HR Managers."), frappe.PermissionError)


def may_see_pay() -> bool:
	"""Whether the acting user may read salaries and pay and bank details."""
	return bool(set(frappe.get_roles()) & SALARY_ROLES)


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
			filters=[
				*(f for f in parse_list(filters) or [] if readable(f[0])),
				*company_scope.record_filters(doctype),
			],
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
		allow(doctype, RECORD_DOCTYPES)
		if not has(doctype):
			return {"doctype": doctype, "missing": True}
		meta = frappe.get_meta(doctype)
		columns = list_columns(meta)
		extra = [f for f in DONE_ACTION_FIELDS.get(doctype, []) if meta.has_field(f)]
		fields = ["name", "docstatus", "modified", *(c["fieldname"] for c in columns), *extra]
		rows = frappe.get_list(
			doctype,
			fields=list(dict.fromkeys(fields)),
			filters=[*list_filters(columns, filters), *company_scope.record_filters(doctype)],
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
			"can_create": bool(frappe.has_permission(doctype, "create")),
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
		blank = mapped_doc(doctype, from_doctype, from_name) if from_doctype else blank_doc(doctype)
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
	doc = frappe.get_attr(mapper)(from_name)
	if doctype == "Employee":
		job_offer = (
			from_name
			if from_doctype == "Job Offer"
			else frappe.db.get_value(from_doctype, from_name, "job_offer")
		)
		if job_offer and frappe.db.exists("TBO Joining Details", job_offer):
			frappe.get_doc("TBO Joining Details", job_offer).fill_employee(doc)
		if not doc.first_name:
			# HRMS maps only the whole name, but asks for the first
			doc.first_name = doc.employee_name
	return doc


def employee_from_offer(job_offer: str):
	"""The Employee HRMS maps from an accepted offer, once per offer. HRMS copies the offer's
	status (Accepted), which isn't one an Employee may have."""
	check_awaits_employee(job_offer)
	doc = frappe.get_attr("hrms.hr.doctype.job_offer.job_offer.make_employee")(job_offer)
	doc.status = "Active"
	return doc


def check_awaits_employee(job_offer: str) -> None:
	"""Refuse an offer that wasn't accepted, or that an Employee was made from already."""
	docstatus, status, applicant = frappe.db.get_value(
		"Job Offer", job_offer, ["docstatus", "status", "job_applicant"]
	)
	if docstatus != 1 or status != "Accepted":
		frappe.throw(_("An employee is made from a submitted job offer that was accepted."))
	# HRMS 16 links the employee to the offer, 15 to the applicant
	link = "job_offer" if frappe.get_meta("Employee").has_field("job_offer") else "job_applicant"
	made_from = job_offer if link == "job_offer" else applicant
	employee = made_from and frappe.db.get_value("Employee", {link: made_from})
	if employee:
		frappe.throw(_("Employee {0} was already made from this job offer.").format(employee))


def form_fields(meta) -> list:
	"""The fields a person fills: editable inputs that are required, listed, filtered by, bold,
	name the record (naming_field) or pick its template (BOARDING_TEMPLATES); not those filled from another record (fetch_from, unless
	ASKED_FETCHED) or of the row (ROW_COPIES), those HRMS fills as it saves (SAVE_FILLED) or those shown only on a
	condition."""
	named_by = naming_field(meta)
	template = BOARDING_TEMPLATES.get(meta.name, (None,))[0]
	return [
		f
		for f in meta.fields
		if f.fieldtype in INPUT_TYPES
		and not f.hidden
		and not f.read_only
		and (not f.fetch_from or ASKED_FETCHED.get((meta.name, f.fieldname), lambda: False)())
		and f.fieldname not in PRIVATE_FIELDS | {"naming_series", "amended_from"}
		and (
			f.reqd or f.in_list_view or f.in_standard_filter or f.bold or f.fieldname in (named_by, template)
		)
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
	for a Link field of a record or a list's filter (any doctype they may read, as the desk's own
	search; salaries only for SALARY_ROLES); `filters` ({field: value}, the form's LINK_FILTERS)
	narrow them to those that fit, on the doctype's own fields and docstatus."""
	with acting_as(acting_user, HR_ROLES):
		if not frappe.has_permission(doctype, "read") or (doctype in PAY_DOCTYPES and not may_see_pay()):
			frappe.throw(_("You may not read {0}.").format(_(doctype)), frappe.PermissionError)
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
			filters=[*fits, *company_scope.record_filters(doctype)],
			or_filters=or_filters if txt.strip() else None,
			limit_page_length=SEARCH_LIMIT,
			order_by="modified desc",
		)
		return [{"value": r.name, "label": r.get(title) if title and r.get(title) else r.name} for r in rows]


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
	activities, as the desk's form copies them in, a claim its approver and an onboarding its
	holiday list. Returns {doctype, name, docstatus}."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, CREATE_DOCTYPES | SETUP_DOCTYPES)
		if not has(doctype):
			frappe.throw(_("{0} isn't installed on this site.").format(doctype))
		values = frappe.parse_json(values) if isinstance(values, str) else values or {}
		meta = frappe.get_meta(doctype)
		allowed = {f.fieldname for f in form_fields(meta)}
		doc = mapped_doc(doctype, from_doctype, from_name) if from_doctype else blank_doc(doctype)
		doc.update({k: v for k, v in values.items() if k in allowed and v not in (None, "")})
		for table in form_tables(meta):
			for row in values.get(table.fieldname) or []:
				doc.append(table.fieldname, table_row(table.options, row))
		if named_by_hand(meta):
			doc.set("__newname", (values.get("__newname") or "").strip())
		copy_template_activities(doc)
		fill_from_employee_or_company(doc)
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


def fill_from_employee_or_company(doc) -> None:
	"""What HRMS may refuse the record without and the form doesn't ask: a claim's expense approver
	(the employee's, else their department's) and an onboarding's holiday list (its company's, which
	HRMS 15 takes from the template)."""
	if doc.doctype == "Expense Claim" and doc.employee and not doc.expense_approver:
		from hrms.api import get_expense_approval_details

		doc.expense_approver = get_expense_approval_details(doc.employee).get("expense_approver")
	elif doc.doctype == "Employee Onboarding" and not doc.holiday_list:
		field, template = BOARDING_TEMPLATES[doc.doctype]
		company = doc.company
		if doc.get(field) and frappe.get_meta(template).has_field("company"):
			company = frappe.db.get_value(template, doc.get(field), "company") or company
		if company:
			doc.holiday_list = frappe.get_cached_value("Company", company, "default_holiday_list")


@frappe.whitelist(methods=["POST"])
def save_joining_details(job_offer: str, details: dict | str, acting_user: str | None = None) -> dict:
	"""Keep what the person who accepted `job_offer` filled in about themselves (`details`, by
	PERSONAL_FIELDS), over what they sent before, for the Employee made from the offer
	(mapped_doc). The acting user is whoever sent them the link. Returns {name}."""
	with acting_as(acting_user, HR_ROLES):
		frappe.has_permission("Job Offer", "read", job_offer, throw=True)
		check_awaits_employee(job_offer)
		values = frappe.parse_json(details) if isinstance(details, str) else details or {}
		if frappe.db.exists("TBO Joining Details", job_offer):
			doc = frappe.get_doc("TBO Joining Details", job_offer)
		else:
			doc = frappe.new_doc("TBO Joining Details", job_offer=job_offer)
		doc.update({fieldname: values.get(fieldname) or None for fieldname in PERSONAL_FIELDS})
		doc.company = frappe.db.get_value("Job Offer", job_offer, "company")
		doc.received_on = now_datetime()
		doc.save()
		return {"name": doc.name}


@frappe.whitelist(methods=["POST"])
def act_on_hr_record(
	doctype: str, name: str, action: str, reason: str | None = None, acting_user: str | None = None
) -> dict:
	"""approve, reject or submit a draft. Leave, expense claims and advances go through the
	mobile app's approval path (its workflow, approver and own-record rules); a Shift Request
	takes the status, then is submitted; anything else is submitted. A rejection needs a reason.
	Returns {doctype, name, docstatus}."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, RECORD_DOCTYPES)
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


# ---------- a record's own page ----------


@frappe.whitelist()
def get_hr_doc(
	doctype: str,
	name: str | None = None,
	from_doctype: str | None = None,
	from_name: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""A record for the hub's record page (record()): `name`, or a new one when it is not given,
	made from `from_doctype` `from_name` as the desk's Create menu makes it (MAPPERS)."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, RECORD_DOCTYPES)
		if not has(doctype):
			frappe.throw(_("{0} isn't installed on this site.").format(doctype))
		if name:
			doc = frappe.get_doc(doctype, name)
			doc.check_permission("read")
		else:
			doc = new_record(doctype, from_doctype, from_name)
		return record(doc)


def blank_doc(doctype: str):
	"""A new `doctype` as the desk starts one, in the company the call keeps to."""
	doc = frappe.new_doc(doctype)
	company = company_scope.current()
	if company and doc.meta.has_field("company"):
		doc.company = company
	return doc


def new_record(doctype: str, from_doctype: str | None = None, from_name: str | None = None):
	"""A new `doctype` with the defaults the desk's form starts with, or mapped (MAPPERS)."""
	if not frappe.has_permission(doctype, "create"):
		frappe.throw(_("You may not create {0}.").format(_(doctype)), frappe.PermissionError)
	return mapped_doc(doctype, from_doctype, from_name) if from_doctype else blank_doc(doctype)


def record(doc) -> dict:
	"""What the record page shows and may do: {doctype, doc, tabs, children, submittable,
	named_by_hand, title_field, permissions, workflow}. `doc` is the record's values the acting
	user may read (as_dict, dates as text, `__islocal` while new); `tabs` the desk form's layout,
	[{label, sections: [{label, collapsible, depends_on, columns: [[field]]}]}], with only the
	fields they may read (record_field); `children` each table's row fields by row doctype;
	`permissions` what they may do to it now; `workflow` its state and the actions open to them."""
	meta = frappe.get_meta(doc.doctype)
	pay = may_see_pay()
	creatable = creatable_setup()
	answer = {
		"doctype": doc.doctype,
		"submittable": bool(meta.is_submittable),
		"named_by_hand": named_by_hand(meta) and doc.is_new(),
		"title_field": meta.title_field if meta.title_field and meta.has_field(meta.title_field) else None,
		"permissions": permissions(doc, meta),
		"workflow": workflow_of(doc),
		"methods": methods_of(doc),
		"tabs": layout(meta, pay, creatable),
		"children": {
			table.options: row_fields(doc, table, pay, creatable) for table in meta.get_table_fields()
		},
	}
	if not doc.is_new():
		doc.apply_fieldlevel_read_permissions()
	values = doc.as_dict(convert_dates_to_str=True)
	if not pay:
		for fieldname in PAY_FIELDS:
			values.pop(fieldname, None)
	answer["doc"] = values
	return answer


def row_fields(doc, table, pay: bool, creatable: set) -> list[dict]:
	"""The fields of a table's rows the acting user may read, as record_field describes them,
	each with the `default` a new row of `doc` starts with, as the desk's grid adds one."""
	child = frappe.get_meta(table.options)
	levels = set(child.get_permlevel_access("write", parenttype=doc.doctype))
	blank = frappe.new_doc(table.options, parent_doc=doc, parentfield=table.fieldname).as_dict(
		convert_dates_to_str=True
	)
	return [
		{**record_field(child, f, levels, creatable), "default": blank.get(f.fieldname)}
		for f in readable(child, pay, doc.doctype)
		if f.fieldtype not in BREAK_TYPES
	]


def readable(meta, pay: bool, parent: str | None = None) -> list:
	"""The fields of `meta` (with its breaks) the acting user may read on the record page: of a
	permission level they may read, not hidden (but for the record's photo), not of UNSHOWN_TYPES,
	and pay details only with `pay`; `parent` is the record's doctype when `meta` is a table's row."""
	levels = set(meta.get_permlevel_access("read", parenttype=parent))
	return [
		f
		for f in meta.fields
		if f.fieldtype in BREAK_TYPES
		or (
			f.permlevel in levels
			# the desk hides an Employee's photo field, as it sets the photo from its sidebar
			and (not f.hidden or (f.fieldtype == "Attach Image" and f.fieldname == meta.image_field))
			and f.fieldtype not in UNSHOWN_TYPES
			and (pay or f.fieldname not in PAY_FIELDS)
		)
	]


def record_field(meta, f, writable_levels: set, creatable: set) -> dict:
	"""A field as the record page shows it; its conditions (`depends_on` and the like) are the
	desk's own expressions, which the page evaluates as the desk's form does."""
	return {
		"fieldname": f.fieldname,
		"label": _(f.label) if f.label else None,
		"fieldtype": f.fieldtype,
		"options": f.options,
		# a value HRMS fills as it saves, or a row's copy of another, is not asked for
		"reqd": cint(f.reqd) and not auto_filled(meta.name, f.fieldname),
		"read_only": cint(f.read_only) or f.permlevel not in writable_levels,
		"allow_on_submit": cint(f.allow_on_submit),
		"depends_on": f.depends_on or None,
		"mandatory_depends_on": f.mandatory_depends_on or None,
		"read_only_depends_on": f.read_only_depends_on or None,
		"fetch_from": f.fetch_from or None,
		"fetch_if_empty": cint(f.fetch_if_empty),
		"description": _(f.description) if f.description else None,
		"in_list_view": cint(f.in_list_view),
		"bold": cint(f.bold),
		"can_create": f.fieldtype == "Link" and f.options in creatable,
		"link_filters": LINK_FILTERS.get((meta.name, f.fieldname)),
	}


def auto_filled(doctype: str, fieldname: str) -> bool:
	"""A required field HRMS fills as the record is saved (SAVE_FILLED), or a row's field copied
	from another of the row (ROW_COPIES)."""
	if (doctype, fieldname) in ROW_COPIES:
		return True
	return bool(SAVE_FILLED.get((doctype, fieldname), lambda: False)())


def layout(meta, pay: bool, creatable: set) -> list[dict]:
	"""The desk form's tabs, sections and columns, with only the fields the acting user may read;
	a tab or section with nothing left to show is left out, as is a hidden one."""
	writable = set(meta.get_permlevel_access("write"))
	tabs = [{"label": _("Details"), "depends_on": None, "hidden": False, "sections": []}]

	def section(f=None) -> dict:
		return {
			"label": _(f.label) if f and f.label else None,
			"collapsible": cint(f.collapsible) if f else 0,
			"depends_on": (f.depends_on or None) if f else None,
			"hidden": bool(f and f.hidden),
			"columns": [[]],
		}

	for f in readable(meta, pay):
		if f.fieldtype == "Tab Break":
			label = _(f.label) if f.label else _("Details")
			tabs.append(
				{"label": label, "depends_on": f.depends_on or None, "hidden": bool(f.hidden), "sections": []}
			)
			continue
		if f.fieldtype == "Section Break":
			tabs[-1]["sections"].append(section(f))
			continue
		if not tabs[-1]["sections"]:
			tabs[-1]["sections"].append(section())
		current = tabs[-1]["sections"][-1]
		if f.fieldtype == "Column Break":
			current["columns"].append([])
		else:
			current["columns"][-1].append(record_field(meta, f, writable, creatable))
	shown = []
	for tab in tabs:
		sections = []
		for s in tab["sections"]:
			s["columns"] = [column for column in s["columns"] if column]
			if s["columns"] and not s.pop("hidden"):
				sections.append(s)
		if sections and not tab.pop("hidden"):
			shown.append({**tab, "sections": sections})
	return shown


def permissions(doc, meta) -> dict:
	"""What the acting user may do to `doc` now: save (a draft, or a new record), submit, update
	(a submitted record's fields allowed on submit), cancel, amend (a cancelled one) and delete;
	with a workflow, submitting and cancelling are its actions instead."""
	new = doc.is_new()
	flow = bool(get_workflow_name(doc.doctype))

	def may(ptype: str) -> bool:
		return bool(frappe.has_permission(doc.doctype, ptype, doc=None if new else doc))

	return {
		"save": doc.docstatus == 0 and may("create" if new else "write"),
		"submit": doc.docstatus == 0 and bool(meta.is_submittable) and not flow and may("submit"),
		"update": doc.docstatus == 1 and any(f.allow_on_submit for f in meta.fields) and may("write"),
		"cancel": doc.docstatus == 1 and not flow and may("cancel"),
		"amend": doc.docstatus == 2 and may("amend"),
		"delete": not new and doc.docstatus != 1 and may("delete"),
	}


def methods_of(doc) -> list[dict]:
	"""[{method, label}]: the desk form's buttons (DOC_METHODS) open to the acting user now."""
	if doc.is_new():
		return []
	return [
		{"method": method, "label": _(label)}
		for method, (label, docstatus, ptype) in DOC_METHODS.get(doc.doctype, {}).items()
		if doc.docstatus == docstatus and frappe.has_permission(doc.doctype, ptype, doc=doc)
	]


def workflow_of(doc) -> dict | None:
	"""{state, actions}: the record's workflow state and the actions open to the acting user."""
	name = get_workflow_name(doc.doctype)
	if not name:
		return None
	field = frappe.get_cached_value("Workflow", name, "workflow_state_field")
	actions = [] if doc.is_new() else [t["action"] for t in get_transitions(doc)]
	return {"state": doc.get(field), "actions": list(dict.fromkeys(actions))}


@frappe.whitelist(methods=["POST"])
def save_hr_doc(
	doc: dict | str,
	action: str = "Save",
	from_doctype: str | None = None,
	from_name: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Save a record from its page, as the desk's form does: `action` Save (create a new one, or
	change a draft), Submit (save and submit) or Update (a submitted record's fields allowed on
	submit). `doc` is the page's values ({doctype, name, modified, ...}); only the fields the
	acting user may write there now are taken (filled()); a record changed on the site since the
	page read it is refused. A new one is made from `from_doctype` `from_name` (MAPPERS), or
	amends its cancelled `amended_from`. Returns record() of the saved record."""
	with acting_as(acting_user, HR_ROLES):
		values = frappe.parse_json(doc) if isinstance(doc, str) else doc or {}
		doctype = values.get("doctype")
		allow(doctype, RECORD_DOCTYPES)
		if action not in ("Save", "Submit", "Update"):
			frappe.throw(_("Action must be Save, Submit or Update."))
		meta = frappe.get_meta(doctype)
		target = stored(doctype, values) or new_record(doctype, from_doctype, from_name)
		fill(target, meta, values)
		if target.is_new():
			if named_by_hand(meta):
				target.set("__newname", (values.get("__newname") or "").strip())
			amend_from(target, values.get("amended_from"))
			copy_template_activities(target)
		elif doctype == "Interview":
			move_interview(target)
		if action == "Submit":
			target.submit()
		else:
			target.save()
		return record(target)


def stored(doctype: str, values: dict):
	"""The saved record the page's values change, or None for a new one; refused when it was
	changed on the site since the page read it."""
	name = values.get("name")
	if not name or values.get("__islocal"):
		return None
	doc = frappe.get_doc(doctype, name)
	if values.get("modified") and str(doc.modified) != str(values["modified"]):
		frappe.throw(
			_(
				"{0} {1} was changed on the ERP site after you opened it. Reload it and make your change again."
			).format(_(doctype), name),
			frappe.TimestampMismatchError,
		)
	return doc


def fill(doc, meta, values: dict) -> None:
	"""Put the page's values on `doc`: only the fields the acting user may write on it now
	(writable()), each table's rows in the page's order, a row already saved kept by its name
	with only its writable fields changed; a row's copied field (ROW_COPIES) is filled as the
	desk's grid fills it."""
	pay = may_see_pay()
	for f in writable(meta, doc.docstatus, pay):
		if f.fieldname not in values:
			continue
		if f.fieldtype in TABLE_TYPES:
			doc.set(f.fieldname, table_rows(doc, f, values.get(f.fieldname) or [], pay))
		else:
			doc.set(f.fieldname, cleaned(f, values[f.fieldname]))


def writable(meta, docstatus: int, pay: bool, parent: str | None = None) -> list:
	"""The fields of `meta` the acting user may change on a record in `docstatus`: readable, not
	read-only, of a level they may write, and once submitted only those allowed on submit."""
	levels = set(meta.get_permlevel_access("write", parenttype=parent))
	return [
		f
		for f in readable(meta, pay, parent)
		if f.fieldtype not in BREAK_TYPES
		and not f.read_only
		and f.permlevel in levels
		and (docstatus == 0 or f.allow_on_submit)
	]


def table_rows(doc, table, rows: list, pay: bool) -> list[dict]:
	"""A table's rows from the page: each saved row kept by its name, its other values as saved."""
	child = frappe.get_meta(table.options)
	allowed = writable(child, doc.docstatus, pay, doc.doctype)
	saved = {row.name: row for row in doc.get(table.fieldname) or []}
	out = []
	for given in rows:
		old = saved.get(given.get("name"))
		row = old.as_dict() if old else {}
		row.pop("idx", None)
		for f in allowed:
			if f.fieldname in given:
				row[f.fieldname] = cleaned(f, given[f.fieldname])
		for (row_doctype, fieldname), source in ROW_COPIES.items():
			if row_doctype == child.name and not row.get(fieldname) and row.get(source):
				row[fieldname] = row[source]
		out.append(row)
	return out


def cleaned(f, value):
	"""The page's "" as no value, but for text."""
	return None if value == "" and f.fieldtype not in TEXT_TYPES else value


def amend_from(doc, amended: str | None) -> None:
	"""A new record amending its cancelled `amended` (the desk's Amend), when the acting user may."""
	if not amended:
		return
	source = frappe.get_doc(doc.doctype, amended)
	if source.docstatus != 2:
		frappe.throw(_("Only a cancelled {0} can be amended.").format(_(doc.doctype)))
	source.check_permission("amend")
	doc.amended_from = amended


@frappe.whitelist(methods=["POST"])
def act_on_hr_doc(
	doctype: str,
	name: str,
	action: str,
	workflow_action: str | None = None,
	plan_key: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""cancel a submitted record, delete one, run one of its `workflow_action`s, or amend a
	cancelled one: record() of the record after (amend: of the new, unsaved amendment, which
	save_hr_doc saves); delete: {doctype, name, deleted: true}, and with the `plan_key` of
	get_hr_delete_plan everything on that plan goes too, named in `records`."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, RECORD_DOCTYPES)
		if action not in DOC_ACTIONS:
			frappe.throw(_("Action must be cancel, amend, delete or workflow."))
		doc = frappe.get_doc(doctype, name)
		if action == "delete":
			gone = {"doctype": doctype, "name": name, "deleted": True}
			if plan_key and doctype in HIRING_ROOTS:
				return {**gone, "records": delete_with_records(doctype, name, plan_key)}
			frappe.delete_doc(doctype, name)
			return gone
		if action == "amend":
			if doc.docstatus != 2:
				frappe.throw(_("Only a cancelled {0} can be amended.").format(_(doctype)))
			doc.check_permission("amend")
			amendment = frappe.copy_doc(doc)
			# copy_doc keeps the status while tests run
			amendment.docstatus = 0
			amendment.amended_from = name
			return record(amendment)
		if action == "cancel":
			doc.cancel()
		else:
			if not workflow_action:
				frappe.throw(_("Say which workflow action to apply."))
			apply_workflow(doc, workflow_action)
		return record(frappe.get_doc(doctype, name))


@frappe.whitelist()
def get_hr_delete_plan(doctype: str, name: str, acting_user: str | None = None) -> dict:
	"""What deleting a Job Applicant or Job Opening takes with it (hiring_delete.delete_plan)."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, HIRING_ROOTS)
		return delete_plan(doctype, name)


@frappe.whitelist()
def get_hr_link_values(doctype: str, name: str, fields: list | str, acting_user: str | None = None) -> dict:
	"""{field: value} of a linked record for a record page's fields fetched from it (fetch_from:
	an employee's name as the employee is picked): only fields the acting user may read."""
	with acting_as(acting_user, HR_ROLES):
		if doctype in PAY_DOCTYPES and not may_see_pay():
			frappe.throw(_("Salaries are for HR Managers."), frappe.PermissionError)
		frappe.has_permission(doctype, "read", name, throw=True)
		meta = frappe.get_meta(doctype)
		pay = may_see_pay()
		shown = {f.fieldname for f in readable(meta, pay) if f.fieldtype not in BREAK_TYPES}
		wanted = [f for f in parse_list(fields) or [] if f in shown or f == "name"]
		if not wanted:
			return {}
		return frappe.db.get_value(doctype, name, wanted, as_dict=True) or {}


@frappe.whitelist(methods=["POST"])
def attach_hr_file(
	doctype: str,
	filename: str,
	content_base64: str,
	name: str | None = None,
	fieldname: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""A private file for a record's Attach field, at most 10 MB: attached to `name` when the
	record is saved (the acting user must be able to change it), else kept until the new record is
	saved with its URL, as the desk's uploader does. Returns {file_url, file_name}."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, RECORD_DOCTYPES)
		if name:
			frappe.has_permission(doctype, "write", name, throw=True)
		elif not frappe.has_permission(doctype, "create"):
			frappe.throw(_("You may not create {0}.").format(_(doctype)), frappe.PermissionError)
		content = base64.b64decode(content_base64 or "", validate=True)
		if not content:
			frappe.throw(_("The file is empty."))
		if len(content) > MAX_FILE_BYTES:
			frappe.throw(_("A file can be at most 10 MB."))
		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": (filename or "file").rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
				"attached_to_doctype": doctype if name else None,
				"attached_to_name": name,
				"attached_to_field": fieldname if name else None,
				"is_private": 1,
				"content": content,
			}
		)
		file.save()
		return {"file_url": file.file_url, "file_name": file.file_name}


@frappe.whitelist()
def get_hr_file(file_url: str, acting_user: str | None = None) -> None:
	"""A record's file to anyone who may read it on the desk; the response is the file, not JSON."""
	with acting_as(acting_user, HR_ROLES):
		name = frappe.db.get_value("File", {"file_url": file_url}, "name")
		if not name:
			frappe.throw(_("The file isn't there."), frappe.DoesNotExistError)
		file = frappe.get_doc("File", name)
		if (
			file.attached_to_doctype
			and file.attached_to_doctype not in RECORD_DOCTYPES
			and not is_employee_photo(file_url)
		):
			frappe.throw(_("That file isn't open to the hub."), frappe.PermissionError)
		if not file.is_downloadable():
			frappe.throw(_("You may not read that file."), frappe.PermissionError)
		content = file.get_content()
	frappe.local.response.filename = file.file_name
	frappe.local.response.filecontent = content.encode() if isinstance(content, str) else content
	extension = os.path.splitext(file.file_name or "")[1].lower()
	frappe.local.response.content_type = TYPES.get(extension, "application/octet-stream")
	frappe.local.response.display_content_as = "attachment"
	frappe.local.response.type = "download"


def is_employee_photo(file_url: str) -> bool:
	"""Whether the file is the photo of an employee the user may read. One sent from the mobile app
	stays attached to its TBO Photo Change Request, not to the Employee."""
	return bool(frappe.get_list("Employee", filters={"image": file_url}, limit=1))


@frappe.whitelist(methods=["POST"])
def run_hr_doc_method(doctype: str, name: str, doc_method: str, acting_user: str | None = None) -> dict:
	"""Press one of the desk form's buttons (DOC_METHODS: a payroll entry's Get Employees, Create
	and Submit Salary Slips; an appraisal cycle's Get Employees, Create Appraisals and Complete
	Cycle; a shift type's Mark Attendance) as the acting user: record() of the record after, with
	`message` what HRMS said (a long run may go on in the background)."""
	with acting_as(acting_user, HR_ROLES):
		allow(doctype, RECORD_DOCTYPES)
		label, docstatus, ptype = DOC_METHODS.get(doctype, {}).get(doc_method) or (None, None, None)
		if not label:
			frappe.throw(_("{0} has no {1} here.").format(_(doctype), doc_method), frappe.PermissionError)
		label = _(label)
		doc = frappe.get_doc(doctype, name)
		doc.check_permission(ptype)
		if doc.docstatus != docstatus:
			frappe.throw(_("{0} isn't open to {1} now.").format(label, name))
		frappe.clear_messages()
		getattr(doc, doc_method)()
		said = [frappe.utils.strip_html(m.get("message", "")) for m in frappe.get_message_log()]
		answer = record(frappe.get_doc(doctype, name))
		answer["message"] = " ".join(m for m in said if m) or None
		return answer
