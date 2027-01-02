"""The HR, Finance and Project Head reports' ERP figures for the TBO Support hub
(docs/hub-leads-api.md §2.36, §2.37 and §2.38).

The hub builds both reports itself (tasks, timesheets and leave mirrors are its own) and asks
here only for what lives in ERPNext and HRMS: employees, leave, attendance, salaries and the
projects' quotations for HR; invoices, payments, expenses, payroll and bank and cash balances
for Finance. Each method runs as the acting user (hub_leads.acting_as) and is refused unless
that person holds an HR or a finance role here; salaries and leave reasons are only sent to the
roles that may read them. Every query is bounded to the period, and a site without HRMS answers
with empty HR parts rather than an error.
"""

from collections import defaultdict

import erpnext
import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import cint, date_diff, flt, getdate, month_diff

from tbo_smart.api.finance.receivables import BUCKETS, bucket_for
from tbo_smart.api.hub_leads import acting_as
from tbo_smart.api.mobile.capabilities import HR_APPROVER_ROLES
from tbo_smart.finance import get_crm_roles
from tbo_smart.finance.access import is_finance_user
from tbo_smart.sales import company_scope

HR_ROLES = HR_APPROVER_ROLES | {"System Manager"}
SALARY_ROLES = {"HR Manager", "System Manager"}
FINANCE_SALARY_ROLES = {"HR Manager", "System Manager", "Accounts Manager"}
# who may read a project's invoices besides finance users (the hub's Project Head report)
PROJECT_ROLES = {"Projects Manager", "System Manager"}
ATTENDANCE_KEYS = {
	"Present": "present",
	"Absent": "absent",
	"Half Day": "half_day",
	"On Leave": "on_leave",
	"Work From Home": "work_from_home",
}
CASH_ACCOUNT_TYPES = ("Bank", "Cash")
MAX_ROWS = 2000


# ---------- HR (§2.36) ----------


