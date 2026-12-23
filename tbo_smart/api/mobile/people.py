"""People in the app: the org chart, the team leave calendar and profile photo changes.

Org chart (docs/tbo-smart-api-ess-crm.md): HR Manager, HR User and System Manager see
the whole chart of a company they work in (their Employee's company and their Company
User Permissions, as approvals). Everyone else sees their own reporting line and the
people below them, and nobody else. Built from Employee.reports_to.
"""

import base64
import binascii

import frappe
from frappe import _
from frappe.utils import add_days, cint, get_first_day, get_last_day, getdate, now_datetime

from tbo_smart.api.mobile.capabilities import DOCUMENT_APPROVER_ROLES, ORG_ADMIN_ROLES, require
from tbo_smart.api.mobile.manager import approver_companies, is_hr_approver
from tbo_smart.api.mobile.utils import get_session_employee

NODE_FIELDS = [
	"name",
	"employee_name",
	"designation",
	"department",
	"image",
	"reports_to",
	"company",
	"cell_number",
	"company_email",
	"user_id",
]
SEARCH_LIMIT = 20
CHAIN_LIMIT = 15
PHOTO_REQUEST = "TBO Photo Change Request"
PHOTO_TYPES = {"jpg": "jpg", "jpeg": "jpg", "png": "png", "webp": "webp", "heic": "heic"}
PHOTO_MAX_BYTES = 5 * 1024 * 1024
REJECTED_SHOWN_DAYS = 14


# ---------- Org chart ----------


def org_scope(user: str | None = None) -> str:
	"""company: the whole chart of my companies; own: my line and the people below me."""
	return "company" if ORG_ADMIN_ROLES & set(frappe.get_roles(user or frappe.session.user)) else "own"


@frappe.whitelist()
def get_org_chart(root: str | None = None, company: str | None = None) -> dict:
	"""One level of the chart: `node` (root, or me), its managers above (`chain`, top first)
	and the people reporting to it (`children`). Without a root, company scope opens on the
	company's top level and own scope on me."""
	scope = org_scope()
	if scope == "company":
		companies = org_companies()
		company = pick_company(company, companies)
		employees = active_employees({"company": company})
		if root and root not in employees:
			frappe.throw(_("Employee {0} not found.").format(root), frappe.DoesNotExistError)
		return chart(employees, root, scope, company, companies)

	me = get_session_employee()
	employees = active_employees()
	visible = {me.name} | subtree(employees, me.name)
	root = root or me.name
	if root not in visible:
		# the same answer as for an employee that doesn't exist
		frappe.throw(_("Employee {0} not found.").format(root), frappe.DoesNotExistError)
	return chart(employees, root, scope, me.company, [me.company])


@frappe.whitelist()
def search_org_chart(query: str, company: str | None = None) -> list[dict]:
	"""People I may see whose name matches, best first."""
	query = (query or "").strip().lower()
	if len(query) < 2:
		return []
	if org_scope() == "company":
		employees = active_employees({"company": pick_company(company, org_companies())})
		candidates = set(employees)
	else:
		me = get_session_employee()
		employees = active_employees()
		candidates = {me.name} | subtree(employees, me.name)
	counts = report_counts(employees)
	hits = [
		employees[name]
		for name in candidates
		if query in (employees[name].employee_name or "").lower()
		or query in (employees[name].designation or "").lower()
	]
	hits.sort(key=lambda e: (not (e.employee_name or "").lower().startswith(query), e.employee_name or ""))
	return [node(e, counts) for e in hits[:SEARCH_LIMIT]]


def org_companies() -> list[str]:
	companies = approver_companies()
	if companies is None:
		return sorted(frappe.get_all("Company", pluck="name"))
	return sorted(companies)


def pick_company(company: str | None, companies: list[str]) -> str:
	if not companies:
		frappe.throw(_("You aren't set up for any company. Ask HR to add one."), frappe.PermissionError)
	if not company:
		mine = frappe.db.get_value(
			"Employee", {"user_id": frappe.session.user, "status": "Active"}, "company"
		)
		return mine if mine in companies else companies[0]
	if company not in companies:
		frappe.throw(_("You can't see the chart of {0}.").format(company), frappe.PermissionError)
	return company


def active_employees(filters: dict | None = None) -> dict[str, frappe._dict]:
	rows = frappe.get_all(
		"Employee",
		filters={"status": "Active", **(filters or {})},
		fields=NODE_FIELDS,
		order_by="employee_name asc",
	)
	return {row.name: row for row in rows}


def subtree(employees: dict, root: str) -> set[str]:
	"""Everyone below `root`, however deep (a loop in reports_to stops)."""
	children: dict[str, list[str]] = {}
	for employee in employees.values():
		if employee.reports_to:
			children.setdefault(employee.reports_to, []).append(employee.name)
	found, queue = set(), list(children.get(root, []))
	while queue:
		name = queue.pop()
		if name in found or name == root:
			continue
		found.add(name)
		queue.extend(children.get(name, []))
	return found


