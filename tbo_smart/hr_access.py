"""An employee's HR records are theirs (docs/tbo-smart-api-ess-crm.md, Isolation).

Salary slips, expense claims, advances, leave, attendance and check-ins are kept to the
person they belong to on every path: the desk, /api/resource, reports and the mobile app's
own methods. It doesn't rely on each site's User Permissions being set up right: HRMS gives
the Employee role read on these doctypes and leaves the narrowing to an Employee User
Permission, which a site can miss (an Employee linked to its User later, the box unticked).

Who reads what:
- HR and accounts office roles (OFFICE_ROLES): as their role permissions say. No change.
- A role that can act in the doctype's active workflow: as their role permissions say, so a
  workflow approver still finds what waits for them.
- Everyone else:
  - Salary Slip: their own only. Not even their manager sees it.
  - The rest: their own, their reports' (anyone below them in Reports To), what names them
    the approver (leave_approver, expense_approver), and what is shared with them (an
    advance routed to its approver).

These hooks can only take access away: a role still needs read on the doctype first.
"""

import frappe

HR_ROLES = {"System Manager", "HR Manager", "HR User"}
ACCOUNTS_ROLES = {"Accounts Manager", "Accounts User"}

OFFICE_ROLES = {
	"Salary Slip": HR_ROLES,
	"Expense Claim": HR_ROLES | ACCOUNTS_ROLES,
	"Employee Advance": HR_ROLES | ACCOUNTS_ROLES,
	"Leave Application": HR_ROLES,
	"Attendance": HR_ROLES,
	"Attendance Request": HR_ROLES,
	"Employee Checkin": HR_ROLES,
}

# Salary is the person's own: no manager, approver or share reaches it.
OWN_ONLY = {"Salary Slip"}

SEEING = {None, "read", "select", "print", "email", "export", "report", "share"}

APPROVER_FIELD = {
	"Leave Application": "leave_approver",
	"Expense Claim": "expense_approver",
}


def unrestricted(doctype: str, user: str) -> bool:
	"""The user reads `doctype` as their role permissions say: an office role, or a role that
	acts in its active workflow."""
	if user == "Administrator":
		return True
	roles = set(frappe.get_roles(user))
	if roles & OFFICE_ROLES[doctype]:
		return True
	return bool(roles & workflow_roles(doctype))


def workflow_roles(doctype: str) -> set[str]:
	"""Roles allowed a transition in the doctype's active workflow (none without one)."""
	from frappe.model.workflow import get_workflow_name

	workflow = get_workflow_name(doctype)
	if not workflow:
		return set()
	return set(
		frappe.get_all("Workflow Transition", filters={"parent": workflow}, pluck="allowed", distinct=True)
	)


def my_employees(user: str) -> list[str]:
	"""Every Employee linked to the user (left or active: their own old records stay theirs)."""
	return frappe.get_all("Employee", filters={"user_id": user}, pluck="name")


def my_reports(user: str) -> set[str]:
	"""Employees below the user's in Reports To, at any depth."""
	from frappe.utils.nestedset import get_descendants_of

	reports = set()
	for employee in my_employees(user):
		reports.update(get_descendants_of("Employee", employee, ignore_permissions=True))
	return reports


# ---------- lists (permission_query_conditions) ----------


def query_conditions(doctype: str, user: str | None = None) -> str:
	user = user or frappe.session.user
	if unrestricted(doctype, user):
		return ""
	table = f"`tab{doctype}`"
	esc = frappe.db.escape(user)
	# a user with no Employee matches nothing here, so they see nothing but what names or is
	# shared with them
	own = f"{table}.employee in (select name from `tabEmployee` where user_id = {esc})"
	if doctype in OWN_ONLY:
		return f"({own})"
	conditions = [
		own,
		(
			f"{table}.employee in (select e.name from `tabEmployee` e, `tabEmployee` m"
			f" where m.user_id = {esc} and e.lft > m.lft and e.rgt < m.rgt)"
		),
		(
			f"{table}.name in (select share_name from `tabDocShare`"
			f" where share_doctype = {frappe.db.escape(doctype)} and user = {esc} and `read` = 1)"
		),
	]
	if doctype in APPROVER_FIELD:
		conditions.append(f"{table}.{APPROVER_FIELD[doctype]} = {esc}")
	return "(" + " or ".join(conditions) + ")"


def salary_slip_query(user=None):
	return query_conditions("Salary Slip", user)


def expense_claim_query(user=None):
	return query_conditions("Expense Claim", user)


def employee_advance_query(user=None):
	return query_conditions("Employee Advance", user)


def leave_application_query(user=None):
	return query_conditions("Leave Application", user)


def attendance_query(user=None):
	return query_conditions("Attendance", user)


def attendance_request_query(user=None):
	return query_conditions("Attendance Request", user)


def employee_checkin_query(user=None):
	return query_conditions("Employee Checkin", user)


# ---------- one document (has_permission) ----------


def has_permission(doc, ptype=None, user=None, debug=False) -> bool:
	"""False when the document isn't the user's to see (see the module doc); True otherwise, so the
	role permissions decide.

	True, not None: Frappe 16.6x reads a has_permission hook's falsy answer as a refusal
	(`if not controller_permission`), where 15 skipped None. Answering None blocked every
	non-Administrator from opening these records on v16, HR Manager included. A hook can only
	take access away, so True grants nothing the roles don't."""
	user = user or frappe.session.user
	doctype = doc.doctype
	# only who may see a record; creating and changing stay with the role permissions and
	# HRMS (an attendance device's user still posts check-ins)
	if ptype not in SEEING or unrestricted(doctype, user):
		return True
	employee = doc.get("employee")
	if employee and employee in my_employees(user):
		return True
	if doctype in OWN_ONLY:
		return False
	if employee and employee in my_reports(user):
		return True
	field = APPROVER_FIELD.get(doctype)
	if field and doc.get(field) == user:
		return True
	if doc.name and frappe.share.get_shared(doctype, user, filters=[["share_name", "=", doc.name]]):
		return True
	return False