@frappe.whitelist()
def get_hr_data(
	from_date: str,
	to_date: str,
	users: list | str | None = None,
	hub_projects: list | str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""{currency, access, working_days, employees, leaves, leave_balances, attendance, salaries,
	projects} for the period, for HR Managers, HR Users and System Managers."""
	with acting_as(acting_user, HR_ROLES) as user:
		roles = set(frappe.get_roles(user))
		if not roles & HR_ROLES:
			frappe.throw(_("The HR report is for HR and System Managers."), frappe.PermissionError)
		start, end = period(from_date, to_date)
		company = company_scope.current() or erpnext.get_default_company()
		access = {"leave_reasons": bool(roles & HR_ROLES), "salaries": bool(roles & SALARY_ROLES)}
		employees = active_employees(parse_list(users))
		names = [row["employee"] for row in employees]
		user_of = {row["employee"]: row["user"] for row in employees}
		return {
			"currency": erpnext.get_company_currency(company) if company else None,
			"access": access,
			"working_days": working_days(company, start, end),
			"employees": employees,
			"leaves": leaves(names, user_of, start, end, access["leave_reasons"]),
			"leave_balances": leave_balances(names, end),
			"attendance": attendance(names, start, end),
			"salaries": salaries(names, user_of, end) if access["salaries"] else None,
			"projects": projects(parse_list(hub_projects)),
		}


def period(from_date: str, to_date: str) -> tuple:
	start, end = getdate(from_date), getdate(to_date)
	if end < start:
		frappe.throw(_("The period ends before it starts."), frappe.ValidationError)
	if date_diff(end, start) > 366:
		frappe.throw(_("Ask for at most a year."), frappe.ValidationError)
	return start, end


def parse_list(value) -> list | None:
	if value in (None, ""):
		return None
	value = frappe.parse_json(value) if isinstance(value, str) else value
	return [item for item in value if item] if isinstance(value, list | tuple) else None


def has(doctype: str) -> bool:
	"""HRMS (and with it Leave Application, Attendance, Salary Slip, ...) may not be installed."""
	return bool(frappe.db.exists("DocType", doctype))


def active_employees(users: list | None) -> list[dict]:
	"""The active employees the acting user may read: their role permissions and User
	Permissions (a company, a department) decide, as in the desk's Employee list, in the one
	company the call keeps to (company_scope) when it names one; the leave,
	balances, attendance and salaries read after are only these employees'."""
	filters = {"status": "Active"}
	if users is not None:
		filters["user_id"] = ("in", users or [""])
	if company := company_scope.current():
		filters["company"] = company
	return frappe.get_list(
		"Employee",
		fields=[
			"user_id as user",
			"name as employee",
			"employee_name",
			"department",
			"designation",
			"date_of_joining",
		],
		filters=filters,
		order_by="employee_name asc",
		limit_page_length=0,
	)


def working_days(company: str | None, start, end) -> int:
	days = date_diff(end, start) + 1
	holiday_list = company and frappe.db.get_value("Company", company, "default_holiday_list")
	if not holiday_list:
		return days
	holidays = frappe.db.count("Holiday", {"parent": holiday_list, "holiday_date": ("between", [start, end])})
	return max(days - holidays, 0)


def leaves(names: list, user_of: dict, start, end, with_reasons: bool) -> list[dict]:
	if not names or not has("Leave Application"):
		return []
	Leave = frappe.qb.DocType("Leave Application")
	rows = (
		frappe.qb.from_(Leave)
		.select(
			Leave.employee,
			Leave.leave_type,
			Leave.from_date,
			Leave.to_date,
			Leave.half_day,
			Leave.half_day_date,
			Leave.total_leave_days,
			Leave.description,
		)
		.where(
			(Leave.docstatus == 1)
			& (Leave.status == "Approved")
			& Leave.employee.isin(names)
			& (Leave.from_date <= end)
			& (Leave.to_date >= start)
		)
		.orderby(Leave.from_date)
	).run(as_dict=True)
	return [
		{
			"user": user_of.get(row.employee),
			"employee": row.employee,
			"leave_type": row.leave_type,
			"from_date": row.from_date,
			"to_date": row.to_date,
			"days": days_inside(row, start, end),
			"half_day": bool(row.half_day),
			"reason": row.description if with_reasons else None,
		}
		for row in rows
	]


def days_inside(leave, start, end) -> float:
	"""The leave's days inside the period: HRMS's own count when it lies wholly inside (it
	leaves out holidays), else the calendar days of the overlap; a half day counts 0.5."""
	if leave.from_date >= start and leave.to_date <= end:
		return flt(leave.total_leave_days)
	days = date_diff(min(leave.to_date, end), max(leave.from_date, start)) + 1
	half_day = leave.half_day_date or (leave.from_date if leave.from_date == leave.to_date else None)
	if leave.half_day and half_day and start <= getdate(half_day) <= end:
		days -= 0.5
	return days


def leave_balances(names: list, on_date) -> dict:
	"""{employee: {leave_type: days left on `on_date`}} for every allocation running then."""
	if not names or not has("Leave Allocation"):
		return {}
	from hrms.hr.doctype.leave_application.leave_application import get_leave_balance_on

	pairs = frappe.get_all(
		"Leave Allocation",
		filters={
			"docstatus": 1,
			"employee": ("in", names),
			"from_date": ("<=", on_date),
			"to_date": (">=", on_date),
		},
		fields=["employee", "leave_type"],
		distinct=True,
	)
	balances = defaultdict(dict)
	for pair in pairs:
		balances[pair.employee][pair.leave_type] = flt(
			get_leave_balance_on(pair.employee, pair.leave_type, on_date)
		)
	return dict(balances)


def attendance(names: list, start, end) -> dict:
	if not names or not has("Attendance"):
		return {}
	Attendance = frappe.qb.DocType("Attendance")
	counts = {}
	for row in (
		frappe.qb.from_(Attendance)
		.select(Attendance.employee, Attendance.status)
		.where(
			(Attendance.docstatus == 1)
			& Attendance.employee.isin(names)
			& Attendance.attendance_date[start:end]
		)
	).run(as_dict=True):
		days = counts.setdefault(row.employee, dict.fromkeys(ATTENDANCE_KEYS.values(), 0))
		if key := ATTENDANCE_KEYS.get(row.status):
			days[key] += 1
	return counts


def salaries(names: list, user_of: dict, end) -> dict:
	"""{user: monthly gross}: the latest submitted Salary Slip ending by `end`, else the base of
	the Salary Structure Assignment in force then."""
	if not names:
		return {}
	gross = {}
	if has("Salary Structure Assignment"):
		for row in frappe.get_all(
			"Salary Structure Assignment",
			filters={"docstatus": 1, "employee": ("in", names), "from_date": ("<=", end)},
			fields=["employee", "base"],
			order_by="from_date asc",
		):
			gross[row.employee] = flt(row.base)
	if has("Salary Slip"):
		for row in frappe.get_all(
			"Salary Slip",
			filters={"docstatus": 1, "employee": ("in", names), "end_date": ("<=", end)},
			fields=["employee", "gross_pay"],
			order_by="end_date asc",
		):
			gross[row.employee] = flt(row.gross_pay)
	return {user_of[employee]: amount for employee, amount in gross.items() if user_of.get(employee)}


def projects(hub_projects: list | None) -> dict:
	"""{hub project: its proposal's quotation}: the accepted proposal first, else the newest."""
	if not hub_projects:
		return {}
	proposals = {}
	for row in frappe.get_all(
		"TBO Proposal",
		filters={"hub_project": ("in", hub_projects), "quotation": ("is", "set")},
		fields=["name", "hub_project", "quotation", "status"],
		order_by="modified asc",
	):
		current = proposals.get(row.hub_project)
		if not current or current.status != "Accepted" or row.status == "Accepted":
			proposals[row.hub_project] = row
	if not proposals:
		return {}
	quotations = {
		row.name: row
		for row in frappe.get_all(
			"Quotation",
			filters={"name": ("in", [row.quotation for row in proposals.values()])},
			fields=["name", "grand_total", "currency", "party_name"],
		)
	}
	monthly = {
		row.parent
		for row in frappe.get_all(
			"Quotation Item",
			filters={"parent": ("in", list(quotations)), "uom": ("like", "%month%")},
			fields=["parent"],
		)
	}
	result = {}
	for hub_project, proposal in proposals.items():
		quotation = quotations.get(proposal.quotation)
		if not quotation:
			continue
		result[hub_project] = {
			"amount": flt(quotation.grand_total),
			"currency": quotation.currency,
			"billing_type": "Monthly" if quotation.name in monthly else "Fixed",
			"proposal": proposal.name,
			"quotation": quotation.name,
			"customer": quotation.party_name,
		}
	return result


# ---------- Project payments (§2.38) ----------


@frappe.whitelist()
def get_project_finance(hub_projects: list | str | None = None, acting_user: str | None = None) -> dict:
	"""{currency, projects: {hub project: amount, billing_type, quotation, customer, invoiced,
	received, outstanding, overdue, next_due, invoices}} for the hub's Project Head report, for
	finance users, Projects Managers and System Managers."""
	with acting_as(acting_user, set(get_crm_roles()) | PROJECT_ROLES) as user:
		roles = set(frappe.get_roles(user))
		if not (is_finance_user(user) or roles & PROJECT_ROLES):
			frappe.throw(
				_("Project payments are for finance users and Projects Managers."), frappe.PermissionError
			)
		names = parse_list(hub_projects) or []
		company = erpnext.get_default_company()
		return {
			"currency": frappe.get_cached_value("Company", company, "default_currency") if company else None,
			"projects": project_payments(names),
		}


def project_payments(hub_projects: list) -> dict:
	"""Each hub project's quotation amount (projects()) and its invoices: those carrying one of
	the project's proposals (Sales Invoice.tbo_proposal, which ERPNext's mapper copies from the
	quotation). Returns are left out; amounts are in the company currency."""
	if not hub_projects:
		return {}
	result = {
		name: {**values, "invoiced": 0.0, "received": 0.0, "outstanding": 0.0, "overdue": 0.0}
		for name, values in projects(hub_projects).items()
	}
	if not frappe.get_meta("Sales Invoice").has_field("tbo_proposal"):
		return result
	project_of = {
		row.name: row.hub_project
		for row in frappe.get_all(
			"TBO Proposal", filters={"hub_project": ("in", hub_projects)}, fields=["name", "hub_project"]
		)
	}
	if not project_of:
		return result
	Invoice = frappe.qb.DocType("Sales Invoice")
	rows = (
		frappe.qb.from_(Invoice)
		.select(
			Invoice.name,
			Invoice.tbo_proposal,
			Invoice.posting_date,
			Invoice.due_date,
			Invoice.base_grand_total.as_("grand_total"),
			(Invoice.outstanding_amount * Invoice.conversion_rate).as_("outstanding_amount"),
			Invoice.status,
		)
		.where(
			(Invoice.docstatus == 1) & (Invoice.is_return == 0) & Invoice.tbo_proposal.isin(list(project_of))
		)
		.orderby(Invoice.posting_date)
		.limit(MAX_ROWS)
	).run(as_dict=True)
	today = getdate()
	for row in rows:
		hub_project = project_of[row.tbo_proposal]
		entry = result.setdefault(
			hub_project, {"invoiced": 0.0, "received": 0.0, "outstanding": 0.0, "overdue": 0.0}
		)
		total, owed = flt(row.grand_total, 2), flt(row.outstanding_amount, 2)
		due = getdate(row.due_date) if row.due_date else None
		entry["invoiced"] += total
		entry["received"] += total - owed
		entry["outstanding"] += owed
		if owed > 0 and due and due < today:
			entry["overdue"] += owed
		if owed > 0 and due and (not entry.get("next_due") or due < getdate(entry["next_due"])):
			entry["next_due"] = str(due)
		entry.setdefault("invoices", []).append(
			{
				"name": row.name,
				"posting_date": str(row.posting_date),
				"due_date": str(due) if due else None,
				"grand_total": total,
				"outstanding_amount": owed,
				"status": row.status,
			}
		)
	return result


# ---------- Finance (§2.37) ----------


def with_names(rows: list, doctype: str, key: str, name_key: str) -> None:
	"""Sets `name_key` on each row to its party's name (Customer.customer_name or
	Supplier.supplier_name), else the name the row already carries (a quotation to a Lead
	keeps its own customer_name, the lead's organisation or name), else the ID itself."""
	ids = list({row[key] for row in rows if row.get(key)})
	field = "customer_name" if doctype == "Customer" else "supplier_name"
	names = (
		dict(frappe.get_all(doctype, filters={"name": ("in", ids)}, fields=["name", field], as_list=True))
		if ids
		else {}
	)
	for row in rows:
		row[name_key] = names.get(row.get(key)) or row.get(name_key) or row.get(key)


@frappe.whitelist()
def get_finance_report(from_date: str, to_date: str, acting_user: str | None = None) -> dict:
	"""A company's month in money, in its currency (the one the call keeps to, else the default
	company: company_scope), for finance users and System Managers: summary, receivables,
	forecast, quotations, invoices, payroll, expenses, payables and cash_flow."""
	with acting_as(acting_user, set(get_crm_roles()) | {"System Manager"}) as user:
		roles = set(frappe.get_roles(user))
		if not (is_finance_user(user) or "System Manager" in roles):
			frappe.throw(_("The Finance report is for finance users."), frappe.PermissionError)
		start, end = period(from_date, to_date)
		company = company_scope.current() or erpnext.get_default_company()
		if not company:
			frappe.throw(_("Set a default company first."), frappe.ValidationError)
		return FinanceMonth(company, start, end, bool(roles & FINANCE_SALARY_ROLES)).report()


@frappe.whitelist()
def get_finance_director_report(
	from_date: str, to_date: str, series: int | str = 1, acting_user: str | None = None
) -> dict:
	"""The Finance Director report's rows (§2.37b, api/finance/director.py): the period's, and
	with `series` the financial year's till its end, for finance users and System Managers, in
	the company the call keeps to."""
	from tbo_smart.api.finance.director import FinanceDirector

	with acting_as(acting_user, set(get_crm_roles()) | {"System Manager"}) as user:
		roles = set(frappe.get_roles(user))
		if not (is_finance_user(user) or "System Manager" in roles):
			frappe.throw(_("The Finance report is for finance users."), frappe.PermissionError)
		start, end = period(from_date, to_date)
		company = company_scope.current() or erpnext.get_default_company()
		if not company:
			frappe.throw(_("Set a default company first."), frappe.ValidationError)
		return FinanceDirector(
			company, start, end, bool(roles & FINANCE_SALARY_ROLES), series=bool(cint(series))
		).report()


class FinanceMonth:
	def __init__(self, company: str, start, end, see_salaries: bool):
		self.company, self.start, self.end = company, start, end
		self.see_salaries = see_salaries

	def report(self) -> dict:
		quotations = self.quotations()
		invoices = self.invoices()
		received = self.received()
		open_invoices = self.open_invoices()
		forecast = self.forecast(open_invoices)
		payroll = self.payroll()
		expenses = self.expenses()
		payables = self.payables()
		cash_flow = self.cash_flow()
		receivables = self.receivables(invoices, received, open_invoices)
		# the hub shows names, not IDs like C25024: each row carries its party's name
		with_names(receivables + forecast + quotations + invoices, "Customer", "customer", "customer_name")
		with_names(payables, "Supplier", "supplier", "supplier_name")
		return {
			"currency": erpnext.get_company_currency(self.company),
			"company": self.company,
			"access": {"salaries": self.see_salaries},
			"summary": {
				"quotation_value": sum(row["grand_total"] for row in quotations),
				"quotations": len(quotations),
				"invoiced": sum(row["grand_total"] for row in invoices),
				"invoices": len(invoices),
				"advances": sum(row.advance for row in received),
				"collected": sum(row.amount for row in received),
				"outstanding": sum(flt(row.outstanding_amount) for row in open_invoices),
				"expected_collections": sum(row["amount"] for row in forecast),
				"expenses": sum(row["amount"] for row in expenses["by_category"]),
				"payroll": sum(row["gross"] for row in payroll["by_department"]),
				"payables": sum(row["outstanding"] for row in payables),
				"opening_balance": cash_flow["opening"],
				"closing_balance": cash_flow["closing"],
				"net_cash_flow": cash_flow["net"],
			},
			"receivables": receivables,
			"forecast": forecast,
			"quotations": quotations,
			"invoices": invoices,
			"payroll": payroll,
			"expenses": expenses,
			"payables": payables,
			"cash_flow": cash_flow,
		}

	def quotations(self) -> list[dict]:
		Quotation = frappe.qb.DocType("Quotation")
		return (
			frappe.qb.from_(Quotation)
			.select(
				Quotation.name,
				Quotation.party_name.as_("customer"),
				Quotation.customer_name,
				Quotation.transaction_date.as_("date"),
				Quotation.base_grand_total.as_("grand_total"),
				Quotation.status,
			)
			.where(
				(Quotation.docstatus == 1)
				& (Quotation.company == self.company)
				& Quotation.transaction_date[self.start : self.end]
			)
			.orderby(Quotation.transaction_date)
			.limit(MAX_ROWS)
		).run(as_dict=True)

	def invoices(self) -> list[dict]:
		Invoice = frappe.qb.DocType("Sales Invoice")
		return (
			frappe.qb.from_(Invoice)
			.select(
				Invoice.name,
				Invoice.customer,
				Invoice.posting_date,
				Invoice.due_date,
				Invoice.base_grand_total.as_("grand_total"),
				Invoice.outstanding_amount,
				Invoice.status,
			)
			.where(
				(Invoice.docstatus == 1)
				& (Invoice.is_return == 0)
				& (Invoice.company == self.company)
				& Invoice.posting_date[self.start : self.end]
			)
			.orderby(Invoice.posting_date)
			.limit(MAX_ROWS)
		).run(as_dict=True)

	def received(self) -> list:
		"""Customers' payments received in the period: amount and its unallocated (advance) part."""
		Payment = frappe.qb.DocType("Payment Entry")
		return (
			frappe.qb.from_(Payment)
			.select(
				Payment.party.as_("customer"),
				Payment.base_received_amount.as_("amount"),
				(Payment.unallocated_amount * Payment.source_exchange_rate).as_("advance"),
			)
			.where(
				(Payment.docstatus == 1)
				& (Payment.payment_type == "Receive")
				& (Payment.party_type == "Customer")
				& (Payment.company == self.company)
				& Payment.posting_date[self.start : self.end]
			)
		).run(as_dict=True)

	def open_invoices(self) -> list:
		"""Invoices posted by the period's end and still unpaid then, each with what was owed on
		it at the end (the Payment Ledger up to that day, in company currency): a past month
		shows its own balances, not today's."""
		Invoice = frappe.qb.DocType("Sales Invoice")
		return self.owed_at_end(
			Invoice,
			"Sales Invoice",
			(Invoice.name, Invoice.customer, Invoice.posting_date, Invoice.due_date),
			Invoice.is_return == 0,
		)

	def owed_at_end(self, Invoice, doctype: str, fields: tuple, condition) -> list:
		"""`doctype`'s submitted invoices posted by the period's end with something still owed
		on them at its end: the Payment Ledger's entries against each up to that day
		(receivables are debit less credit, payables credit less debit, so both are positive)."""
		Ledger = frappe.qb.DocType("Payment Ledger Entry")
		owed = Sum(Ledger.amount)
		return (
			frappe.qb.from_(Invoice)
			.join(Ledger)
			.on((Ledger.against_voucher_type == doctype) & (Ledger.against_voucher_no == Invoice.name))
			.select(*fields, owed.as_("outstanding_amount"))
			.where(
				(Invoice.docstatus == 1)
				& (Invoice.company == self.company)
				& (Invoice.posting_date <= self.end)
				& (Ledger.delinked == 0)
				& (Ledger.posting_date <= self.end)
				& condition
			)
			.groupby(Invoice.name)
			.having(owed > 0.005)
			.orderby(Invoice.due_date)
			.limit(MAX_ROWS)
		).run(as_dict=True)

	def receivables(self, invoices: list, received: list, open_invoices: list) -> list[dict]:
		customers = defaultdict(
			lambda: {
				"invoiced": 0.0,
				"collected": 0.0,
				"outstanding": 0.0,
				"buckets": {key: 0.0 for key, _limit in BUCKETS},
				"oldest_due": None,
			}
		)
		for row in invoices:
			customers[row["customer"]]["invoiced"] += flt(row["grand_total"])
		for row in received:
			customers[row.customer]["collected"] += flt(row.amount)
		for row in open_invoices:
			customer = customers[row.customer]
			amount = flt(row.outstanding_amount)
			customer["outstanding"] += amount
			due = getdate(row.due_date or row.posting_date)
			customer["buckets"][bucket_for(date_diff(self.end, due))] += amount
			if amount and (not customer["oldest_due"] or due < customer["oldest_due"]):
				customer["oldest_due"] = due
		return sorted(
			({"customer": name, **values} for name, values in customers.items()),
			key=lambda row: -row["outstanding"],
		)

	def forecast(self, open_invoices: list) -> list[dict]:
		"""Invoices falling due in the period and still unpaid at its end. Ones overdue from
		before are in the receivables' ageing, not here."""
		return [
			{
				"customer": row.customer,
				"invoice": row.name,
				"due_date": row.due_date,
				"amount": flt(row.outstanding_amount),
			}
			for row in open_invoices
			if row.due_date and self.start <= getdate(row.due_date) <= self.end
		]

	def payroll(self) -> dict:
		if not has("Salary Slip"):
			return {"by_department": [], "rows": [] if self.see_salaries else None}
		Slip = frappe.qb.DocType("Salary Slip")
		slips = (
			frappe.qb.from_(Slip)
			.select(
				Slip.employee,
				Slip.employee_name,
				Slip.department,
				Slip.designation,
				Slip.base_gross_pay.as_("gross"),
				Slip.base_net_pay.as_("net"),
			)
			.where(
				(Slip.docstatus == 1) & (Slip.company == self.company) & Slip.end_date[self.start : self.end]
			)
			.orderby(Slip.employee_name)
		).run(as_dict=True)
		departments = defaultdict(lambda: {"employees": set(), "gross": 0.0, "net": 0.0})
		for slip in slips:
			department = departments[slip.department or ""]
			department["employees"].add(slip.employee)
			department["gross"] += flt(slip.gross)
			department["net"] += flt(slip.net)
		return {
			"by_department": [
				{
					"department": name or None,
					"employees": len(values["employees"]),
					"gross": values["gross"],
					"net": values["net"],
				}
				for name, values in sorted(departments.items())
			],
			"rows": [
				{
					"employee": slip.employee,
					"employee_name": slip.employee_name,
					"department": slip.department,
					"designation": slip.designation,
					"gross": flt(slip.gross),
					"net": flt(slip.net),
				}
				for slip in slips
			]
			if self.see_salaries
			else None,
		}

	def expenses(self) -> dict:
		"""Approved Expense Claims by claim type and non-stock Purchase Invoice lines by expense
		account, with a twelfth of the year's Budget for the account where there is one."""
		amounts, accounts = defaultdict(float), {}
		claims = set()
		if has("Expense Claim"):
			Claim = frappe.qb.DocType("Expense Claim")
			Detail = frappe.qb.DocType("Expense Claim Detail")
			for row in (
				frappe.qb.from_(Detail)
				.join(Claim)
				.on(Detail.parent == Claim.name)
				.select(
					Claim.name,
					Detail.expense_type,
					Detail.default_account,
					Detail.sanctioned_amount,
				)
				.where(
					(Claim.docstatus == 1)
					& (Claim.approval_status == "Approved")
					& (Claim.company == self.company)
					& Claim.posting_date[self.start : self.end]
				)
			).run(as_dict=True):
				claims.add(row.name)
				amounts[row.expense_type] += flt(row.sanctioned_amount)
				accounts.setdefault(row.expense_type, row.default_account)
		Invoice = frappe.qb.DocType("Purchase Invoice")
		Line = frappe.qb.DocType("Purchase Invoice Item")
		Item = frappe.qb.DocType("Item")
		lines = (
			frappe.qb.from_(Line)
			.join(Invoice)
			.on(Line.parent == Invoice.name)
			.left_join(Item)
			.on(Line.item_code == Item.name)
			.select(Invoice.name, Line.expense_account, Line.base_net_amount)
			.where(
				(Invoice.docstatus == 1)
				& (Invoice.is_return == 0)
				& (Invoice.company == self.company)
				& Invoice.posting_date[self.start : self.end]
				& ((Item.is_stock_item == 0) | Item.name.isnull())
			)
		).run(as_dict=True)
		for row in lines:
			amounts[row.expense_account] += flt(row.base_net_amount)
			accounts.setdefault(row.expense_account, row.expense_account)
		budgets = self.monthly_budgets()
		return {
			"by_category": sorted(
				(
					{"category": category, "amount": amount, "budget": budgets.get(accounts.get(category))}
					for category, amount in amounts.items()
				),
				key=lambda row: -row["amount"],
			),
			"claims": len(claims),
			"purchase_invoices": len({row.name for row in lines}),
		}

	def monthly_budgets(self) -> dict:
		"""{account: a month's share of its submitted company Budget running at the period's start}."""
		if frappe.get_meta("Budget").has_field("budget_start_date"):
			# ERPNext 16: a Budget is for one account, over its own dates (15: a fiscal year's,
			# with a table of accounts)
			budgets = defaultdict(float)
			for row in frappe.get_all(
				"Budget",
				filters={
					"docstatus": 1,
					"company": self.company,
					"budget_start_date": ("<=", self.start),
					"budget_end_date": (">=", self.start),
				},
				fields=["account", "budget_amount", "budget_start_date", "budget_end_date"],
			):
				months = month_diff(row.budget_end_date, row.budget_start_date)
				budgets[row.account] += flt(row.budget_amount) / months
			return dict(budgets)
		fiscal_year = frappe.db.get_value(
			"Fiscal Year",
			{"year_start_date": ("<=", self.start), "year_end_date": (">=", self.start)},
			"name",
		)
		if not fiscal_year:
			return {}
		Budget = frappe.qb.DocType("Budget")
		Account = frappe.qb.DocType("Budget Account")
		return {
			row.account: flt(row.amount) / 12
			for row in (
				frappe.qb.from_(Account)
				.join(Budget)
				.on(Account.parent == Budget.name)
				.select(Account.account, Sum(Account.budget_amount).as_("amount"))
				.where(
					(Budget.docstatus == 1)
					& (Budget.company == self.company)
					& (Budget.fiscal_year == fiscal_year)
				)
				.groupby(Account.account)
			).run(as_dict=True)
		}

	def payables(self) -> list[dict]:
		"""Supplier bills posted by the period's end and still unpaid then, with what was owed
		on each at the end."""
		Invoice = frappe.qb.DocType("Purchase Invoice")
		return [
			{
				"supplier": row.supplier,
				"invoice": row.name,
				"due_date": row.due_date,
				"outstanding": flt(row.outstanding_amount),
			}
			for row in self.owed_at_end(
				Invoice,
				"Purchase Invoice",
				(Invoice.supplier, Invoice.name, Invoice.due_date),
				Invoice.is_return == 0,
			)
		]

	def cash_flow(self) -> dict:
		"""Money in and out of the company's Bank and Cash accounts, from the GL."""
		accounts = frappe.get_all(
			"Account",
			filters={
				"company": self.company,
				"account_type": ("in", CASH_ACCOUNT_TYPES),
				"is_group": 0,
			},
			pluck="name",
		)
		empty = {"inflow": 0.0, "outflow": 0.0, "net": 0.0, "opening": 0.0, "closing": 0.0}
		if not accounts:
			return {**empty, "by_account": []}
		Entry = frappe.qb.DocType("GL Entry")
		base = (
			frappe.qb.from_(Entry)
			.where((Entry.is_cancelled == 0) & (Entry.company == self.company) & Entry.account.isin(accounts))
			.groupby(Entry.account)
		)
		opening = {
			row.account: flt(row.balance)
			for row in base.select(Entry.account, Sum(Entry.debit - Entry.credit).as_("balance"))
			.where(Entry.posting_date < self.start)
			.run(as_dict=True)
		}
		moved = {
			row.account: row
			for row in base.select(
				Entry.account, Sum(Entry.debit).as_("inflow"), Sum(Entry.credit).as_("outflow")
			)
			.where(Entry.posting_date[self.start : self.end])
			.run(as_dict=True)
		}
		by_account = []
		totals = dict(empty)
		for account in sorted(accounts):
			row = moved.get(account) or frappe._dict(inflow=0, outflow=0)
			start_balance = opening.get(account, 0.0)
			end_balance = start_balance + flt(row.inflow) - flt(row.outflow)
			totals["inflow"] += flt(row.inflow)
			totals["outflow"] += flt(row.outflow)
			totals["opening"] += start_balance
			totals["closing"] += end_balance
			by_account.append({"account": account, "opening": start_balance, "closing": end_balance})
		totals["net"] = totals["inflow"] - totals["outflow"]
		return {**totals, "by_account": by_account}