def report_counts(employees: dict) -> dict[str, int]:
	counts: dict[str, int] = {}
	for employee in employees.values():
		if employee.reports_to in employees:
			counts[employee.reports_to] = counts.get(employee.reports_to, 0) + 1
	return counts


def chain_above(employees: dict, name: str) -> list[frappe._dict]:
	"""Managers of `name`, top first (only those in `employees`)."""
	chain, seen = [], {name}
	current = employees[name].reports_to if name in employees else None
	while current and current in employees and current not in seen and len(chain) < CHAIN_LIMIT:
		chain.append(employees[current])
		seen.add(current)
		current = employees[current].reports_to
	return list(reversed(chain))


def chart(employees: dict, root: str | None, scope: str, company: str, companies: list[str]) -> dict:
	counts = report_counts(employees)
	if root:
		children = [e for e in employees.values() if e.reports_to == root]
		chain = chain_above(employees, root)
		center = node(employees[root], counts)
	else:
		# the top: nobody (in this company) above them
		children = [e for e in employees.values() if not e.reports_to or e.reports_to not in employees]
		chain, center = [], None
	return {
		"scope": scope,
		"company": company,
		"companies": companies if scope == "company" else [],
		"chain": [node(e, counts) for e in chain],
		"node": center,
		"children": [node(e, counts) for e in children],
	}


def node(employee: frappe._dict, counts: dict) -> dict:
	return {
		"id": employee.name,
		"name": employee.employee_name,
		"designation": employee.designation,
		"department": employee.department,
		"image": employee.image or None,
		"reports": counts.get(employee.name, 0),
		"phone": employee.cell_number or None,
		"email": employee.company_email or employee.user_id or None,
	}


# ---------- Team leave calendar ----------


@frappe.whitelist()
def get_team_leave_calendar(year: int, month: int) -> list[dict]:
	"""Leave I approve that touches the month (1-12): open, approved and rejected.

	A named leave approver sees the applications that name them; HR Manager and HR User see
	every application of the companies they approve for. Deciding is manager.decide_approval.
	"""
	require("approve_leave", _("Only leave approvers have a team calendar."))
	first = get_first_day(getdate(f"{cint(year)}-{cint(month):02d}-01"))
	last = get_last_day(first)
	filters = {
		"docstatus": ("!=", 2),
		"status": ("in", ["Open", "Approved", "Rejected"]),
		"from_date": ("<=", last),
		"to_date": (">=", first),
	}
	if is_hr_approver():
		companies = approver_companies()
		if companies is not None:
			filters["company"] = ("in", list(companies) or [""])
	else:
		filters["leave_approver"] = frappe.session.user
	rows = frappe.get_all(
		"Leave Application",
		filters=filters,
		fields=[
			"name",
			"employee",
			"employee_name",
			"leave_type",
			"from_date",
			"to_date",
			"half_day",
			"half_day_date",
			"total_leave_days",
			"status",
			"docstatus",
			"description",
		],
		order_by="from_date asc",
	)
	me = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
	images = dict(
		frappe.get_all(
			"Employee",
			filters={"name": ("in", list({r.employee for r in rows}) or [""])},
			fields=["name", "image"],
			as_list=True,
		)
	)
	return [
		{
			"id": row.name,
			"employee": row.employee,
			"employee_name": row.employee_name,
			"image": images.get(row.employee) or None,
			"leave_type": row.leave_type,
			"from_date": row.from_date,
			"to_date": row.to_date,
			"half_day": bool(row.half_day),
			"half_day_date": row.half_day_date if row.half_day else None,
			"days": row.total_leave_days,
			"status": row.status,
			"reason": (row.description or "").strip() or None,
			"can_decide": row.docstatus == 0 and row.status == "Open" and row.employee != me,
		}
		for row in rows
	]


# ---------- Profile photo ----------


@frappe.whitelist(methods=["POST"])
def request_photo_change(filename: str, content_base64: str) -> dict:
	"""A new profile photo, waiting for HR. A newer request replaces one still waiting."""
	employee = get_session_employee(["image"])
	extension = (filename or "").rsplit(".", 1)[-1].lower()
	if extension not in PHOTO_TYPES:
		frappe.throw(_("Use a JPG, PNG, WEBP or HEIC photo."))
	try:
		content = base64.b64decode(content_base64 or "", validate=True)
	except (binascii.Error, ValueError):
		frappe.throw(_("The photo couldn't be read. Try again."))
	if not content:
		frappe.throw(_("The photo is empty."))
	if len(content) > PHOTO_MAX_BYTES:
		frappe.throw(_("The photo is too large (5 MB at most)."))

	for name in frappe.get_all(
		PHOTO_REQUEST, filters={"employee": employee.name, "status": "Pending"}, pluck="name"
	):
		frappe.db.set_value(PHOTO_REQUEST, name, "status", "Withdrawn")

	request = frappe.get_doc(
		{
			"doctype": PHOTO_REQUEST,
			"employee": employee.name,
			"user": frappe.session.user,
			"company": employee.company,
			"status": "Pending",
			"previous_photo": employee.image,
		}
	)
	request.insert(ignore_permissions=True)
	# public, as Employee.image is shown to everyone who sees the person; a random name
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"photo-{frappe.generate_hash(length=12)}.{PHOTO_TYPES[extension]}",
			"content": content,
			"is_private": 0,
			"attached_to_doctype": PHOTO_REQUEST,
			"attached_to_name": request.name,
			"attached_to_field": "new_photo",
		}
	)
	file.save(ignore_permissions=True)
	request.db_set("new_photo", file.file_url)
	notify_photo_approvers(request)
	return my_photo_request(employee.name)


def my_photo_request(employee: str) -> dict | None:
	"""My latest request while it waits, or a rejection of the last two weeks."""
	rows = frappe.get_all(
		PHOTO_REQUEST,
		filters={"employee": employee, "status": ("in", ["Pending", "Rejected"])},
		fields=["name", "status", "new_photo", "creation", "decided_on", "reason"],
		order_by="creation desc",
		limit=1,
	)
	if not rows:
		return None
	row = rows[0]
	if row.status == "Rejected" and (
		not row.decided_on or getdate(row.decided_on) < add_days(getdate(), -REJECTED_SHOWN_DAYS)
	):
		return None
	return {
		"id": row.name,
		"status": row.status,
		"image": row.new_photo,
		"requested_on": row.creation,
		"reason": row.reason if row.status == "Rejected" else None,
	}


def notify_photo_approvers(request) -> None:
	"""An alert to HR users of the employee's company (their approvals list has it too)."""
	users = set(
		frappe.get_all(
			"Has Role",
			filters={"role": ("in", list(DOCUMENT_APPROVER_ROLES)), "parenttype": "User"},
			pluck="parent",
			distinct=True,
		)
	)
	users.discard(frappe.session.user)
	for user in users:
		companies = approver_companies(user)
		if companies is not None and request.company not in companies:
			continue
		if not frappe.db.get_value("User", user, "enabled"):
			continue
		try:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": user,
					"from_user": frappe.session.user,
					"type": "Alert",
					"document_type": PHOTO_REQUEST,
					"document_name": request.name,
					"subject": _("{0} sent a new profile photo to approve.").format(request.employee_name),
				}
			).insert(ignore_permissions=True)
		except Exception:
			frappe.log_error(title="TBO Smart: photo request alert failed")


def photo_approvals() -> list[dict]:
	"""Waiting photo requests of the companies I approve for, as approval rows."""
	filters = {"status": "Pending"}
	companies = approver_companies()
	if companies is not None:
		filters["company"] = ("in", list(companies) or [""])
	me = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
	rows = frappe.get_all(
		PHOTO_REQUEST,
		filters=filters,
		fields=["name", "employee", "employee_name", "new_photo", "previous_photo", "creation"],
		order_by="creation desc",
	)
	return [
		{
			"id": row.name,
			"kind": "photo",
			"ref": row.name,
			"who": row.employee_name,
			"employee": row.employee,
			"title": _("New profile photo"),
			"detail": "",
			"from_date": None,
			"to_date": None,
			"half_day": False,
			"half_day_date": None,
			"days": None,
			"amount": None,
			"submitted": row.creation,
			"can_reject": True,
			"image": row.new_photo,
			"previous_image": row.previous_photo or None,
		}
		for row in rows
		if row.employee != me
	]


def decide_photo(name: str, approve: bool, reason: str | None = None) -> dict:
	"""Approve: the photo becomes the Employee's (and the User's) image. Reject: with a reason.
	The employee gets an alert either way."""
	require("approve_photo", _("Only HR or an administrator approves profile photos."))
	if not frappe.db.exists(PHOTO_REQUEST, name):
		frappe.throw(_("Photo request {0} not found.").format(name), frappe.DoesNotExistError)
	request = frappe.get_doc(PHOTO_REQUEST, name)
	companies = approver_companies()
	if companies is not None and request.company not in companies:
		frappe.throw(_("Photo request {0} not found.").format(name), frappe.DoesNotExistError)
	if request.status != "Pending":
		frappe.throw(_("This photo has already been decided."))
	if request.employee == frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name"):
		frappe.throw(_("You can't approve your own photo."), frappe.PermissionError)

	if approve:
		frappe.db.set_value("Employee", request.employee, "image", request.new_photo)
		if request.user:
			frappe.db.set_value("User", request.user, "user_image", request.new_photo)
	request.db_set(
		{
			"status": "Approved" if approve else "Rejected",
			"decided_by": frappe.session.user,
			"decided_on": now_datetime(),
			"reason": (reason or "").strip() or None,
		}
	)
	if request.user:
		try:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": request.user,
					"from_user": frappe.session.user,
					"type": "Alert",
					"document_type": PHOTO_REQUEST,
					"document_name": request.name,
					"subject": _("Your new profile photo was approved.")
					if approve
					else _("Your new profile photo was not approved: {0}").format(reason or ""),
				}
			).insert(ignore_permissions=True)
		except Exception:
			frappe.log_error(title="TBO Smart: photo decision alert failed")
	return {"kind": "photo", "name": request.name, "status": request.status, "docstatus": 0}
