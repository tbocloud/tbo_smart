"""Factories and toggles shared by the tbo_smart tests. Never define helpers inside test files."""

import base64
import contextlib
import datetime
import functools
import io
import json
import math
import random
import time
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import erpnext
import frappe
import jwt
import requests
from cryptography.hazmat.primitives.asymmetric import rsa
from erpnext.setup.doctype.employee.test_employee import make_employee
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.integrations.oauth2 import get_oauth_server, get_token
from frappe.utils import (
	add_days,
	add_to_date,
	get_year_ending,
	get_year_start,
	getdate,
	now_datetime,
	nowdate,
)
from frappe.utils.nestedset import rebuild_tree
from frappe.utils.password import remove_encrypted_password, set_encrypted_password
from hrms.tests.test_utils import before_tests as hrms_before_tests
from jwt.algorithms import RSAAlgorithm
from PIL import Image
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request as WerkzeugRequest

from tbo_smart import lead_source
from tbo_smart.api.mobile import auth
from tbo_smart.api.mobile.capabilities import get_capabilities
from tbo_smart.api.mobile.utils import INSIGHTS_CACHE_PREFIX
from tbo_smart.checkin import place
from tbo_smart.install import setup_quotation_approval
from tbo_smart.sales.opportunity import customer_of
from tbo_smart.smart_leads.migration import note_html

TEST_HOLIDAY_LIST = "TBO Smart Test Holidays"
MS_TEST_TENANT = "11111111-2222-3333-4444-555555555555"
MS_TEST_CLIENT_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
MS_TEST_KEY_ID = "tbo-smart-test-key"
TEST_OAUTH_CLIENT_APP = "TBO Smart SSO Test"


def before_tests() -> None:
	"""Set up a fresh test site the way HRMS does before its own tests: run the setup wizard
	(company _Test Company in INR, fiscal year, chart of accounts, departments, designations)
	when no Company exists, enable all roles and give the company a holiday list.

	`run-tests --app tbo_smart` runs only this app's before_tests hook, so without this a new
	CI site has no Company or Department and make_employee fails."""
	hrms_before_tests()


def make_user(email: str, roles: list[str] | tuple = ()) -> str:
	"""A website-enabled User with exactly the extra roles given (adds, never removes)."""
	if not frappe.db.exists("User", email):
		# the suite creates more than the 60 users an hour Frappe's sign-up throttle allows on a
		# fresh site (some tests commit, so test users stay)
		with patch("frappe.core.doctype.user.user.throttle_user_creation"):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"send_welcome_email": 0,
				}
			).insert(ignore_permissions=True)
	user = frappe.get_doc("User", email)
	# Tests call this while signed in as a plain user, who may not save a User.
	user.flags.ignore_permissions = True
	user.add_roles(*roles)
	return email


def make_staff(email: str, roles: list[str] | tuple = (), **employee_fields) -> str:
	"""An active Employee linked to a User with the Employee role plus `roles`.

	`employee_fields` go onto the Employee (reports_to, leave_approver, expense_approver, ...).
	Returns the Employee name.
	"""
	make_user(email, ("Employee", *roles))
	ensure_company_holiday_list()
	return make_employee(email, company=erpnext.get_default_company(), **employee_fields)


def ensure_company_holiday_list() -> str:
	"""Give the default company a holiday list for this year (one holiday, no weekly offs). The
	holiday is the year's first day: tests ask for leave some days ahead, and a holiday later in
	the year failed them whenever the run fell just before it."""
	company = erpnext.get_default_company()
	if not frappe.db.exists("Holiday List", TEST_HOLIDAY_LIST):
		frappe.get_doc(
			{
				"doctype": "Holiday List",
				"holiday_list_name": TEST_HOLIDAY_LIST,
				"from_date": get_year_start(getdate()),
				"to_date": get_year_ending(getdate()),
				"holidays": [{"holiday_date": get_year_start(getdate()), "description": "New year"}],
			}
		).insert(ignore_permissions=True)
	frappe.db.set_value("Company", company, "default_holiday_list", TEST_HOLIDAY_LIST)
	return TEST_HOLIDAY_LIST


def delete_checkins(employee: str) -> None:
	"""Remove an employee's Employee Checkins, so the 60-second double-punch guard starts clean.

	Tests in a class share one transaction, so a punch from an earlier test is still there."""
	frappe.db.delete("Employee Checkin", {"employee": employee})


def set_hr_settings(**values) -> None:
	"""Write HR Settings fields directly (e.g. allow_employee_checkin_from_mobile_app=1)."""
	for field, value in values.items():
		frappe.db.set_single_value("HR Settings", field, value)


# A point near Kottayam; the test locations sit around it.
GEO_ORIGIN = (9.5091781, 76.5302819)
GEO_SHIFT_TYPE = "TBO Smart Geo Shift"


def offset_point(metres_north: float = 0, metres_east: float = 0, origin=GEO_ORIGIN) -> tuple[float, float]:
	"""A (latitude, longitude) the given metres north and east of `origin` (flat-earth
	approximation, accurate to well under a metre at these distances)."""
	latitude, longitude = origin
	return (
		latitude + metres_north / 111_320,
		longitude + metres_east / (111_320 * math.cos(math.radians(latitude))),
	)


def make_shift_location(name: str, radius: int = 100, metres_north: float = 0, metres_east: float = 0) -> str:
	"""A Shift Location centred `metres_north`/`metres_east` of GEO_ORIGIN with a check-in radius."""
	latitude, longitude = offset_point(metres_north, metres_east)
	if frappe.db.exists("Shift Location", name):
		frappe.db.set_value(
			"Shift Location",
			name,
			{"latitude": latitude, "longitude": longitude, "checkin_radius": radius},
		)
		return name
	return (
		frappe.get_doc(
			{
				"doctype": "Shift Location",
				"location_name": name,
				"latitude": latitude,
				"longitude": longitude,
				"checkin_radius": radius,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def make_shift_assignment(employee: str, shift_location: str | None = None) -> str:
	"""A submitted, active Shift Assignment from today (open-ended) on a 09:00-18:00 shift."""
	if not frappe.db.exists("Shift Type", GEO_SHIFT_TYPE):
		frappe.get_doc(
			{
				"doctype": "Shift Type",
				"__newname": GEO_SHIFT_TYPE,
				"start_time": "09:00:00",
				"end_time": "18:00:00",
			}
		).insert(ignore_permissions=True)
	assignment = frappe.get_doc(
		{
			"doctype": "Shift Assignment",
			"employee": employee,
			"shift_type": GEO_SHIFT_TYPE,
			"company": erpnext.get_default_company(),
			"start_date": nowdate(),
			"shift_location": shift_location,
			"status": "Active",
		}
	)
	assignment.insert(ignore_permissions=True)
	assignment.submit()
	return assignment.name


def set_checkin_settings(locations: list[str] | tuple = (), **values) -> None:
	"""Configure TBO Smart Settings → Check-in location in place: the fallback locations
	and any other field (enforce_checkin_radius, checkin_max_accuracy, checkin_anywhere_roles,
	reverse_geocode_url, reverse_geocode_email)."""
	settings = frappe.get_single("TBO Smart Settings")
	settings.update(values)
	settings.set("checkin_locations", [{"shift_location": name} for name in locations])
	settings.save(ignore_permissions=True)


def reset_checkin_settings() -> None:
	"""Check-in location settings back to their shipped defaults, with no fallback locations."""
	set_checkin_settings(
		enforce_checkin_radius=1,
		checkin_max_accuracy=100,
		checkin_anywhere_roles="HR Manager",
		reverse_geocode_url="https://nominatim.openstreetmap.org/reverse",
		reverse_geocode_email=None,
	)


def nominatim_response(address: dict | None = None, display_name: str = "", status: int = 200):
	"""A mocked `requests.get` result shaped like Nominatim's jsonv2 /reverse answer."""
	response = MagicMock()
	response.status_code = status
	response.json.return_value = {"address": address or {}, "display_name": display_name}
	if status >= 400:
		response.raise_for_status.side_effect = requests.HTTPError(f"{status}")
	return response


def clear_place_cache() -> None:
	"""Drop cached place names and the Nominatim rate-limit slot."""
	frappe.cache.delete_keys(place.CACHE_PREFIX)
	frappe.cache.delete(frappe.cache.make_key(place.SLOT_KEY))


def make_leave_type(name: str = "TBO Smart Casual Leave", **fields) -> str:
	"""A paid Leave Type that allows a negative balance, so tests can apply without an allocation.
	`fields` go onto a new type (e.g. include_holiday=1)."""
	if not frappe.db.exists("Leave Type", name):
		frappe.get_doc(
			{"doctype": "Leave Type", "leave_type_name": name, "allow_negative": 1, **fields}
		).insert(ignore_permissions=True)
	return name


def make_leave_allocation(employee: str, leave_type: str, days: float = 10) -> str:
	"""A submitted Leave Allocation for this calendar year."""
	allocation = frappe.get_doc(
		{
			"doctype": "Leave Allocation",
			"employee": employee,
			"leave_type": leave_type,
			"from_date": get_year_start(getdate()),
			"to_date": get_year_ending(getdate()),
			"new_leaves_allocated": days,
		}
	)
	allocation.insert(ignore_permissions=True)
	allocation.submit()
	return allocation.name


def make_leave_application(
	employee: str, leave_type: str, days_ahead: int = 7, approver: str | None = None
) -> str:
	"""An Open one-day Leave Application, inserted as Administrator."""
	day = add_days(nowdate(), days_ahead)
	application = frappe.get_doc(
		{
			"doctype": "Leave Application",
			"employee": employee,
			"leave_type": leave_type,
			"from_date": day,
			"to_date": day,
			"leave_approver": approver,
			"status": "Open",
			"posting_date": nowdate(),
		}
	)
	application.insert(ignore_permissions=True)
	return application.name


def ensure_employee_advance_account() -> str:
	"""The default company's Default Employee Advance Account. When it is missing or not a
	Receivable ledger (which HRMS requires), the company's first Receivable ledger becomes it."""
	company = erpnext.get_default_company()
	account = frappe.db.get_value("Company", company, "default_employee_advance_account")
	if not account or frappe.db.get_value("Account", account, "account_type") != "Receivable":
		account = frappe.db.get_value(
			"Account", {"company": company, "account_type": "Receivable", "is_group": 0}, "name"
		)
		frappe.db.set_value("Company", company, "default_employee_advance_account", account)
	return account


def ensure_expense_claim_payable_account() -> str:
	"""The default company's Default Expense Claim Payable Account, which an Expense Claim books to
	when approved. When it is missing, the company's first Payable ledger becomes it."""
	company = erpnext.get_default_company()
	account = frappe.db.get_value("Company", company, "default_expense_claim_payable_account")
	if not account:
		account = frappe.db.get_value(
			"Account", {"company": company, "account_type": "Payable", "is_group": 0}, "name"
		)
		frappe.db.set_value("Company", company, "default_expense_claim_payable_account", account)
	return account


def make_employee_advance(
	employee: str, amount: float = 1000, purpose: str = "Client visit", submit: bool = False
) -> str:
	"""An Employee Advance in the company currency, inserted (and optionally submitted) as
	Administrator."""
	company = erpnext.get_default_company()
	advance = frappe.get_doc(
		{
			"doctype": "Employee Advance",
			"employee": employee,
			"company": company,
			"posting_date": nowdate(),
			"purpose": purpose,
			"advance_amount": amount,
			"currency": frappe.get_cached_value("Company", company, "default_currency"),
			"exchange_rate": 1,
			"advance_account": ensure_employee_advance_account(),
		}
	)
	advance.insert(ignore_permissions=True)
	if submit:
		advance.submit()
	return advance.name


ADVANCE_TEST_WORKFLOW = "TBO Smart Advance Approval"


def make_advance_workflow(approver_role: str = "Expense Approver") -> str:
	"""An active Workflow on Employee Advance: Pending (draft) to Approved (submitted) or
	Rejected (draft), both actions allowed to `approver_role`. Pair with
	delete_advance_workflow."""
	for state in ("Pending", "Approved", "Rejected"):
		if not frappe.db.exists("Workflow State", state):
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert(
				ignore_permissions=True
			)
	for action in ("Approve", "Reject"):
		if not frappe.db.exists("Workflow Action Master", action):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert(
				ignore_permissions=True
			)
	delete_advance_workflow()
	frappe.get_doc(
		{
			"doctype": "Workflow",
			"workflow_name": ADVANCE_TEST_WORKFLOW,
			"document_type": "Employee Advance",
			"workflow_state_field": "workflow_state",
			"is_active": 1,
			"send_email_alert": 0,
			"states": [
				{"state": "Pending", "doc_status": "0", "allow_edit": "Employee"},
				{"state": "Approved", "doc_status": "1", "allow_edit": approver_role},
				{"state": "Rejected", "doc_status": "0", "allow_edit": approver_role},
			],
			"transitions": [
				{"state": "Pending", "action": "Approve", "next_state": "Approved", "allowed": approver_role},
				{"state": "Pending", "action": "Reject", "next_state": "Rejected", "allowed": approver_role},
			],
		}
	).insert(ignore_permissions=True)
	frappe.cache.hdel("workflow", "Employee Advance")
	return ADVANCE_TEST_WORKFLOW


def delete_advance_workflow() -> None:
	"""Remove the test workflow and commit. The first workflow on a site adds the
	`workflow_state` column (DDL, an implicit commit), so a rolled-back delete would leave
	the workflow active for every later test."""
	if frappe.db.exists("Workflow", ADVANCE_TEST_WORKFLOW):
		frappe.delete_doc("Workflow", ADVANCE_TEST_WORKFLOW, ignore_permissions=True, force=True)
		frappe.db.commit()  # nosemgrep
	frappe.cache.hdel("workflow", "Employee Advance")


def make_half_day_leave_application(employee: str, leave_type: str, approver: str | None = None):
	"""An Open three-day Leave Application, 20-22 days ahead, whose middle day is a half day."""
	application = frappe.get_doc(
		{
			"doctype": "Leave Application",
			"employee": employee,
			"leave_type": leave_type,
			"from_date": add_days(nowdate(), 20),
			"to_date": add_days(nowdate(), 22),
			"half_day": 1,
			"half_day_date": add_days(nowdate(), 21),
			"leave_approver": approver,
			"status": "Open",
			"posting_date": nowdate(),
		}
	)
	application.insert(ignore_permissions=True)
	return application


def make_expense_claim_type(name: str = "TBO Smart Travel") -> str:
	"""An Expense Claim Type with a default expense account for the default company."""
	company = erpnext.get_default_company()
	if not frappe.db.exists("Expense Claim Type", name):
		account = frappe.db.get_value(
			"Account", {"company": company, "root_type": "Expense", "is_group": 0}, "name"
		)
		frappe.get_doc(
			{
				"doctype": "Expense Claim Type",
				"expense_type": name,
				"accounts": [{"company": company, "default_account": account}],
			}
		).insert(ignore_permissions=True)
	return name


def make_salary_slip_record(employee: str, start_date: str, net_pay: float = 1000) -> str:
	"""A submitted Salary Slip row written straight to the DB (no salary structure needed).

	Only for permission and listing tests: it skips Salary Slip validation on purpose.
	"""
	slip = frappe.new_doc("Salary Slip")
	slip.update(
		{
			"employee": employee,
			"employee_name": frappe.db.get_value("Employee", employee, "employee_name"),
			"company": erpnext.get_default_company(),
			"posting_date": start_date,
			"start_date": start_date,
			"end_date": add_days(start_date, 27),
			"gross_pay": net_pay,
			"net_pay": net_pay,
			"docstatus": 1,
		}
	)
	slip.set_new_name()
	slip.db_insert()
	return slip.name


def make_approved_leave_record(
	employee: str, leave_type: str, from_date: str, to_date: str, days: float, **fields
) -> str:
	"""A submitted, Approved Leave Application written straight to the DB (no allocation or
	approver checks); `fields` such as half_day, half_day_date or description go onto it.

	Only for report tests: it skips Leave Application validation on purpose."""
	application = frappe.new_doc("Leave Application")
	application.update(
		{
			"employee": employee,
			"employee_name": frappe.db.get_value("Employee", employee, "employee_name"),
			"company": erpnext.get_default_company(),
			"leave_type": leave_type,
			"from_date": from_date,
			"to_date": to_date,
			"total_leave_days": days,
			"posting_date": from_date,
			"status": "Approved",
			"docstatus": 1,
			**fields,
		}
	)
	application.set_new_name()
	application.db_insert()
	return application.name


def make_hub_proposal_record(hub_project: str, quotation: str, status: str = "Accepted") -> str:
	"""A TBO Proposal for `quotation` that a hub project points at, written straight to the DB
	(its lead and content are not needed by the hub reports)."""
	proposal = frappe.new_doc("TBO Proposal")
	proposal.update(
		{
			"title": f"Proposal for {hub_project}",
			"status": status,
			"quotation": quotation,
			"hub_project": hub_project,
		}
	)
	proposal.set_new_name()
	proposal.db_insert()
	return proposal.name


def make_proposal_invoice(proposal: str, rate: float = 1000, due_in: int = 0):
	"""A submitted Sales Invoice to the quotation test customer that carries `proposal`
	(tbo_proposal), due `due_in` days from today (negative: already overdue). Returns the
	Document."""
	customer = frappe.db.get_value("Customer", {"customer_name": QUOTATION_TEST_CUSTOMER}, "name")
	invoice = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"customer": customer or make_customer(QUOTATION_TEST_CUSTOMER),
			"company": erpnext.get_default_company(),
			"set_posting_time": 1,
			"posting_date": add_days(nowdate(), min(due_in, 0)),
			"due_date": add_days(nowdate(), due_in),
			"tbo_proposal": proposal,
			"items": [{"item_code": make_quotation_item(), "qty": 1, "rate": rate}],
		}
	)
	invoice.insert(ignore_permissions=True)
	invoice.submit()
	return invoice


def make_lead(owner: str, first_name: str = "Test Lead", **fields) -> str:
	"""An ERPNext Lead owned by `owner`, inserted as Administrator; `fields` are Lead fields
	(company_name, email_id, mobile_no, source, tbo_stage, …). It is inserted as it was
	(`leads_as_they_were`), so fixtures may share a number; one lead per number has its own tests."""
	lead = frappe.get_doc({"doctype": "Lead", "first_name": first_name, "lead_owner": owner, **fields})
	won_by_the_system(lead)
	with leads_as_they_were():
		lead.insert(ignore_permissions=True)
	return lead.name


def make_lead_created_by_admin(owner: str, first_name: str = "Test Lead", **fields) -> str:
	"""`make_lead`, created by Administrator whoever is the session user: the creator of a lead
	still reads it after handing it over, so a lead meant to be hidden from the session user must
	not be created by them."""
	user = frappe.session.user
	frappe.set_user("Administrator")
	try:
		return make_lead(owner, first_name, **fields)
	finally:
		frappe.set_user(user)


@contextlib.contextmanager
def leads_as_they_were():
	"""Leads saved inside are copied as they were, as the CRM cutover does (flag `tbo_cutover`):
	a number another lead has is not refused, so a test can set up the duplicates made before
	one lead per number."""
	before = frappe.flags.get("tbo_cutover")
	frappe.flags.tbo_cutover = True
	try:
		yield
	finally:
		frappe.flags.tbo_cutover = before


def make_company(name: str, abbr: str, **fields) -> str:
	"""A Company besides the default one, in India and INR unless `fields` say otherwise (country,
	default_currency, is_group), for tests that keep leads to one company."""
	if not frappe.db.exists("Company", name):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": name,
				"abbr": abbr,
				"default_currency": "INR",
				"country": "India",
				**fields,
			}
		).insert(ignore_permissions=True)
	return name


def allow_company(user: str, company: str) -> str:
	"""A User Permission giving `user` only `company` (all doctypes), as the hub sets one."""
	return (
		frappe.get_doc({"doctype": "User Permission", "user": user, "allow": "Company", "for_value": company})
		.insert(ignore_permissions=True)
		.name
	)


def remove_company_permissions(users: list[str] | tuple) -> None:
	"""Take away `users`' User Permissions on Company, and Frappe's cached copy of their
	permissions (a plain delete leaves the cache, so a later test would still be held to them)."""
	frappe.db.delete("User Permission", {"user": ("in", list(users)), "allow": "Company"})
	for user in users:
		frappe.cache.hdel("user_permissions", user)


def call_in_company(company: str | None, method, *args, **kwargs):
	"""`method(*args, **kwargs)` as one hub request that names `company` as its `erp_company`.
	One call per request, as the hub makes them: the call's `frappe.set_user` empties
	frappe.form_dict, so a second call would no longer name the company."""
	frappe.form_dict["erp_company"] = company
	try:
		return method(*args, **kwargs)
	finally:
		frappe.form_dict.pop("erp_company", None)


def get_lead_numbers(lead: str) -> list[tuple]:
	"""[(number, status, is_primary)] of the lead's numbers, main number first, then in use, then Old and Wrong."""
	from tbo_smart.sales import numbers

	return [(row["number"], row["status"], row["is_primary"]) for row in numbers.numbers_of(lead)]


def make_lead_without_number_rows(owner: str, first_name: str = "Legacy Lead", **fields) -> str:
	"""A Lead as it was before the number table: its mobile, phone and WhatsApp fields set and no
	number rows."""
	lead = make_lead(owner, first_name, **fields)
	frappe.db.delete("TBO Lead Number", {"parent": lead})
	return lead


def get_lead_notes(lead: str) -> list[str]:
	"""The text of the lead's notes (Comments), oldest first."""
	return frappe.get_all(
		"Comment",
		filters={"reference_doctype": "Lead", "reference_name": lead, "comment_type": "Comment"},
		pluck="content",
		order_by="creation asc",
	)


def make_content_lead(owner: str, first_name: str = "Test Content Lead", **fields) -> str:
	"""A Lead of the Content / Digital Marketing type (so its documents follow the strategy chain)."""
	return make_lead(owner, first_name, tbo_lead_type="Content / Digital Marketing", **fields)


def make_lead_department(
	name: str,
	lead_type: str = "ERP / Software",
	heads: list[str] | tuple = (),
	members: list[str] | tuple = (),
	is_active: int = 1,
	assignment: str = "Manual",
	stale_after_days: int = 0,
	products: list[dict] | tuple = (),
) -> str:
	"""A TBO Lead Department with the given heads and members (members in the order given, the
	round robin's order) and `products` (rows of product_name, is_active, intro_line), inserted
	as Administrator."""
	doc = frappe.get_doc(
		{
			"doctype": "TBO Lead Department",
			"department_name": name,
			"lead_type": lead_type,
			"is_active": is_active,
			"assignment": assignment,
			"stale_after_days": stale_after_days,
			"heads": [{"user": user} for user in heads],
			"members": [{"user": user} for user in members],
			"products": list(products),
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def delete_lead_departments(names: list[str] | tuple) -> None:
	"""Delete the departments called `names` (their leads must be gone first) and commit."""
	for name in names:
		frappe.delete_doc("TBO Lead Department", name, force=True, ignore_missing=True)
	frappe.db.commit()  # nosemgrep


def delete_leads_matching(**filters) -> None:
	"""Delete the leads that match `filters` (e.g. email_id=("like", "%@wave1.test")) with their
	ToDos, notes, emails and stage rows, then commit."""
	for lead in frappe.get_all("Lead", filters=filters, pluck="name"):
		for doctype, reference in (
			("ToDo", "reference_name"),
			("Comment", "reference_name"),
			("Communication", "reference_name"),
		):
			frappe.db.delete(doctype, {reference: lead})
		frappe.delete_doc("Lead", lead, force=True, ignore_permissions=True)
	frappe.db.commit()  # nosemgrep


def delete_industries(names: list[str] | tuple) -> None:
	"""Delete the Industry Types a test added (leads still using one are cleared first)."""
	for name in names:
		frappe.db.set_value("Lead", {"industry": name}, "industry", None)
		frappe.delete_doc("Industry Type", name, force=True, ignore_permissions=True)


def age_lead_activity(lead: str, days: int) -> None:
	"""Make everything recorded on the lead (its creation, stage rows, ToDos, notes, emails,
	events and calls) `days` days old, so the lead looks untouched since then."""
	then = frappe.utils.add_days(frappe.utils.now_datetime(), -days)
	frappe.db.set_value("Lead", lead, "creation", then, update_modified=False)
	frappe.db.sql(
		"update `tabTBO Stage Change` set changed_on=%s where parent=%s and parenttype='Lead'", (then, lead)
	)
	frappe.db.sql(
		"update `tabToDo` set creation=%s, modified=%s where reference_type='Lead' and reference_name=%s",
		(then, then, lead),
	)
	for doctype in ("Comment", "Communication"):
		frappe.db.sql(
			f"update `tab{doctype}` set creation=%s where reference_doctype='Lead' and reference_name=%s",
			(then, lead),
		)


def make_log_email_account(email_id: str = "wave1.log@tbosmart.test") -> str:
	"""An Email Account (no mail server) to name as TBO Smart Settings' lead email log mailbox."""
	if not frappe.db.exists("Email Account", email_id):
		frappe.get_doc(
			{
				"doctype": "Email Account",
				"email_account_name": email_id,
				"email_id": email_id,
				"enable_incoming": 0,
				"enable_outgoing": 0,
			}
		).insert(ignore_permissions=True)
	return email_id


def make_email_communication(sender: str, recipients: str, account: str | None = None, cc: str = ""):
	"""A Communication of the Email medium on `account`, from `sender` to `recipients`."""
	return frappe.get_doc(
		{
			"doctype": "Communication",
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received",
			"sender": sender,
			"recipients": recipients,
			"cc": cc,
			"subject": "Wave 1 mail",
			"content": "Hello",
			"email_account": account,
		}
	).insert(ignore_permissions=True)


def make_sales_stage(name: str, kind: str = "Ongoing", probability: float = 0, position: int = 0) -> str:
	"""A Sales Stage typed for the deal pipeline (tbo_stage_type), created or updated."""
	values = {"tbo_stage_type": kind, "tbo_probability": probability, "tbo_position": position}
	if frappe.db.exists("Sales Stage", name):
		frappe.db.set_value("Sales Stage", name, values)
	else:
		frappe.get_doc({"doctype": "Sales Stage", "stage_name": name, **values}).insert(
			ignore_permissions=True
		)
	frappe.clear_document_cache("Sales Stage", name)
	return name


def make_deal(owner: str, status: str = "Qualification", deal_value: float = 1000, **fields) -> str:
	"""An Opportunity (a deal) owned by `owner` in the Sales Stage `status`, made out to a new
	organization (Prospect) unless `fields` name the party; inserted as Administrator."""
	if not frappe.db.exists("Sales Stage", status):
		make_sales_stage(status)
	if "party_name" not in fields:
		fields.update(
			opportunity_from="Prospect",
			party_name=make_organization(f"TBO Deal {frappe.generate_hash(length=8)}"),
		)
	deal = frappe.get_doc(
		{
			"doctype": "Opportunity",
			"opportunity_owner": owner,
			"sales_stage": status,
			"opportunity_amount": deal_value,
			"company": erpnext.get_default_company(),
			**fields,
		}
	)
	deal.insert(ignore_permissions=True)
	return deal.name


def make_test_mobile() -> str:
	"""A random 9-digit mobile number without country code or trunk 0 (e.g. 504182276), so
	duplicate-check tests never match a lead left by another test or an earlier run."""
	return "50" + str(int(frappe.generate_hash(length=12), 16))[-7:].zfill(7)


def make_organization(name: str) -> str:
	"""A Prospect (an organization) named `name`, inserted as Administrator."""
	organization = frappe.get_doc({"doctype": "Prospect", "company_name": name})
	organization.insert(ignore_permissions=True)
	return organization.name


def make_contact(first_name: str, phone: str | None = None, email: str | None = None) -> str:
	"""A Contact with an optional primary mobile (phone_nos) and primary email (email_ids)."""
	contact = frappe.get_doc({"doctype": "Contact", "first_name": first_name})
	if phone:
		contact.append("phone_nos", {"phone": phone, "is_primary_mobile_no": 1})
	if email:
		contact.append("email_ids", {"email_id": email, "is_primary": 1})
	contact.insert(ignore_permissions=True)
	return contact.name


def make_customer(customer_name: str) -> str:
	"""An ERPNext Customer (Company) in the first leaf customer group and territory."""
	customer = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name,
			"customer_type": "Company",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
		}
	)
	customer.insert(ignore_permissions=True)
	return customer.name


# ---------- Quotation discount and commission control ----------

QUOTATION_TEST_CUSTOMER = "TBO Smart Quotation Customer"
QUOTATION_TEST_ITEM = "TBO Smart Quotation Service"


def configure_quotation_approval(
	enabled: int = 1, applies_to: str = "Both", limits: dict | None = None
) -> None:
	"""Turn quotation adjustment control on (or off) and set every level's limits.

	`limits` maps a level name to (max discount %, max commission %); levels left out get 0,
	which means not set. Saves the settings so the cached copy is refreshed."""
	setup_quotation_approval()
	settings = frappe.get_single("TBO Quotation Approval Settings")
	settings.enabled = enabled
	settings.applies_to = applies_to
	for row in settings.levels:
		row.max_discount, row.max_commission = (limits or {}).get(row.level, (0, 0))
	settings.save(ignore_permissions=True)


def make_quotation_item(item_code: str = QUOTATION_TEST_ITEM, uom: str = "Nos") -> str:
	"""A non-stock sales Item in the first leaf item group, in `uom` (Nos takes whole numbers only;
	ERPNext's Day takes fractions), if the site does not have it yet."""
	if not frappe.db.exists("Item", item_code):
		frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_name": item_code,
				"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
				"stock_uom": uom,
				"is_stock_item": 0,
				"is_sales_item": 1,
			}
		).insert(ignore_permissions=True)
	return item_code


def make_quotation(rate: float = 1000, qty: float = 1, discount: float = 0, commission: float = 0):
	"""A draft Quotation for the test customer and item, inserted as the session user so the
	adjustment control judges that user. `discount` is the additional discount %, `commission`
	the Commission %. The price list rate is `rate`: ERPNext saves the first rate an item is quoted
	at as its Item Price, so another test's rate would count as a discount. Returns the Document."""
	customer = frappe.db.get_value("Customer", {"customer_name": QUOTATION_TEST_CUSTOMER}, "name")
	quotation = frappe.get_doc(
		{
			"doctype": "Quotation",
			"quotation_to": "Customer",
			"party_name": customer or make_customer(QUOTATION_TEST_CUSTOMER),
			"company": erpnext.get_default_company(),
			"transaction_date": nowdate(),
			"valid_till": add_days(nowdate(), 30),
			"additional_discount_percentage": discount,
			"tbo_commission_rate": commission,
			"items": [
				{"item_code": make_quotation_item(), "qty": qty, "rate": rate, "price_list_rate": rate}
			],
		}
	)
	quotation.insert(ignore_permissions=True)
	return quotation


def save_quotation(quotation, **values):
	"""Reload, set `values` and save the Quotation as the session user. Returns the Document."""
	quotation.reload()
	quotation.update(values)
	quotation.save(ignore_permissions=True)
	return quotation


def get_adjustments(quotation: str, kind: str | None = None) -> list[frappe._dict]:
	"""A quotation's TBO Quotation Adjustments, oldest first, with their steps' actions."""
	filters = {"quotation": quotation, **({"kind": kind} if kind else {})}
	rows = frappe.get_all(
		"TBO Quotation Adjustment", filters=filters, fields=["*"], order_by="creation asc, name asc"
	)
	for row in rows:
		row.actions = frappe.get_all(
			"TBO Quotation Adjustment Step", filters={"parent": row.name}, pluck="action", order_by="idx"
		)
	return rows


def make_lead_source(name: str) -> str:
	"""A lead source named `name`, if the site does not have it yet."""
	lead_source.ensure(name)
	return name


def make_card_image_base64() -> str:
	"""A small real JPEG as base64, as the app sends a scanned business card."""
	content = io.BytesIO()
	Image.new("RGB", (8, 8), "white").save(content, format="JPEG")
	return base64.b64encode(content.getvalue()).decode()


def make_image_base64(image_format: str = "PNG", size: tuple[int, int] = (8, 8)) -> str:
	"""A small real image of `image_format` (PNG, JPEG, WEBP, GIF) as base64, as a lead photo is sent."""
	content = io.BytesIO()
	Image.new("RGB", size, "white").save(content, format=image_format)
	return base64.b64encode(content.getvalue()).decode()


def find_match(matches: list[dict], kind: str, name: str | None = None) -> dict:
	"""The first check_duplicates match of `kind` (and `name`, when given); StopIteration if none."""
	return next(row for row in matches if row["kind"] == kind and (name is None or row["name"] == name))


def get_note_texts(lead: dict) -> list[str]:
	"""The note texts of a lead returned by crm.get_lead / create_lead."""
	return [note["text"] for note in lead["notes"]]


def enable_mobile_push() -> None:
	frappe.db.set_single_value("TBO Smart Settings", "enable_mobile_push", 1)


def disable_mobile_push() -> None:
	frappe.db.set_single_value("TBO Smart Settings", "enable_mobile_push", 0)


def make_mobile_device(user: str, token: str, platform: str = "android") -> str:
	"""A TBO Mobile Device row for `user`, owned by that user."""
	device = frappe.get_doc(
		{"doctype": "TBO Mobile Device", "user": user, "expo_push_token": token, "platform": platform}
	)
	device.insert(ignore_permissions=True)
	frappe.db.set_value("TBO Mobile Device", device.name, "owner", user)
	return device.name


def make_attendance(employee: str, day: str, status: str = "Present", late_entry: int = 0) -> str:
	"""A submitted Attendance for one employee and day, inserted as Administrator."""
	attendance = frappe.get_doc(
		{
			"doctype": "Attendance",
			"employee": employee,
			"company": frappe.db.get_value("Employee", employee, "company"),
			"attendance_date": day,
			"status": status,
			"late_entry": late_entry,
		}
	)
	attendance.insert(ignore_permissions=True)
	attendance.submit()
	return attendance.name


def make_sales_hierarchy_node(user: str, reports_to: str | None = None) -> str:
	"""A TBO Sales Hierarchy node for `user` under the node `reports_to`; rebuilds the tree."""
	node = frappe.get_doc(
		{
			"doctype": "TBO Sales Hierarchy",
			"user": user,
			"reports_to": reports_to,
			"is_group": 1,
		}
	)
	node.insert(ignore_permissions=True)
	rebuild_tree("TBO Sales Hierarchy")
	return node.name


def enable_sales_hierarchy() -> None:
	frappe.db.set_single_value("TBO Smart Settings", "enable_sales_hierarchy", 1)


def disable_sales_hierarchy(users: list[str] | tuple = ()) -> None:
	"""Turn the sales hierarchy off and delete the nodes of `users`, and commit (some tests
	commit, so a node they made may already be persisted)."""
	frappe.db.set_single_value("TBO Smart Settings", "enable_sales_hierarchy", 0)
	for user in users:
		frappe.db.delete("TBO Sales Hierarchy", {"user": user})
	frappe.db.commit()  # nosemgrep


def clear_insights_cache() -> None:
	"""Drop every cached team or sales insight so a test sees its own fixtures."""
	frappe.cache.delete_keys(INSIGHTS_CACHE_PREFIX)


def age_document(doctype: str, name: str, days: int) -> None:
	"""Move a document's `modified` back by `days` without touching anything else."""
	frappe.db.set_value(doctype, name, "modified", add_days(now_datetime(), -days), update_modified=False)


def capabilities_as(user: str) -> frappe._dict:
	"""Switch the session to `user` and return their capabilities."""
	frappe.set_user(user)
	return get_capabilities()


def get_deal_base_value(name: str) -> float:
	"""A deal's value in the company currency, as insights count it."""
	return frappe.db.get_value("Opportunity", name, "base_opportunity_amount")


def get_all_keys(value) -> list[str]:
	"""Every dict key anywhere in a nested API response."""
	keys = []
	if isinstance(value, dict):
		for key, item in value.items():
			keys += [key, *get_all_keys(item)]
	elif isinstance(value, list):
		for item in value:
			keys += get_all_keys(item)
	return keys


def delete_sales_records(owners: list[str] | tuple) -> None:
	"""Delete the deals, leads, notes, calls and tasks of `owners` and commit (some tests commit,
	e.g. through an email sent at once, so fixtures can outlive the test's rollback)."""
	owners = list(owners)
	leads = frappe.get_all("Lead", filters={"lead_owner": ("in", owners)}, pluck="name")
	for child in ("TBO Lead Number", "TBO Lead Contact"):
		frappe.db.delete(child, {"parent": ("in", leads)})
	for doctype, owner_field in (
		("Opportunity", "opportunity_owner"),
		("Lead", "lead_owner"),
		("Comment", "owner"),
		("Event", "owner"),
		("ToDo", "allocated_to"),
	):
		frappe.db.delete(doctype, {owner_field: ("in", owners)})
	frappe.db.commit()  # nosemgrep


# ---------- Smart leads (docs/smart-leads.md) ----------

SMART_LEAD_SWITCHES = (
	"enable_lead_scoring",
	"lead_scoring_use_ai",
	"enable_lead_follow_ups",
	"enable_lead_notes",
	"enable_lead_triage",
)
TEST_TEAMS_DM_URL = (
	"https://prod-01.westeurope.logic.azure.com/workflows/abc/triggers/manual/paths/invoke"
	"?api-version=2016-06-01&sp=%2Ftriggers%2Fmanual%2Frun&sv=1.0&sig=test-signature"
)
TEST_OPENAI_KEY = "sk-test-openai-key-123456789"
TEST_ANTHROPIC_KEY = "sk-test-kimi-key-987654321"


def set_smart_lead_settings(**values) -> None:
	"""Write TBO Smart Settings fields directly and drop the cached settings document."""
	for field, value in values.items():
		frappe.db.set_single_value("TBO Smart Settings", field, value)
	frappe.clear_document_cache("TBO Smart Settings", "TBO Smart Settings")


def enable_smart_leads(**values) -> None:
	"""Every smart lead switch on (scoring, AI scoring, follow-ups, notes, triage) with the
	default numbers, plus any `values`."""
	defaults = {
		**{switch: 1 for switch in SMART_LEAD_SWITCHES},
		"call_today_size": 12,
		"lead_stale_days": 21,
		"lead_ladder_l1_days": 2,
		"lead_ladder_l2_days": 4,
		"lead_ladder_l3_days": 7,
		"lead_manager_role": "Sales Manager",
		"triage_max_leads": 300,
		"triage_daily_capacity": 15,
		"ai_daily_lead_limit": 200,
		"lead_fallback_owner": None,
		"lead_digest_sent_on": None,
	}
	set_smart_lead_settings(**{**defaults, **values})


def disable_smart_leads() -> None:
	"""Every smart lead switch off, no AI keys, no Teams URL, and no AI pause left in Redis."""
	from tbo_smart.ai import reset_provider_state

	set_smart_lead_settings(
		**{switch: 0 for switch in SMART_LEAD_SWITCHES}, enable_ai_leads=0, lead_fallback_owner=None
	)
	for field in ("openai_api_key", "anthropic_api_key", "teams_dm_workflow_url"):
		store_settings_secret(field, None)
	reset_provider_state()


def configure_ai_providers(openai: bool = True, anthropic: bool = False, primary: str = "OpenAI") -> None:
	"""Store test keys and models for the AI provider sections (prices: $2 / $8 per 1M tokens)."""
	from tbo_smart.ai import reset_provider_state

	set_smart_lead_settings(
		ai_primary_provider=primary,
		ai_failover=1,
		openai_base_url="https://api.openai.com/v1",
		openai_model="gpt-5.6-luna",
		openai_input_price=2,
		openai_output_price=8,
		anthropic_base_url="https://api.moonshot.ai/anthropic",
		anthropic_model="kimi-k2.6",
		anthropic_input_price=1,
		anthropic_output_price=4,
	)
	for field, key, wanted in (
		("openai_api_key", TEST_OPENAI_KEY, openai),
		("anthropic_api_key", TEST_ANTHROPIC_KEY, anthropic),
	):
		store_settings_secret(field, key if wanted else None)
	reset_provider_state()


def set_teams_dm_url(url: str | None = TEST_TEAMS_DM_URL) -> None:
	"""Store (or with None remove) the Teams DM workflow URL."""
	store_settings_secret("teams_dm_workflow_url", url)


def store_settings_secret(field: str, value: str | None) -> None:
	"""A TBO Smart Settings Password field as a save from the form leaves it: encrypted in
	__Auth and "*****" in the document (None removes both)."""
	if value:
		set_encrypted_password("TBO Smart Settings", "TBO Smart Settings", value, field)
	else:
		remove_encrypted_password("TBO Smart Settings", "TBO Smart Settings", field)
	set_smart_lead_settings(**{field: "*****" if value else None})


def ai_http_response(status: int = 200, body: dict | None = None) -> MagicMock:
	"""A fake requests.Response with this status and JSON body."""
	response = MagicMock()
	response.status_code = status
	response.ok = status < 400
	response.reason = "Error" if status >= 400 else "OK"
	response.json.return_value = body or {}
	return response


def openai_answer(answer: dict, prompt_tokens: int = 1000, completion_tokens: int = 200) -> MagicMock:
	"""An OpenAI Chat Completions 200 whose message content is `answer` as JSON."""
	return ai_http_response(
		200,
		{
			"choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
			"usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens},
		},
	)


def anthropic_answer(answer: dict) -> MagicMock:
	"""An Anthropic Messages API 200 whose text block is `answer` as JSON."""
	return ai_http_response(
		200,
		{
			"content": [{"type": "text", "text": json.dumps(answer)}],
			"usage": {"input_tokens": 500, "output_tokens": 100},
			"stop_reason": "end_turn",
		},
	)


def mock_ai(*responses):
	"""Patch the AI module's HTTP calls to answer `responses` in order (a function may build
	one from the request: fn(url, json) -> response). Use as a context manager; the mock's
	call_args_list shows each request (a speech request's form is in `data`, its audio in
	`files`)."""

	def answer(url, json=None, headers=None, timeout=None, data=None, files=None):
		reply = queue.pop(0) if queue else ai_http_response(500, {"error": {"message": "no more answers"}})
		return reply if isinstance(reply, MagicMock) else reply(url, json)

	queue = list(responses)
	return patch("tbo_smart.ai.requests.post", side_effect=answer)


def enable_ai_leads(**values) -> None:
	"""AI runs leads on with an OpenAI test key, the smart lead switches as given in `values`
	(scoring and the rest stay as they are)."""
	configure_ai_providers(openai=True)
	set_smart_lead_settings(
		**{"enable_ai_leads": 1, "ai_daily_lead_limit": 200, "lead_stale_days": 21, **values}
	)


def read_lead_with_ai(lead: str, text: str = "Asked for a demo of billing") -> None:
	"""Switch AI runs leads on and let the AI read `lead` (answering ai_lead_insight) after a
	note with `text`."""
	enable_ai_leads()
	with mock_ai(openai_answer(ai_lead_insight())):
		make_lead_note(lead, text)


def get_mobile_lead_names(**filters) -> set[str]:
	"""The names the app's lead list (crm.get_leads) returns for `filters`, as the session user."""
	from tbo_smart.api.mobile import crm

	return {row["name"] for row in crm.get_leads(page_length=100, **filters)["data"]}


def ai_lead_insight(**overrides) -> dict:
	"""The JSON an AI answers for a lead insight (autopilot.INSIGHT_PROMPT), with `overrides`."""
	return {
		"summary": "Owner of a textile shop who wants billing software; asked for a demo.",
		"sentiment": "Positive",
		"intent": "High",
		"signals": ["asked for a demo"],
		"next_action": {
			"what": "Call to fix the demo",
			"why": "They asked for a demo",
			"channel": "call",
			"due": str(add_days(nowdate(), 2)),
		},
		"suggested_stage": "Positive / Interested",
		"stage_reason": "They asked for a demo",
		"message": {
			"channel": "whatsapp",
			"subject": None,
			"text": "Hello, thanks for your interest. Shall we set up the demo this week? Regards, Anu",
		},
		**overrides,
	}


def make_lead_email(lead: str, subject: str, content: str, received: bool = True) -> str:
	"""An email (Communication) on a lead, as a received or sent mail leaves it."""
	email = frappe.get_doc(
		{
			"doctype": "Communication",
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received" if received else "Sent",
			"subject": subject,
			"content": content,
			"reference_doctype": "Lead",
			"reference_name": lead,
			"communication_date": now_datetime(),
		}
	)
	email.insert(ignore_permissions=True)
	return email.name


def make_lead_quotation(lead: str) -> str:
	"""A draft Quotation made out to a lead (`quotation_to` Lead), inserted as Administrator."""
	quotation = frappe.get_doc(
		{
			"doctype": "Quotation",
			"quotation_to": "Lead",
			"party_name": lead,
			"company": erpnext.get_default_company(),
			"transaction_date": nowdate(),
			"valid_till": add_days(nowdate(), 30),
			"items": [{"item_code": make_quotation_item(), "qty": 1, "rate": 1000}],
		}
	)
	quotation.insert(ignore_permissions=True)
	return quotation.name


def make_migration_note(lead: str, old_id: str = "CRM-LEAD-2025-00001", **fields) -> str:
	"""The note the 2026-10-14 migration left on a lead, as the cutover copies it (a Comment
	starting with its title): "Label: value" lines for status, source, owner, created, remarks,
	priority and project_type (labels as the parser reads them)."""
	labels = {
		"status": "Status",
		"source": "Source",
		"owner": "Lead Owner",
		"created": "Created On",
		"priority": "Priority",
		"project_type": "Project Type",
		"remarks": "Remarks",
	}
	content = "".join(f"<p>{labels[key]}: {value}</p>" for key, value in fields.items())
	return make_lead_note(lead, note_html(f"Migrated from tboindia-old {old_id}", content))


def make_lead_note(lead: str, text: str, days_ago: int = 0) -> str:
	"""A note (Comment) on a lead, its creation moved `days_ago` days back."""
	note = frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Comment",
			"content": text,
			"reference_doctype": "Lead",
			"reference_name": lead,
		}
	)
	note.insert(ignore_permissions=True)
	if days_ago:
		frappe.db.set_value(
			"Comment", note.name, "creation", add_days(now_datetime(), -days_ago), update_modified=False
		)
	return note.name


def make_lead_task(
	lead: str,
	due,
	assigned_to: str,
	status: str = "Open",
	task_type: str | None = "Sales follow-up",
	description: str = "Follow up",
) -> str:
	"""An open ToDo (a follow-up) on a lead due on `due`'s day, inserted as Administrator;
	`description` "AI: …" makes it one the AI scheduled."""
	task = frappe.get_doc(
		{
			"doctype": "ToDo",
			"description": description,
			"status": status,
			"priority": "Medium",
			"allocated_to": assigned_to,
			"date": getdate(due),
			"reference_type": "Lead",
			"reference_name": lead,
			"tbo_task_type": task_type,
		}
	)
	task.insert(ignore_permissions=True)
	return task.name


def change_lead_stage(lead: str, stage: str, **fields) -> None:
	"""Save a new stage on a lead as Administrator, so its stage log keeps the change."""
	doc = frappe.get_doc("Lead", lead)
	doc.update({"tbo_stage": stage, **fields})
	won_by_the_system(doc)
	doc.save(ignore_permissions=True)


def won_by_the_system(doc) -> None:
	"""A fixture set to Closed – Won is won as the system wins it (a quotation accepted), so it
	isn't asked for a proposal that reached the client."""
	if doc.get("tbo_stage") == "Closed – Won":
		doc.flags.tbo_auto_status = True


def age_lead(lead: str, days: int) -> None:
	"""Move a lead's creation `days` back (and its first stage log row with it)."""
	when = add_days(now_datetime(), -days)
	frappe.db.set_value("Lead", lead, "creation", when, update_modified=False)
	frappe.db.set_value(
		"TBO Stage Change", {"parent": lead, "idx": 1}, "changed_on", when, update_modified=False
	)


def make_lead_change(lead: str, user: str) -> None:
	"""A row of the lead change feed: `user` changed the lead now."""
	change = frappe.get_doc(
		{"doctype": "TBO Lead Change", "lead": lead, "change_type": "Lead", "at": now_datetime()}
	).insert(ignore_permissions=True)
	change.db_set("owner", user, update_modified=False)


def set_stage_log_time(lead: str, idx: int, when) -> None:
	"""Move one row of a lead's stage log (1 is the lead coming in) to `when`."""
	frappe.db.set_value(
		"TBO Stage Change", {"parent": lead, "idx": idx}, "changed_on", when, update_modified=False
	)


def make_call(
	agent: str,
	lead: str | None = None,
	status: str = "Answered",
	direction: str = "Outgoing",
	started_at=None,
	provider_status: str | None = None,
) -> str:
	"""A TBO Call taken by `agent` on `lead` (now by default), inserted as Administrator;
	`provider_status` is CallerDesk's own end result (e.g. Busy, cancel-Agent)."""
	call = frappe.get_doc(
		{
			"doctype": "TBO Call",
			"call_id": f"test-{frappe.generate_hash(length=12)}",
			"direction": direction,
			"status": status,
			"provider_status": provider_status,
			"agent": agent,
			"lead": lead,
			"started_at": started_at or now_datetime(),
			"talk_seconds": 60 if status == "Answered" else 0,
		}
	)
	call.insert(ignore_permissions=True)
	return call.name


def delete_calls_of(agents: list[str] | tuple) -> None:
	"""Delete the TBO Calls these users took."""
	frappe.db.delete("TBO Call", {"agent": ("in", list(agents))})


# ---------- Lead pipeline (docs/lead-pipeline.md) ----------


def enable_lead_pipeline(**values) -> None:
	set_smart_lead_settings(enable_lead_pipeline=1, meeting_reminder_minutes=60, **values)


def disable_lead_pipeline() -> None:
	set_smart_lead_settings(enable_lead_pipeline=0)


def hours_from_now(hours: float):
	"""The datetime `hours` from now (negative: in the past), for meeting times."""
	return add_to_date(now_datetime(), hours=hours)


def make_lead_meeting(lead: str, scheduled_at=None, **fields) -> str:
	"""A TBO Lead Meeting on a lead, inserted as Administrator (an hour from now by default)."""
	meeting = frappe.get_doc(
		{
			"doctype": "TBO Lead Meeting",
			"lead": lead,
			"scheduled_at": scheduled_at or add_to_date(now_datetime(), hours=1),
			"meeting_type": "Online",
			"meeting_link": "https://meet.google.com/abc-defg-hij",
			**fields,
		}
	)
	meeting.insert(ignore_permissions=True)
	return meeting.name


def move_meeting(meeting: str, scheduled_at, **values) -> None:
	"""Put a meeting at another time straight in the database (as if the clock had moved)."""
	frappe.db.set_value("TBO Lead Meeting", meeting, {"scheduled_at": scheduled_at, **values})


def delete_lead_deals(leads: list[str] | tuple) -> None:
	"""Delete the deals made from these leads, with their child rows."""
	deals = frappe.get_all(
		"Opportunity",
		filters={"tbo_lead": ("in", list(leads) or [""])},
		pluck="name",
	)
	if deals:
		for child in ("Opportunity Item", "TBO Stage Change", "Opportunity Lost Reason Detail", "CRM Note"):
			frappe.db.delete(child, {"parenttype": "Opportunity", "parent": ("in", deals)})
		frappe.db.delete("Opportunity", {"name": ("in", deals)})


def set_lead_values(lead: str, **values) -> None:
	"""Write lead fields straight in the database, as the old site's data came in."""
	frappe.db.set_value("Lead", lead, values, update_modified=False)


def delete_lead_meetings(leads: list[str] | tuple) -> None:
	"""Delete the meetings of these leads and commit."""
	if leads:
		meetings = frappe.get_all("TBO Lead Meeting", filters={"lead": ("in", list(leads))}, pluck="name")
		if meetings:
			frappe.db.delete("TBO Lead Meeting Action", {"parent": ("in", meetings)})
			frappe.db.delete("TBO Lead Meeting", {"name": ("in", meetings)})
	frappe.db.commit()  # nosemgrep


def make_gst_template(rate: float = 18, company: str | None = None, is_default: bool = False) -> str:
	"""A Sales Taxes and Charges Template "TBO GST <rate>%" on the net total, for the company; with
	`is_default`, the company's default (what a new lead quotation starts with)."""
	company = company or erpnext.get_default_company()
	abbr = frappe.get_cached_value("Company", company, "abbr")
	name = f"TBO GST {rate:g}% - {abbr}"
	if not frappe.db.exists("Sales Taxes and Charges Template", name):
		frappe.get_doc(
			{
				"doctype": "Sales Taxes and Charges Template",
				"title": f"TBO GST {rate:g}%",
				"company": company,
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": get_vat_account(company),
						"description": f"GST {rate:g}%",
						"rate": rate,
					}
				],
			}
		).insert(ignore_permissions=True)
	frappe.db.set_value("Sales Taxes and Charges Template", name, "is_default", int(is_default))
	return name


def set_item_tax(item_code: str, rate: float = 18, company: str | None = None) -> None:
	"""The Item taxed at `rate`% by an Item Tax Template, which ERPNext adds to a quotation that has
	no taxes (Accounts Settings, switched on here); rate 0 takes the Item's taxes off again."""
	frappe.db.delete("Item Tax", {"parenttype": "Item", "parent": item_code})
	if rate:
		company = company or erpnext.get_default_company()
		title = f"TBO Item GST {rate:g}%"
		template = frappe.db.get_value("Item Tax Template", {"title": title, "company": company}, "name")
		if not template:
			template = (
				frappe.get_doc(
					{
						"doctype": "Item Tax Template",
						"title": title,
						"company": company,
						"taxes": [{"tax_type": get_vat_account(company), "tax_rate": rate}],
					}
				)
				.insert(ignore_permissions=True)
				.name
			)
		item = frappe.get_doc("Item", item_code)
		item.append("taxes", {"item_tax_template": template})
		item.save(ignore_permissions=True)
		frappe.db.set_single_value("Accounts Settings", "add_taxes_from_item_tax_template", 1)
	frappe.clear_document_cache("Item", item_code)


def set_leaf_customer_group() -> None:
	"""Selling Settings' default customer group on a leaf group: a fresh test site's default is
	the "All Customer Groups" group node, which ERPNext refuses for a new Customer."""
	group = frappe.db.get_value("Customer Group", {"is_group": 0}, "name")
	frappe.db.set_single_value("Selling Settings", "customer_group", group)
	# a new Customer takes it from the defaults, which Selling Settings' own save would set
	frappe.db.set_default("customer_group", group)


def quotation_line(
	item_code: str, qty: float = 1, rate: float = 1000, discount: float = 0, description=None
) -> dict:
	"""One line of the quotation builder's payload (save_quotation's `items`)."""
	return {
		"item_code": item_code,
		"qty": qty,
		"price_list_rate": rate,
		"discount_percentage": discount,
		"description": description,
	}


def make_pdf_bytes() -> bytes:
	"""A real one-page PDF, for mocking the print renderer (File parses PDFs on save)."""
	from pypdf import PdfWriter

	writer = PdfWriter()
	writer.add_blank_page(width=200, height=200)
	buffer = io.BytesIO()
	writer.write(buffer)
	return buffer.getvalue()


def pdf_text_positions(page) -> list[tuple]:
	"""The text drawn on a pypdf page, in order: [(text, text matrix)], the matrix's last two
	values being the text's x and y in points from the bottom left."""
	found = []
	page.extract_text(visitor_text=lambda text, _cm, tm, *_rest: text.strip() and found.append((text, tm)))
	return found


def enable_lead_quotations(**values) -> None:
	set_smart_lead_settings(
		enable_lead_pipeline=1,
		enable_lead_quotations=1,
		quotation_validity_days=30,
		quotation_follow_up_days=3,
		quotation_preset_roles="Sales Manager\nSystem Manager",
		**values,
	)


def disable_lead_quotations() -> None:
	set_smart_lead_settings(enable_lead_pipeline=0, enable_lead_quotations=0)


def delete_lead_quotations(leads: list[str] | tuple) -> None:
	"""Cancel and delete the quotations and sales orders of these leads (with the orders' invoices
	and the receipts against either), and commit."""
	if not leads:
		return
	quotations = frappe.get_all("Quotation", filters={"tbo_lead": ("in", list(leads))}, pluck="name")
	if not quotations:
		return
	for order in frappe.get_all(
		"Sales Order Item", filters={"prevdoc_docname": ("in", quotations)}, pluck="parent", distinct=True
	):
		invoices = frappe.get_all(
			"Sales Invoice Item", filters={"sales_order": order}, pluck="parent", distinct=True
		)
		for entry in frappe.get_all(
			"Payment Entry Reference",
			filters={"reference_name": ("in", [order, *invoices]), "parenttype": "Payment Entry"},
			pluck="parent",
			distinct=True,
		):
			cancel_and_delete("Payment Entry", entry)
		for invoice in invoices:
			cancel_and_delete("Sales Invoice", invoice)
		cancel_and_delete("Sales Order", order)
	for name in quotations:
		cancel_and_delete("Quotation", name)
	frappe.db.delete("TBO Quotation Adjustment", {"quotation": ("in", quotations)})
	frappe.db.delete("File", {"attached_to_doctype": "Lead", "attached_to_name": ("in", list(leads))})
	frappe.db.commit()  # nosemgrep


def cancel_and_delete(doctype: str, name: str) -> None:
	"""Delete a document, cancelling it first when it is submitted."""
	doc = frappe.get_doc(doctype, name)
	if doc.docstatus == 1:
		doc.cancel()
	frappe.delete_doc(doctype, name, force=True, ignore_permissions=True)


def make_payment_terms_template(name: str, terms: list[tuple[str, float, int]]) -> str:
	"""A Payment Terms Template of (payment term, share %, days after the document date) rows,
	each term created when missing; replaced when it exists."""
	for term, share, days in terms:
		if not frappe.db.exists("Payment Term", term):
			frappe.get_doc(
				{
					"doctype": "Payment Term",
					"payment_term_name": term,
					"invoice_portion": share,
					"due_date_based_on": "Day(s) after invoice date",
					"credit_days": days,
				}
			).insert(ignore_permissions=True)
	frappe.delete_doc_if_exists("Payment Terms Template", name, force=True)
	frappe.get_doc(
		{
			"doctype": "Payment Terms Template",
			"template_name": name,
			"terms": [
				{
					"payment_term": term,
					"invoice_portion": share,
					"due_date_based_on": "Day(s) after invoice date",
					"credit_days": days,
				}
				for term, share, days in terms
			],
		}
	).insert(ignore_permissions=True)
	return name


def delete_owner_lead_records(owners: list[str] | tuple) -> None:
	"""Delete the proposals, quotations, deals, smart-lead records and leads of these lead owners,
	and commit."""
	leads = frappe.get_all("Lead", filters={"lead_owner": ("in", list(owners))}, pluck="name")
	delete_lead_proposals(leads)
	delete_lead_quotations(leads)
	delete_lead_deals(leads)
	delete_smart_lead_records(owners)


def save_lead_quotation(
	lead: str, item_code: str, rate: float, discount: float = 0, quotation=None, **values
) -> dict:
	"""A lead quotation of one line through the builder (lead_quotation.save_quotation) as the
	session user, `discount` the additional discount %, valid for 20 days; `values` are more of
	the builder's fields (e.g. payment_terms_template). Returns its payload."""
	from tbo_smart.api import lead_quotation

	payload = {
		"valid_till": add_days(nowdate(), 20),
		"items": [quotation_line(item_code, 1, rate)],
		"additional_discount_percentage": discount,
		**values,
	}
	return lead_quotation.save_quotation(lead, json.dumps(payload), quotation)


def make_selling_price_list(name: str, selling: int = 1) -> str:
	"""A Price List in the company currency (selling, or buying only with `selling=0`)."""
	if not frappe.db.exists("Price List", name):
		frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": name,
				"currency": frappe.get_cached_value(
					"Company", erpnext.get_default_company(), "default_currency"
				),
				"selling": selling,
				"buying": 0 if selling else 1,
				"enabled": 1,
			}
		).insert(ignore_permissions=True)
	return name


def set_segment_rates(rows: list[dict] | tuple = ()) -> None:
	"""Replace TBO Smart Settings' segment rate card with `rows` ({segment, price_list,
	max_discount}); no rows clears it."""
	settings = frappe.get_single("TBO Smart Settings")
	settings.set("segment_rates", [dict(row) for row in rows])
	settings.save(ignore_permissions=True)


def get_item_rate(item_code: str, price_list: str) -> float | None:
	"""The item's selling rate on a price list, or None when it has none there."""
	return frappe.db.get_value(
		"Item Price", {"item_code": item_code, "price_list": price_list, "selling": 1}, "price_list_rate"
	)


def make_outgoing_email_account() -> str:
	"""A default outgoing Email Account (no SMTP login; emails are muted in tests), if the site
	has none."""
	name = frappe.db.get_value("Email Account", {"default_outgoing": 1, "enable_outgoing": 1}, "name")
	if name:
		return name
	return (
		frappe.get_doc(
			{
				"doctype": "Email Account",
				"email_account_name": "TBO Smart Test Outbox",
				"email_id": "outbox@tbosmart.test",
				"enable_outgoing": 1,
				"default_outgoing": 1,
				"smtp_server": "localhost",
				"no_smtp_authentication": 1,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def enable_proposals(ai: bool = False, proposal_is_quotation: bool = False, **values) -> None:
	"""Quotations on the lead and Proposals on (with `ai`, AI proposal drafts too), with a daily AI
	limit no test run reaches unless `values` sets one. "The proposal is the quotation" is off
	unless asked (`enable_client_documents` sets it too), so a proposal may go out unpriced."""
	enable_lead_quotations(
		enable_proposals=1,
		enable_proposal_ai=int(ai),
		proposal_validity_days=30,
		proposal_is_quotation=int(proposal_is_quotation),
		# high, so a day of test runs never hits it (test_the_daily_limit sets its own)
		**{"proposal_ai_daily_limit": 100000, **values},
	)


def disable_proposals() -> None:
	"""Proposals and their AI off, and "The proposal is the quotation" back on (the site's default)."""
	set_smart_lead_settings(enable_proposals=0, enable_proposal_ai=0, proposal_is_quotation=1)


def delete_lead_proposals(leads: list[str] | tuple) -> None:
	"""Delete the proposals of these leads with their blocks and image files, and their skipped
	steps, and commit."""
	names = frappe.get_all("TBO Proposal", filters={"lead": ("in", list(leads) or [""])}, pluck="name")
	if names:
		for file in frappe.get_all(
			"File",
			filters={"attached_to_doctype": "TBO Proposal", "attached_to_name": ("in", names)},
			pluck="name",
		):
			frappe.delete_doc("File", file, ignore_permissions=True, force=True)
		frappe.db.delete("TBO Proposal Section", {"parenttype": "TBO Proposal", "parent": ("in", names)})
		frappe.db.delete("TBO Proposal", {"name": ("in", names)})
	frappe.db.delete("TBO Lead Document Step", {"lead": ("in", list(leads) or [""])})
	frappe.db.commit()  # nosemgrep


CLIENT_PROFILE = {
	"website": "https://client.example",
	"industry": "Spice export",
	"size": "120 staff",
	"locations": "Kochi",
	"current_software": "Tally and Excel",
	"key_processes": "Procurement, processing, export",
	"pain_points": "Payroll by hand, GST in Excel",
}


def set_old_erp_mobile_template() -> dict:
	"""The ERPNext + mobile template as the first seed made it (every master section on, in
	order, the questions without branches), as a site has it before the model-proposal layout.
	Returns its earlier values, for `restore_template`."""
	from tbo_smart.lead_pipeline import proposal_templates as seed
	from tbo_smart.lead_pipeline.proposals import MASTER_SECTIONS, QUESTIONS

	doc = frappe.get_doc("TBO Proposal Template", seed.ERP_MOBILE)
	before = {"questions": doc.questions, "sections": [row.as_dict() for row in doc.sections]}
	doc.questions = "\n".join(q for q in QUESTIONS if q != "branches")
	doc.set(
		"sections",
		[
			{"section_type": kind, "enabled": 1, "heading": heading, "guidance": seed.GUIDANCE.get(kind)}
			for kind, heading in MASTER_SECTIONS
		],
	)
	doc.save(ignore_permissions=True)
	return before


def restore_template(name: str, before: dict) -> None:
	"""Put a template's questions and sections back as `set_old_erp_mobile_template` found them."""
	doc = frappe.get_doc("TBO Proposal Template", name)
	doc.questions = before["questions"]
	doc.set(
		"sections",
		[
			{key: row.get(key) for key in ("section_type", "enabled", "heading", "guidance", "body")}
			for row in before["sections"]
		],
	)
	doc.save(ignore_permissions=True)


def make_hub_proposal(
	lead: str,
	acting_user: str,
	template: str | None = None,
	ai_draft: int = 0,
	scoping: dict | None = None,
	tax: str | None = None,
) -> dict:
	"""A proposal for the lead through the hub API (hub_proposals.create_proposal) as `acting_user`,
	with a filled client profile (CLIENT_PROFILE), `scoping` and `tax` (a tax template, "" for none);
	returns the proposal's payload."""
	from tbo_smart.api import hub_proposals

	return hub_proposals.create_proposal(
		lead,
		template,
		ai_draft,
		json.dumps(scoping) if scoping else None,
		None,
		json.dumps(CLIENT_PROFILE),
		taxes_and_charges=tax,
		acting_user=acting_user,
	)["proposal"]


def make_customised_proposal(lead: str, acting_user: str, template: str, days: float = 3.5) -> dict:
	"""A proposal from `template` through the hub API with one customisation ("GST e-invoice in our
	format") of `days` person-days; it is priced from its modules as it is made when the proposal
	service item is set. Returns its payload."""
	scoping = {"customisation": 1, "customisations": [{"item": "GST e-invoice in our format", "days": days}]}
	return make_hub_proposal(lead, acting_user, template, scoping=scoping)


def price_hub_proposal(
	name: str, acting_user: str, item_code: str, rate: float = 100000, discount: float = 0
) -> dict:
	"""Price a proposal with one line through hub_proposals.save_pricing, `discount` the additional
	discount %; returns the proposal's payload."""
	from tbo_smart.api import hub_proposals

	values = {
		"valid_till": add_days(nowdate(), 20),
		"items": [quotation_line(item_code, 1, rate)],
		"additional_discount_percentage": discount,
	}
	return hub_proposals.save_pricing(name, json.dumps(values), acting_user=acting_user)


def send_hub_proposal(name: str, acting_user: str, **kwargs) -> tuple:
	"""hub_proposals.send_proposal with Frappe's email `make` mocked; returns (payload, the mock)."""
	from tbo_smart.api import hub_proposals

	with patch("frappe.core.doctype.communication.email.make") as make:
		result = hub_proposals.send_proposal(name, acting_user=acting_user, **kwargs)
	return result, make


def make_sent_proposal(lead: str, acting_user: str, template: str, item_code: str) -> tuple:
	"""A proposal from `template`, priced with one line of `item_code` and sent (email mocked);
	returns (name, link token)."""
	name = make_hub_proposal(lead, acting_user, template)["name"]
	price_hub_proposal(name, acting_user, item_code)
	send_hub_proposal(name, acting_user)
	return name, proposal_token(name)


def proposal_token(name: str) -> str:
	"""The proposal's link token."""
	return frappe.db.get_value("TBO Proposal", name, "public_token")


def enable_client_documents(
	quotations: bool = True,
	work_orders: bool = True,
	brds: bool = True,
	srs: bool = True,
	plans: bool = True,
	proposal_is_quotation: bool = False,
) -> None:
	"""TBO Smart Settings' switches for the documents after the proposal (docs/client-documents.md).
	By default the chain with its own Quotation step; `proposal_is_quotation` makes the proposal
	the quotation (Proposal → Project Agreement → …)."""
	set_smart_lead_settings(
		enable_quotation_documents=int(quotations),
		enable_work_orders=int(work_orders),
		enable_brds=int(brds),
		enable_srs=int(srs),
		enable_implementation_plans=int(plans),
		proposal_is_quotation=int(proposal_is_quotation),
	)


def disable_client_documents() -> None:
	"""Every client document after the proposal off, and "The proposal is the quotation" back on
	(the site's default)."""
	enable_client_documents(False, False, False, False, False, proposal_is_quotation=True)


def accept_as_client(name: str, designation: str | None = None) -> None:
	"""The client accepts (or, with `designation`, signs) the sent document on its page."""
	from tbo_smart.api import proposal_page

	call_as_guest(
		proposal_page.accept, proposal_token(name), "Asha Menon", "asha@client.example", designation
	)


def make_accepted_proposal(lead: str, acting_user: str, template: str, item_code: str) -> str:
	"""A proposal from `template`, priced with one line of `item_code`, sent (email mocked) and
	accepted by the client; returns its name."""
	name, _token = make_sent_proposal(lead, acting_user, template, item_code)
	accept_as_client(name)
	return name


def make_accepted_quotation_document(lead: str, acting_user: str, template: str, item_code: str) -> dict:
	"""An accepted proposal (`template`, one line of `item_code`), its Quotation document made, sent
	(email mocked) and accepted by the client; returns the quotation document's payload."""
	from tbo_smart.api import hub_proposals

	proposal = make_accepted_proposal(lead, acting_user, template, item_code)
	quote = make_hub_document(proposal, "Quotation", acting_user)["proposal"]["name"]
	send_hub_proposal(quote, acting_user)
	accept_as_client(quote)
	return hub_proposals.get_proposal(quote, acting_user=acting_user)


def make_signed_agreement(lead: str, acting_user: str, template: str, item_code: str) -> str:
	"""The chain up to a signed project agreement: an accepted proposal (`template`, one line of
	`item_code`), its accepted quotation, and the agreement with a start date, sent and signed
	(emails mocked). Returns the agreement's name."""
	from tbo_smart.api import hub_proposals

	quote = make_accepted_quotation_document(lead, acting_user, template, item_code)["name"]
	order = make_hub_document(quote, "Work Order", acting_user)["proposal"]["name"]
	hub_proposals.save_proposal(order, json.dumps({"start_date": nowdate()}), acting_user=acting_user)
	send_hub_proposal(order, acting_user)
	accept_as_client(order, "Director")
	return order


def make_approved_brd(lead: str, acting_user: str, template: str, item_code: str) -> str:
	"""The chain up to an approved BRD (made without the AI from a signed agreement, sent and
	approved; emails mocked). Returns the BRD's name."""
	return make_approved_document(
		make_signed_agreement(lead, acting_user, template, item_code), "BRD", acting_user
	)


def make_approved_document(source: str, document_type: str, acting_user: str) -> str:
	"""The next document from `source` (hub_proposals.create_document), sent and approved by the
	client (emails mocked). Returns its name."""
	name = make_hub_document(source, document_type, acting_user)["proposal"]["name"]
	send_hub_proposal(name, acting_user)
	accept_as_client(name)
	return name


def make_plan_document(lead: str, acting_user: str, template: str, item_code: str) -> dict:
	"""The chain up to an approved SRS (no AI), then a draft implementation plan made from it;
	returns the plan's payload."""
	srs_name = make_approved_document(
		make_approved_brd(lead, acting_user, template, item_code), "SRS", acting_user
	)
	return make_hub_document(srs_name, "Implementation Plan", acting_user)["proposal"]


def srs_answer(requirements: list[tuple[str, str]]) -> MagicMock:
	"""The AI's answer for one SRS module: [(requirement, acceptance criterion)]."""
	return openai_answer(
		{"requirements": [{"requirement": r, "acceptance": a} for r, a in requirements]}, 700, 250
	)


def brd_answer(sections: dict, questions: list | None = None) -> MagicMock:
	"""The AI's BRD answer: {section: text} and the questions [{section, question}] it adds."""
	return openai_answer({"sections": sections, "questions": questions or []}, 900, 400)


def assign_lead_to(lead: str, user: str) -> None:
	"""A Sales User (made if missing) assigned to the lead by an open follow-up: they may write the
	lead without owning it."""
	make_user(user, ["Sales User", "Business Development Executive"])
	make_lead_task(lead, nowdate(), user)


def decline_as_client(name: str, reason: str) -> None:
	"""The client declines (or asks for changes to) the sent document on its page, saying why."""
	from tbo_smart.api import proposal_page

	call_as_guest(proposal_page.decline, proposal_token(name), reason, "Asha Menon", "asha@client.example")


def skip_hub_steps(
	lead: str, steps: list[str], reason: str, acting_user: str, status: str = "Skipped"
) -> dict:
	"""Mark the lead's steps Skipped (or Not used) through hub_proposals.skip_steps; returns the chain."""
	from tbo_smart.api import hub_proposals

	return hub_proposals.skip_steps(lead, json.dumps(steps), reason, status, acting_user=acting_user)


def mark_hub_sent_outside(
	lead: str,
	acting_user: str,
	note: str | None = None,
	content: bytes | None = None,
	document_type: str = "Proposal",
) -> dict:
	"""Mark the lead's proposal sent outside the system through hub_proposals.mark_sent_outside,
	with "Malabar proposal.pdf" (a one-page PDF unless `content`); returns the chain."""
	from tbo_smart.api import hub_proposals

	data = make_pdf_bytes() if content is None else content
	return hub_proposals.mark_sent_outside(
		lead,
		"Malabar proposal.pdf",
		base64.b64encode(data).decode(),
		note,
		document_type,
		acting_user=acting_user,
	)


def mark_hub_accepted(
	lead: str, acting_user: str, note: str = "Accepted by email on 27 Nov", document_type: str = "Proposal"
) -> dict:
	"""Mark the lead's proposal accepted for the client through hub_proposals.mark_accepted;
	returns the chain."""
	from tbo_smart.api import hub_proposals

	return hub_proposals.mark_accepted(lead, note, document_type, acting_user=acting_user)


def make_hub_document_from_lead(lead: str, document_type: str, acting_user: str) -> str:
	"""A step's document made straight from the lead (no accepted document before it) through
	hub_proposals.create_document; returns its name."""
	from tbo_smart.api import hub_proposals

	return hub_proposals.create_document(None, document_type, lead, acting_user=acting_user)["proposal"][
		"name"
	]


def client_page_html(name: str) -> str:
	"""The client's page of a document, as the client sees it."""
	from tbo_smart.lead_pipeline import proposals

	return proposals.render_html(frappe.get_doc("TBO Proposal", name))


def make_hub_document(source: str, document_type: str, acting_user: str) -> dict:
	"""The next client document from `source` through hub_proposals.create_document; returns
	{proposal, warnings}."""
	from tbo_smart.api import hub_proposals

	return hub_proposals.create_document(source, document_type, acting_user=acting_user)


def call_as_guest(fn, *args, **kwargs):
	"""Call `fn` as Guest (the client on the proposal page), then return to the session user."""
	user = frappe.session.user
	frappe.set_user("Guest")
	try:
		return fn(*args, **kwargs)
	finally:
		frappe.set_user(user)


def make_image_bytes(kind: str = "PNG", size: tuple = (4, 4)) -> bytes:
	"""A real image of `kind` (PNG, JPEG, WEBP, GIF) for upload tests."""
	from PIL import Image

	buffer = io.BytesIO()
	Image.new("RGB", size, (58, 116, 141)).save(buffer, format=kind)
	return buffer.getvalue()


def upload_hub_image(name: str, acting_user: str, content: bytes, filename: str = "photo.png") -> dict:
	"""hub_proposals.upload_proposal_image with `content` base64-encoded; returns {file, url}."""
	from tbo_smart.api import hub_proposals

	return hub_proposals.upload_proposal_image(
		name, filename, base64.b64encode(content).decode(), acting_user=acting_user
	)


def make_private_file(content: bytes, filename: str = "private.png", **attached) -> str:
	"""A private File (optionally attached via attached_to_doctype / attached_to_name)."""
	return (
		frappe.get_doc(
			{"doctype": "File", "file_name": filename, "is_private": 1, "content": content, **attached}
		)
		.insert(ignore_permissions=True)
		.name
	)


def make_letter_head(name: str, header_html: str = "", footer_html: str = "", **values) -> str:
	"""A Letter Head (HTML header and footer unless `values` say otherwise), replacing one of
	the same name. With is_default=1 it becomes the site's default."""
	if frappe.db.exists("Letter Head", name):
		frappe.delete_doc("Letter Head", name, force=True)
	values = {
		"source": "HTML",
		"content": header_html,
		"footer_source": "HTML",
		"footer": footer_html,
		**values,
	}
	doc = frappe.get_doc({"doctype": "Letter Head", "letter_head_name": name, **values})
	doc.insert(ignore_permissions=True)
	# Letter Head's before_insert always sets source to Image; put the intended one back
	doc.db_set({"source": values["source"], "content": values["content"]})
	return doc.name


def clear_default_letter_heads() -> None:
	"""No Letter Head is the default, and TBO Smart Settings → Proposal letter head is blank."""
	frappe.db.set_value("Letter Head", {"is_default": 1}, "is_default", 0)
	set_smart_lead_settings(proposal_letter_head=None)


def make_library_image(title: str, sections: str = "Cover", **values) -> str:
	"""A proposal library image (a public PNG) tagged for `sections` (one per line)."""
	url = (
		frappe.get_doc(
			{"doctype": "File", "file_name": f"{title}.png", "is_private": 0, "content": make_image_bytes()}
		)
		.insert(ignore_permissions=True)
		.file_url
	)
	return (
		frappe.get_doc(
			{
				"doctype": "TBO Proposal Image",
				"title": title,
				"image": url,
				"alt_text": f"{title} picture",
				"sections": sections,
				**values,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def page_response(html: str, url: str = "https://client.example/") -> MagicMock:
	"""A requests response streaming `html`, for reading a client's website."""
	response = MagicMock()
	response.__enter__.return_value = response
	response.status_code = 200
	response.is_redirect = False
	response.headers = {"Content-Type": "text/html; charset=utf-8"}
	response.encoding = "utf-8"
	response.iter_content.return_value = [html.encode()]
	return response


@contextlib.contextmanager
def lead_source_required():
	"""Lead.source made mandatory on the site (a Property Setter), as on the live site, for the
	block; removed after."""
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	make_property_setter("Lead", "source", "reqd", 1, "Check")
	frappe.clear_cache(doctype="Lead")
	try:
		yield
	finally:
		frappe.delete_doc("Property Setter", "Lead-source-reqd", force=True, ignore_permissions=True)
		frappe.clear_cache(doctype="Lead")


def set_proposal_values(name: str, **values) -> None:
	"""Write proposal fields straight in the database (e.g. a validity already past)."""
	frappe.db.set_value("TBO Proposal", name, values, update_modified=False)


def make_approved_leave(employee: str, leave_type: str, from_date, to_date=None, half_day: int = 0) -> str:
	"""A submitted, Approved Leave Application (half_day on the first day when asked)."""
	application = frappe.get_doc(
		{
			"doctype": "Leave Application",
			"employee": employee,
			"leave_type": leave_type,
			"from_date": from_date,
			"to_date": to_date or from_date,
			"half_day": half_day,
			"half_day_date": from_date if half_day else None,
			"status": "Approved",
			"posting_date": nowdate(),
		}
	)
	application.insert(ignore_permissions=True)
	application.submit()
	return application.name


def make_role(name: str) -> str:
	"""A desk Role, created when missing."""
	if not frappe.db.exists("Role", name):
		frappe.get_doc({"doctype": "Role", "role_name": name, "desk_access": 1}).insert(
			ignore_permissions=True
		)
	return name


def set_user_enabled(email: str, enabled: bool) -> None:
	frappe.db.set_value("User", email, "enabled", int(enabled))


def delete_smart_lead_records(owners: list[str] | tuple) -> None:
	"""Delete the leads of `owners` with every note, call, task and triage row on them, and
	commit (the digest's marker and its emails commit, so fixtures can outlive the rollback)."""
	leads = frappe.get_all("Lead", filters={"lead_owner": ("in", list(owners))}, pluck="name")
	if leads:
		frappe.db.delete("Comment", {"reference_doctype": "Lead", "reference_name": ("in", leads)})
		frappe.db.delete("Communication", {"reference_doctype": "Lead", "reference_name": ("in", leads)})
		frappe.db.delete("ToDo", {"reference_type": "Lead", "reference_name": ("in", leads)})
		events = frappe.get_all(
			"Event Participants",
			filters={"reference_doctype": "Lead", "reference_docname": ("in", leads)},
			pluck="parent",
		)
		if events:
			frappe.db.delete("Event Participants", {"parent": ("in", events)})
			frappe.db.delete("Event", {"name": ("in", events)})
		frappe.db.delete("TBO Lead Triage Row", {"lead": ("in", leads)})
		frappe.db.delete("TBO Stage Change", {"parenttype": "Lead", "parent": ("in", leads)})
	frappe.db.delete("ToDo", {"allocated_to": ("in", list(owners)), "reference_type": "Lead"})
	frappe.db.delete("Lead", {"lead_owner": ("in", list(owners))})
	frappe.db.delete("TBO Lead Triage", {"name": ("like", "TBO-TRIAGE-%")})
	frappe.db.commit()  # nosemgrep


def delete_lead_pipeline_records(owners: list[str] | tuple) -> None:
	"""Delete the leads of `owners` with their quotations, meetings and deals, and every note,
	call, task and stage change on them (delete_smart_lead_records), and commit."""
	leads = frappe.get_all("Lead", filters={"lead_owner": ("in", list(owners))}, pluck="name")
	delete_lead_quotations(leads)
	delete_lead_meetings(leads)
	delete_lead_deals(leads)
	delete_smart_lead_records(owners)


def get_fixture(name: str) -> dict:
	"""A response fixture from docs/fixtures (the mobile contract's examples)."""
	path = frappe.get_app_path("tbo_smart", "..", "docs", "fixtures", f"{name}.json")
	with open(path) as handle:
		return json.load(handle)


# ---------- Single sign-in with Microsoft ----------


@functools.cache
def get_test_rsa_key(label: str = "signing") -> rsa.RSAPrivateKey:
	"""A 2048-bit RSA private key generated once per test run; `label` gives a different key."""
	return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_microsoft_id_token(
	address: str, key: rsa.RSAPrivateKey | None = None, kid: str = MS_TEST_KEY_ID, **claims
) -> str:
	"""An RS256 ID token shaped like Entra ID v2 for the test tenant and mobile client.

	`address` goes into `email` and `preferred_username`. Signed with the test key unless
	`key` is given, with header `kid`. `claims` override the defaults; a claim set to None is left out. Each call
	gets a fresh `uti`.
	"""
	now = int(time.time())
	payload = {
		"iss": f"{auth.MICROSOFT_LOGIN}/{MS_TEST_TENANT}/v2.0",
		"aud": MS_TEST_CLIENT_ID,
		"tid": MS_TEST_TENANT,
		"sub": frappe.generate_hash(length=20),
		"oid": frappe.generate_hash(length=20),
		"email": address,
		"preferred_username": address,
		"name": address.split("@")[0],
		"iat": now,
		"nbf": now,
		"exp": now + 3600,
		"uti": frappe.generate_hash(length=22),
		"ver": "2.0",
		**claims,
	}
	payload = {name: value for name, value in payload.items() if value is not None}
	return jwt.encode(payload, key or get_test_rsa_key(), algorithm="RS256", headers={"kid": kid})


def mock_microsoft_jwks():
	"""Patch the JWKS download so Microsoft's key set is the test public key.

	Also forgets the shared key set and the key-refresh cooldown. Use as a context manager or
	start()/stop(); the started mock counts the downloads.
	"""
	jwk = json.loads(RSAAlgorithm.to_jwk(get_test_rsa_key().public_key()))
	jwk.update({"kid": MS_TEST_KEY_ID, "use": "sig", "alg": "RS256"})
	frappe.cache.delete_value(auth.jwks_cache_key(MS_TEST_TENANT))
	frappe.cache.delete_value(auth.jwks_refresh_key(MS_TEST_TENANT), make_keys=False)
	return patch.object(jwt.PyJWKClient, "fetch_data", return_value={"keys": [jwk]})


def make_oauth_client(roles: list[str] | tuple = ("Employee",)) -> str:
	"""The test OAuth Client (scopes `all openid`, redirect tbosmart://oauth/callback) with
	exactly `roles` as its Allowed Roles. Returns its name, which is also its client_id."""
	name = frappe.db.get_value("OAuth Client", {"app_name": TEST_OAUTH_CLIENT_APP})
	client = frappe.get_doc("OAuth Client", name) if name else frappe.new_doc("OAuth Client")
	client.update(
		{
			"app_name": TEST_OAUTH_CLIENT_APP,
			"scopes": "all openid",
			"redirect_uris": "tbosmart://oauth/callback",
			"default_redirect_uri": "tbosmart://oauth/callback",
			"skip_authorization": 1,
			"grant_type": "Authorization Code",
			"response_type": "Code",
		}
	)
	client.set("allowed_roles", [{"role": role} for role in roles])
	client.save(ignore_permissions=True)
	return client.name


def enable_microsoft_sso(oauth_client: str) -> None:
	"""Turn single sign-in on for the test tenant, mobile client and `oauth_client`."""
	frappe.db.set_single_value(
		"TBO Smart Settings",
		{
			"enable_microsoft_sso": 1,
			"microsoft_tenant_id": MS_TEST_TENANT,
			"microsoft_mobile_client_id": MS_TEST_CLIENT_ID,
			"oauth_client": oauth_client,
		},
	)


def disable_microsoft_sso() -> None:
	frappe.db.set_single_value("TBO Smart Settings", "enable_microsoft_sso", 0)


def delete_oauth_tokens(oauth_client: str) -> None:
	"""Delete every OAuth Bearer Token of `oauth_client` and commit.

	Frappe's save_bearer_token commits, so tokens outlive the test's rollback."""
	frappe.db.delete("OAuth Bearer Token", {"client": oauth_client})
	# The tokens were committed by Frappe's OAuth validator, so the cleanup must persist too.
	frappe.db.commit()  # nosemgrep


def refresh_oauth_token(refresh_token: str, client_id: str) -> frappe._dict:
	"""Call Frappe's own `get_token` with grant_type=refresh_token, as the app does, and
	return the response body it sets."""
	environ = EnvironBuilder(
		method="POST",
		base_url="https://tbosmart.test",
		path="/api/method/frappe.integrations.oauth2.get_token",
		data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
	).get_environ()
	previous_request = getattr(frappe.local, "request", None)
	previous_response = frappe.local.response
	frappe.local.request = WerkzeugRequest(environ)
	try:
		get_token()
		return frappe._dict(frappe.local.response)
	finally:
		frappe.local.request = previous_request
		frappe.local.response = previous_response


def bearer_token_is_valid(access_token: str) -> bool:
	"""Whether Frappe's OAuth server accepts `access_token` for an `all` scoped Bearer call,
	the check frappe.auth.validate_oauth runs on every request."""
	valid, _request = get_oauth_server().verify_request(
		f"https://tbosmart.test/api/method/frappe.auth.get_logged_user?access_token={access_token}",
		"GET",
		None,
		{},
		["all"],
	)
	return valid


# ---------- The CRM cutover (docs/erpnext-lead-cutover.md) ----------

CUTOVER_TEST_ITEM = "TBO Smart Cutover Service"
# every table of Frappe CRM the cutover reads, emptied around its tests
CRM_TABLES = (
	"CRM Lead",
	"CRM Deal",
	"CRM Organization",
	"FCRM Note",
	"CRM Call Log",
	"CRM Task",
	"CRM Sales Hierarchy",
	"CRM Status Change Log",
	"CRM Products",
	"CRM Contacts",
)


def crm_installed() -> bool:
	"""Whether Frappe CRM is installed here; the cutover tests read its tables and skip without it."""
	return "crm" in frappe.get_installed_apps()


def clear_crm_cutover(owners: list[str] | tuple = ()) -> None:
	"""Empty the CRM's tables and delete what a cutover of the fixture `owners`' records copied,
	and commit (the CRM's inserts commit, so its fixtures outlive the test's rollback). Only in
	tests, on a test site: it empties every CRM table."""
	if not frappe.flags.in_test:
		frappe.throw(_("clear_crm_cutover runs only in tests."))
	for doctype in CRM_TABLES:
		frappe.db.delete(doctype)
	for doctype, field, owner_field in (
		("Lead", "crm_lead_ref", "lead_owner"),
		("Opportunity", "crm_deal_ref", "opportunity_owner"),
	):
		names = frappe.get_all(
			doctype, filters={field: ("is", "set"), owner_field: ("in", list(owners) or [""])}, pluck="name"
		)
		if names:
			frappe.db.delete("TBO Stage Change", {"parenttype": doctype, "parent": ("in", names)})
			frappe.db.delete("Comment", {"reference_doctype": doctype, "reference_name": ("in", names)})
			frappe.db.delete("ToDo", {"reference_type": doctype, "reference_name": ("in", names)})
			frappe.db.delete(doctype, {"name": ("in", names)})
	frappe.db.delete(
		"Comment", {"reference_doctype": "Prospect", "reference_name": ("like", "TBO Cutover %")}
	)
	frappe.db.delete("Event", {"name": ("like", "TBO-CALL-%")})
	frappe.db.delete("Event Participants", {"parent": ("like", "TBO-CALL-%")})
	frappe.db.delete("TBO Sales Hierarchy", {"user": ("in", list(owners))})
	frappe.db.delete("Prospect", {"name": ("like", "TBO Cutover %")})
	frappe.db.delete("Lead", {"lead_owner": ("in", list(owners))})
	frappe.db.delete("Opportunity", {"opportunity_owner": ("in", list(owners))})
	frappe.db.commit()  # nosemgrep


def ensure_crm_lead_status(name: str, kind: str) -> str:
	"""A CRM Lead Status, as the pipeline migration left them on tboindia."""
	if not frappe.db.exists("CRM Lead Status", name):
		frappe.get_doc({"doctype": "CRM Lead Status", "lead_status": name, "type": kind}).insert(
			ignore_permissions=True
		)
	return name


def ensure_quotation_crm_lead_field() -> None:
	"""The `tbo_crm_lead` link tboindia's quotations carried before the cutover (finalize() drops it)."""
	if not frappe.db.exists("Custom Field", {"dt": "Quotation", "fieldname": "tbo_crm_lead"}):
		frappe.get_doc(
			{
				"doctype": "Custom Field",
				"dt": "Quotation",
				"fieldname": "tbo_crm_lead",
				"fieldtype": "Data",
				"label": "CRM Lead",
			}
		).insert(ignore_permissions=True)


def make_crm_records(owner: str, manager: str) -> frappe._dict:
	"""A small Frappe CRM data set with the shapes tboindia has: a lead with a stage history, its
	migration note, a note, a call with its note, an open and a done task and an assignment; a
	won lead with its deal (an organization, a contact, a product, finance fields) and a quotation
	to each; the owner under `manager` in the sales hierarchy. Returns the names."""
	names = frappe._dict()
	for status, kind in (("Contacted", "Ongoing"), ("Proposal Sent", "Ongoing"), ("Closed – Won", "Won")):
		ensure_crm_lead_status(status, kind)
	top = frappe.get_doc({"doctype": "CRM Sales Hierarchy", "user": manager, "is_group": 1}).insert(
		ignore_permissions=True
	)
	frappe.get_doc({"doctype": "CRM Sales Hierarchy", "user": owner, "reports_to": top.name}).insert(
		ignore_permissions=True
	)
	lead = frappe.get_doc(
		{
			"doctype": "CRM Lead",
			"first_name": "Cutover",
			"last_name": "Lead",
			"organization": "Cutover Traders",
			"mobile_no": "9847000901",
			"email": f"cutover.{frappe.generate_hash(length=6)}@example.com",
			"lead_owner": owner,
			"status": "Contacted",
			"lead_score": 41,
			"lead_temperature": "Warm",
		}
	).insert(ignore_permissions=True)
	lead.status = "Proposal Sent"
	lead.save(ignore_permissions=True)
	names.lead = lead.name
	names.migration_note = (
		frappe.get_doc(
			{
				"doctype": "FCRM Note",
				"title": "Migrated from tboindia-old CRM-LEAD-2025-00777",
				"content": "<p><b>Status:</b> Interested</p><p><b>Source:</b> Website</p>",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead.name,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)
	names.note = (
		frappe.get_doc(
			{
				"doctype": "FCRM Note",
				"title": "Wants the stock module",
				"content": "Wants the stock module",
				"reference_doctype": "CRM Lead",
				"reference_docname": lead.name,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)
	call_note = frappe.get_doc(
		{
			"doctype": "FCRM Note",
			"title": "Rang about the demo",
			"content": "Rang about the demo",
			"reference_doctype": "CRM Lead",
			"reference_docname": lead.name,
		}
	).insert(ignore_permissions=True)
	names.call = (
		frappe.get_doc(
			{
				"doctype": "CRM Call Log",
				"id": f"TBO-CALL-{frappe.generate_hash(length=8)}",
				"type": "Outgoing",
				"status": "Completed",
				"telephony_medium": "Manual",
				"from": "+919847000001",
				"to": "+919847000901",
				"caller": owner,
				"start_time": now_datetime(),
				"note": call_note.name,
				"reference_doctype": "CRM Lead",
				"reference_docname": lead.name,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)
	names.open_task = make_crm_task(lead.name, "CRM Lead", owner, "Todo")
	names.done_task = make_crm_task(lead.name, "CRM Lead", owner, "Done")
	won_lead = frappe.get_doc(
		{
			"doctype": "CRM Lead",
			"first_name": "Cutover",
			"last_name": "Winner",
			"organization": "TBO Cutover Winner Co",
			"lead_owner": owner,
			"status": "Closed – Won",
		}
	).insert(ignore_permissions=True)
	names.won_lead = won_lead.name
	names.organization = (
		frappe.get_doc({"doctype": "CRM Organization", "organization_name": "TBO Cutover Winner Co"})
		.insert(ignore_permissions=True)
		.name
	)
	names.organization_note = (
		frappe.get_doc(
			{
				"doctype": "FCRM Note",
				"title": "Head office in Kochi",
				"content": "Head office in Kochi",
				"reference_doctype": "CRM Organization",
				"reference_docname": names.organization,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)
	deal = frappe.get_doc(
		{
			"doctype": "CRM Deal",
			"lead": won_lead.name,
			"organization": names.organization,
			"deal_owner": owner,
			"status": "Won",
			"deal_value": 120000,
			"next_step": "Kick-off",
		}
	).insert(ignore_permissions=True)
	names.deal = deal.name
	# the finance fields the deals carried on tboindia
	create_custom_fields(
		{
			"CRM Deal": [
				{"fieldname": "tbo_stage", "fieldtype": "Data", "label": "Post-sale stage"},
				{
					"fieldname": "tbo_onboarding_complete",
					"fieldtype": "Check",
					"label": "Onboarding complete",
				},
			]
		},
		ignore_validate=True,
	)
	frappe.db.set_value("CRM Deal", deal.name, {"tbo_stage": "Invoiced", "tbo_onboarding_complete": 1})
	names.deal_task = make_crm_task(deal.name, "CRM Deal", owner, "Todo")
	names.lead_quotation = make_cutover_quotation({"quotation_to": "CRM Lead", "party_name": lead.name})
	names.deal_quotation = make_cutover_quotation({"quotation_to": "CRM Deal", "party_name": deal.name})
	frappe.get_doc(
		{
			"doctype": "ToDo",
			"description": "Assigned in the CRM",
			"allocated_to": owner,
			"reference_type": "CRM Lead",
			"reference_name": lead.name,
		}
	).insert(ignore_permissions=True)
	frappe.db.commit()  # nosemgrep
	return names


def make_cutover_quotation(party: dict) -> str:
	"""A draft Quotation made out to a CRM record, as the CRM's quotations were stored. It has its
	own item: ERPNext gives an item a price the first time it is quoted, which would change the
	other tests' list prices."""
	quotation = frappe.get_doc(
		{
			"doctype": "Quotation",
			"quotation_to": "Customer",
			"party_name": make_customer(f"TBO Cutover Client {frappe.generate_hash(length=6)}"),
			"company": erpnext.get_default_company(),
			"transaction_date": nowdate(),
			"valid_till": add_days(nowdate(), 30),
			"items": [{"item_code": make_quotation_item(CUTOVER_TEST_ITEM), "qty": 1, "rate": 5000}],
		}
	).insert(ignore_permissions=True)
	frappe.db.set_value("Quotation", quotation.name, party)
	return quotation.name


def make_crm_task(reference: str, doctype: str, owner: str, status: str) -> str:
	"""A Frappe CRM Task on a CRM record, due tomorrow."""
	return (
		frappe.get_doc(
			{
				"doctype": "CRM Task",
				"title": f"Follow up ({status})",
				"status": status,
				"assigned_to": owner,
				"due_date": add_days(now_datetime(), 1),
				"reference_doctype": doctype,
				"reference_docname": reference,
				"tbo_task_type": "Sales follow-up",
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


# ---------- Finance workflow (docs/crm-finance-workflow.md) ----------


FINANCE_TEST_ITEM = "TBO Smart Finance Service"


def make_finance_item() -> str:
	"""The finance tests' own sales item. ERPNext adds an Item Price the first time an item is
	sold at a rate, so sharing the quotation tests' item would change their list price."""
	return make_quotation_item(FINANCE_TEST_ITEM)


def enable_finance_workflow(**settings) -> None:
	"""Turn the finance workflow Phase 1 on; `settings` sets other TBO Smart Settings fields
	(e.g. finance_crm_access=1, finance_bde_can_see_amounts=0)."""
	frappe.db.set_single_value("TBO Smart Settings", {"enable_finance_workflow": 1, **settings})


def disable_finance_workflow() -> None:
	frappe.db.set_single_value("TBO Smart Settings", "enable_finance_workflow", 0)


def make_finance_deal(owner: str, **fields) -> str:
	"""A deal (Opportunity) owned by `owner` for its own new ERPNext Customer. Returns its name."""
	customer = make_customer(f"TBO Finance {frappe.generate_hash(length=8)}")
	return make_deal(owner, opportunity_from="Customer", party_name=customer, **fields)


def deal_customer(deal: str) -> str | None:
	"""The deal's ERPNext Customer."""
	return customer_of(frappe.get_doc("Opportunity", deal))


def make_deal_quotation(deal: str, rate: float = 1000, qty: float = 1, submit: bool = True, **fields):
	"""A Quotation to the deal's customer linked to the deal (`opportunity`), inserted as the
	session user and submitted unless `submit` is False. Returns the Document."""
	quotation = frappe.get_doc(
		{
			"doctype": "Quotation",
			"quotation_to": "Customer",
			"party_name": deal_customer(deal),
			"opportunity": deal,
			"company": erpnext.get_default_company(),
			"transaction_date": nowdate(),
			"valid_till": add_days(nowdate(), 30),
			"items": [{"item_code": make_finance_item(), "qty": qty, "rate": rate}],
			**fields,
		}
	)
	quotation.insert(ignore_permissions=True)
	if submit:
		quotation.submit()
	return quotation


def make_order_from_quotation(quotation: str, submit: bool = True, keep_deal: bool = True):
	"""A Sales Order mapped from a submitted Quotation by ERPNext's own mapper, delivery in a
	week. `keep_deal=False` clears the deal (`opportunity`) the mapper copies, to exercise the
	hook."""
	from erpnext.selling.doctype.quotation.quotation import make_sales_order

	order = make_sales_order(quotation)
	order.delivery_date = add_days(nowdate(), 7)
	if not keep_deal:
		order.opportunity = None
	order.insert(ignore_permissions=True)
	if submit:
		order.submit()
	return order


def make_manual_order(quotation: str, rate: float = 1000):
	"""An unsaved Sales Order typed by hand that references `quotation` on its item (no
	mapper), for the pending-approval guard and the deal-link hook."""
	source = frappe.get_doc("Quotation", quotation)
	return frappe.get_doc(
		{
			"doctype": "Sales Order",
			"customer": source.party_name
			if source.quotation_to == "Customer"
			else make_customer(f"TBO Manual {frappe.generate_hash(length=8)}"),
			"company": source.company,
			"transaction_date": nowdate(),
			"delivery_date": add_days(nowdate(), 7),
			"items": [
				{
					"item_code": source.items[0].item_code,
					"qty": source.items[0].qty,
					"rate": rate,
					"prevdoc_docname": quotation,
				}
			],
		}
	)


def make_invoice_from_order(order: str, submit: bool = True, keep_deal: bool = True):
	"""A Sales Invoice mapped from a submitted Sales Order. `keep_deal=False` clears the deal
	(`opportunity`) the mapper copies."""
	from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

	invoice = make_sales_invoice(order)
	if not keep_deal:
		invoice.opportunity = None
	invoice.insert(ignore_permissions=True)
	if submit:
		invoice.submit()
	return invoice


def make_receipt(doctype: str, name: str, amount: float | None = None, submit: bool = True):
	"""A customer receipt (Payment Entry) against a Sales Order or Sales Invoice, for `amount`
	or the full outstanding, into the company's default cash account."""
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	entry = get_payment_entry(doctype, name, party_amount=amount)
	entry.reference_no = frappe.generate_hash(length=8)
	entry.reference_date = nowdate()
	entry.insert(ignore_permissions=True)
	if submit:
		entry.submit()
	return entry


def get_versions(doctype: str, name: str) -> list[dict]:
	"""The changed fields of every Version of a document, oldest first: [{field: (old, new)}]."""
	rows = frappe.get_all(
		"Version", filters={"ref_doctype": doctype, "docname": name}, pluck="data", order_by="creation asc"
	)
	changes = []
	for data in rows:
		changed = json.loads(data).get("changed") or []
		changes.append({field: (old, new) for field, old, new in changed})
	return changes


def reset_finance_settings() -> None:
	"""Finance workflow off and its other settings back to their defaults."""
	frappe.db.set_single_value(
		"TBO Smart Settings",
		{
			"enable_finance_workflow": 0,
			"finance_bde_can_see_amounts": 1,
			"finance_crm_access": 0,
			"finance_crm_roles": "Accounts User\nAccounts Manager",
			"enable_finance_receivables": 0,
			"send_client_reminders": 0,
			"weekly_client_reminders": 0,
			"invoicing_company": None,
			"enable_fund_allocation": 0,
			"enable_reconciliation": 0,
			"enable_finance_dashboard": 0,
			"second_approval_amount": 0,
			"partner_company": None,
			"accounts_lead": None,
			"escalation_sales_head": None,
			"escalation_finance_manager": None,
			"management_digest_recipients": None,
		},
	)


def enable_finance_receivables(**settings) -> None:
	"""Turn Phase 1 and Phase 2 (receivables and reminders) on; `settings` sets other fields."""
	enable_finance_workflow(enable_finance_receivables=1, **settings)


def make_deal_invoice(
	deal: str, rate: float = 1000, due_in: int = 0, posted_days_ago: int = 0, submit: bool = True
):
	"""A Sales Invoice to the deal's customer linked to the deal, posted `posted_days_ago`
	days ago and due `due_in` days from today (negative: already overdue). One payment-term
	row, as ERPNext builds it from the due date. Returns the Document."""
	return make_customer_invoice(deal_customer(deal), rate, due_in, posted_days_ago, submit, opportunity=deal)


def make_customer_invoice(
	customer: str,
	rate: float = 1000,
	due_in: int = 0,
	posted_days_ago: int = 0,
	submit: bool = True,
	**fields,
):
	"""A Sales Invoice typed by hand (no Sales Order) to `customer` for one finance item at
	`rate`, posted `posted_days_ago` days ago and due `due_in` days from today (negative: already
	overdue); `fields` add to it (e.g. the deal, `opportunity`). Returns the Document."""
	posting = add_days(nowdate(), -max(posted_days_ago, -due_in if due_in < 0 else 0))
	invoice = frappe.get_doc(
		{
			"doctype": "Sales Invoice",
			"customer": customer,
			**fields,
			"company": erpnext.get_default_company(),
			"set_posting_time": 1,
			"posting_date": posting,
			"due_date": add_days(nowdate(), due_in),
			"items": [{"item_code": make_finance_item(), "qty": 1, "rate": rate}],
		}
	)
	invoice.insert(ignore_permissions=True)
	if submit:
		invoice.submit()
	return invoice


def get_terms(invoice: str) -> list[frappe._dict]:
	"""An invoice's Payment Schedule rows with their reminder markers."""
	return frappe.get_all(
		"Payment Schedule",
		filters={"parent": invoice, "parenttype": "Sales Invoice"},
		fields=["name", "due_date", "outstanding", "tbo_last_reminder", "tbo_last_reminder_on"],
		order_by="idx",
	)


def get_collection_task(invoice: str) -> frappe._dict | None:
	"""The invoice's collection ToDo, if any."""
	name = frappe.db.get_value("ToDo", {"tbo_sales_invoice": invoice, "tbo_task_type": "Collection"})
	return frappe.get_doc("ToDo", name) if name else None


# ---------- Finance workflow Phase 3: allocation and transfers ----------

PARTNER_TEST_COMPANY = "TBO Partner Test Company"


def make_partner_company() -> str:
	"""A second Company (INR, India, standard chart) standing in for TBO India."""
	if not frappe.db.exists("Company", PARTNER_TEST_COMPANY):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": PARTNER_TEST_COMPANY,
				"abbr": "TPTC",
				"default_currency": "INR",
				"country": "India",
				"create_chart_of_accounts_based_on": "Standard Template",
				"chart_of_accounts": "Standard",
			}
		).insert(ignore_permissions=True)
	return PARTNER_TEST_COMPANY


def enable_fund_allocation(**settings) -> None:
	"""Phases 1 and 3 on: the default company invoices, the partner test company gets 50%,
	allocation from today. `settings` overrides any TBO Smart Settings field."""
	values = {
		"enable_fund_allocation": 1,
		"invoicing_company": erpnext.get_default_company(),
		"partner_company": make_partner_company(),
		"allocation_percent": 50,
		"allocation_start_date": nowdate(),
		"default_vat_rate": 15,
		"amount_tolerance": 1,
		"allocation_base_after_bank_charges": 0,
		"finance_crm_access": 1,
	}
	enable_finance_workflow(**{**values, **settings})


def get_vat_account(company: str | None = None) -> str:
	"""A 'TBO VAT' tax account of the company, under its Duties and Taxes group."""
	company = company or erpnext.get_default_company()
	abbr = frappe.get_cached_value("Company", company, "abbr")
	name = f"TBO VAT - {abbr}"
	if not frappe.db.exists("Account", name):
		parent = frappe.db.get_value(
			"Account", {"company": company, "is_group": 1, "account_name": ("like", "%Duties and Taxes%")}
		) or frappe.db.get_value("Account", {"company": company, "is_group": 1, "root_type": "Liability"})
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "TBO VAT",
				"parent_account": parent,
				"company": company,
				"account_type": "Tax",
				"tax_rate": 15,
			}
		).insert(ignore_permissions=True)
	return name


def make_vat_order(deal: str, rate: float, vat: float = 15, submit: bool = True):
	"""A Sales Order for the deal's customer: one line at `rate` plus `vat`% VAT on net total."""
	order = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"customer": deal_customer(deal),
			"opportunity": deal,
			"company": erpnext.get_default_company(),
			"transaction_date": nowdate(),
			"delivery_date": add_days(nowdate(), 30),
			"items": [{"item_code": make_finance_item(), "qty": 1, "rate": rate}],
			"taxes": [
				{
					"charge_type": "On Net Total",
					"account_head": get_vat_account(),
					"description": "VAT",
					"rate": vat,
				}
			],
		}
	)
	order.insert(ignore_permissions=True)
	if submit:
		order.submit()
	return order


def make_invoice_with_advances(order: str):
	"""A submitted Sales Invoice from the order with its advance receipts pulled in."""
	from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

	invoice = make_sales_invoice(order)
	invoice.set_advances()
	invoice.insert(ignore_permissions=True)
	invoice.submit()
	return invoice


def make_internal_payment(company: str, amount: float, payment_type: str = "Pay", party: str | None = None):
	"""A submitted cash Payment Entry of `company`: Pay to a supplier (the sending leg of a
	transfer) or Receive from a customer (India's receipt)."""
	from erpnext.accounts.party import get_party_account

	cash = frappe.get_cached_value("Company", company, "default_cash_account")
	if payment_type == "Pay":
		party_type = "Supplier"
		party = party or make_test_supplier("TBO Partner Supplier")
		paid_from, paid_to = cash, get_party_account(party_type, party, company)
	else:
		party_type = "Customer"
		party = party or make_customer(f"TBO Partner Customer {frappe.generate_hash(length=6)}")
		paid_from, paid_to = get_party_account(party_type, party, company), cash
	entry = frappe.get_doc(
		{
			"doctype": "Payment Entry",
			"payment_type": payment_type,
			"company": company,
			"posting_date": nowdate(),
			"party_type": party_type,
			"party": party,
			"paid_from": paid_from,
			"paid_to": paid_to,
			"paid_amount": amount,
			"received_amount": amount,
			"source_exchange_rate": 1,
			"target_exchange_rate": 1,
			"reference_no": frappe.generate_hash(length=8),
			"reference_date": nowdate(),
		}
	)
	entry.insert(ignore_permissions=True)
	entry.submit()
	return entry


def make_test_supplier(name: str) -> str:
	"""A Supplier in the first leaf supplier group."""
	if not frappe.db.exists("Supplier", name):
		frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": name,
				"supplier_group": frappe.db.get_value("Supplier Group", {"is_group": 0}, "name"),
			}
		).insert(ignore_permissions=True)
	return name


def get_allocation(payment_entry: str, kind: str = "Receipt") -> frappe._dict | None:
	"""The submitted allocation of a receipt (or its reversal) with its lines."""
	name = frappe.db.get_value(
		"TBO Fund Allocation", {"payment_entry": payment_entry, "allocation_type": kind, "docstatus": 1}
	)
	return frappe.get_doc("TBO Fund Allocation", name) if name else None


# ---------- Finance workflow Phase 4: reconciliation ----------


def enable_reconciliation(**settings) -> None:
	"""Phases 1 and 4 on (plus anything in `settings`, e.g. enable_fund_allocation=1)."""
	enable_finance_workflow(enable_reconciliation=1, unmatched_alert_days=3, **settings)


def make_company_bank_account(company: str | None = None) -> str:
	"""A company Bank Account ("TBO Test Bank") on its own Bank-type GL account. Returns its name."""
	company = company or erpnext.get_default_company()
	abbr = frappe.get_cached_value("Company", company, "abbr")
	if not frappe.db.exists("Bank", "TBO Test Bank"):
		frappe.get_doc({"doctype": "Bank", "bank_name": "TBO Test Bank"}).insert(ignore_permissions=True)
	gl = f"TBO Bank - {abbr}"
	if not frappe.db.exists("Account", gl):
		parent = frappe.db.get_value(
			"Account", {"company": company, "is_group": 1, "account_type": "Bank"}
		) or frappe.db.get_value("Account", {"company": company, "is_group": 1, "root_type": "Asset"})
		frappe.get_doc(
			{
				"doctype": "Account",
				"account_name": "TBO Bank",
				"parent_account": parent,
				"company": company,
				"account_type": "Bank",
			}
		).insert(ignore_permissions=True)
	name = frappe.db.get_value("Bank Account", {"account": gl})
	if not name:
		name = (
			frappe.get_doc(
				{
					"doctype": "Bank Account",
					"account_name": f"TBO Main {abbr}",
					"bank": "TBO Test Bank",
					"account": gl,
					"is_company_account": 1,
					"company": company,
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
	return name


def make_bank_line(
	bank_account: str, amount: float, reference: str = "", days_ago: int = 0, submit: bool = True
):
	"""A Bank Transaction (deposit when `amount` > 0, withdrawal when < 0), as Bank Statement
	Import makes it."""
	line = frappe.get_doc(
		{
			"doctype": "Bank Transaction",
			"date": add_days(nowdate(), -days_ago),
			"bank_account": bank_account,
			"company": frappe.db.get_value("Bank Account", bank_account, "company"),
			"deposit": amount if amount > 0 else 0,
			"withdrawal": -amount if amount < 0 else 0,
			"currency": frappe.get_cached_value(
				"Company", frappe.db.get_value("Bank Account", bank_account, "company"), "default_currency"
			),
			"reference_number": reference,
			"description": f"Statement line {reference}",
		}
	)
	line.insert(ignore_permissions=True)
	if submit:
		line.submit()
	return line


def match_bank_line(line: str, payment_entry: str, amount: float) -> None:
	"""Match a bank line to a Payment Entry the way the Bank Reconciliation Tool does."""
	from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import reconcile_vouchers

	reconcile_vouchers(
		line,
		json.dumps([{"payment_doctype": "Payment Entry", "payment_name": payment_entry, "amount": amount}]),
	)


def get_dashboard_cards(window: tuple, user: str | None = None) -> dict:
	"""The Phase 5 finance cards the session user gets on the sales dashboard, as {name: data}.
	`window` is the dashboard's (from_date, to_date); `user` is its user filter (blank: everyone)."""
	from tbo_smart.finance import dashboard

	return {card["name"]: card["data"] for card in dashboard.get_cards(*window, user)}


# ---------- telephony (MyOperator) ----------

TEST_WEBHOOK_SECRET = "tbo-test-webhook-secret-0123456789"
TEST_MYOPERATOR_KEY = "mo-test-x-api-key"
TEST_MYOPERATOR_SECRET = "mo-test-secret-token"
TEST_MYOPERATOR_TOKEN = "mo-test-api-token"
TEST_CALLERDESK_KEY = "cd-test-authcode"
TEST_CALLERDESK_TOKEN = "cd-test-webhook-token-0123456789abcdef"
CALLERDESK_SECRETS = ("callerdesk_api_key", "callerdesk_webhook_token")
TEST_BONVOICE_TOKEN = "bv-test-api-token"
TELEPHONY_SECRETS = (
	"myoperator_api_key",
	"myoperator_secret_token",
	"myoperator_api_token",
	"telephony_webhook_secret",
)


def enable_telephony(agents: list[dict] | tuple = (), **values) -> None:
	"""Telephony on with test MyOperator keys, company C-TEST, IVR IVR-TEST, the webhook
	secret TEST_WEBHOOK_SECRET, the `agents` mapping rows ({user, myoperator_user_id, extension,
	mobile}) and any other settings in `values`."""
	set_smart_lead_settings(
		**{
			"enable_telephony": 1,
			"myoperator_company_id": "C-TEST",
			"myoperator_public_ivr_id": "IVR-TEST",
			"myoperator_caller_id": None,
			"telephony_create_leads": 1,
			"telephony_fallback_owner": None,
			"enable_call_summary": 0,
			"call_summary_min_seconds": 30,
			"transcription_model": "gpt-4o-transcribe",
			"transcription_price_per_minute": 0.006,
			**values,
		}
	)
	for field, value in zip(
		TELEPHONY_SECRETS,
		(TEST_MYOPERATOR_KEY, TEST_MYOPERATOR_SECRET, TEST_MYOPERATOR_TOKEN, TEST_WEBHOOK_SECRET),
		strict=True,
	):
		store_settings_secret(field, value)
	set_telephony_agents(agents)


def disable_telephony() -> None:
	"""Telephony and the AI call summary off, MyOperator chosen, no provider secrets, no people
	mapped."""
	set_smart_lead_settings(
		enable_telephony=0,
		enable_call_summary=0,
		telephony_provider="MyOperator",
		callerdesk_group=None,
		bonvoice_caller_id=None,
		bonvoice_channel_id=None,
	)
	for field in (*TELEPHONY_SECRETS, *CALLERDESK_SECRETS, "bonvoice_api_token"):
		store_settings_secret(field, None)
	set_telephony_agents(())


def enable_callerdesk(agents: list[dict] | tuple = (), **values) -> None:
	"""Telephony on through CallerDesk: the test authcode, deskphone 1200000000, no call group,
	the webhook token TEST_CALLERDESK_TOKEN, the `agents` mapping rows ({user, callerdesk_number,
	mobile}) and any other settings in `values`."""
	enable_telephony(
		agents,
		**{
			"telephony_provider": "CallerDesk",
			"callerdesk_deskphone": "1200000000",
			"callerdesk_group": None,
			**values,
		},
	)
	for field, value in zip(CALLERDESK_SECRETS, (TEST_CALLERDESK_KEY, TEST_CALLERDESK_TOKEN), strict=True):
		store_settings_secret(field, value)


def enable_bonvoice(agents: list[dict] | tuple = (), **values) -> None:
	"""Telephony on through Bonvoice: the token TEST_BONVOICE_TOKEN, caller ID 8000000000 on
	channel 11, the webhook secret TEST_WEBHOOK_SECRET, the `agents` mapping rows ({user,
	mobile}) and any other settings in `values`."""
	enable_telephony(
		agents,
		**{
			"telephony_provider": "Bonvoice",
			"bonvoice_caller_id": "8000000000",
			"bonvoice_channel_id": "11",
			**values,
		},
	)
	store_settings_secret("bonvoice_api_token", TEST_BONVOICE_TOKEN)


def set_telephony_agents(agents: list[dict] | tuple) -> None:
	"""Replace the MyOperator users mapping with `agents` rows."""
	frappe.db.delete("TBO Telephony Agent", {"parenttype": "TBO Smart Settings"})
	for index, row in enumerate(agents, start=1):
		frappe.get_doc(
			{
				"doctype": "TBO Telephony Agent",
				"parent": "TBO Smart Settings",
				"parenttype": "TBO Smart Settings",
				"parentfield": "telephony_agents",
				"idx": index,
				**row,
			}
		).db_insert()
	frappe.clear_document_cache("TBO Smart Settings", "TBO Smart Settings")


def myoperator_event(
	call_id: str,
	number: str = "+919876543210",
	event_type: str = "call.summary",
	direction: str = "incoming",
	status: str = "bridged",
	duration: int = 82,
	agent: dict | None = None,
	recording_filename: str | None = None,
	client_ref_id: str = "",
) -> dict:
	"""A MyOperator Webhooks v2 call event shaped like the documented call.summary sample:
	a customer leg and, with `agent` ({uuid, email, extension, contact}), an answered agent leg."""
	legs = [
		{
			"leg_index": 1,
			"agent": None,
			"type": "customer",
			"result": "connected" if status == "bridged" else "not_answered",
			"phone_number": number,
			"talk_duration": duration if status == "bridged" else None,
		}
	]
	if agent:
		legs.append(
			{
				"leg_index": 2,
				"agent": agent,
				"type": "agent",
				"result": "answered" if status == "bridged" else "not_answered",
				"dial_status": "ANSWER" if status == "bridged" else "NO ANSWER",
				"phone_number": agent.get("contact"),
				"talk_duration": duration if status == "bridged" else None,
			}
		)
	return {
		"company_id": "C-TEST",
		"event_id": f"event-{call_id}-{event_type}",
		"event_type": event_type,
		"event_sequence": 1,
		"event_version": "1",
		"timestamp": "2026-10-19T05:29:28Z",
		"channel": "call",
		"direction": direction,
		"session_id": call_id,
		"system_identifier": "",
		"customer_identifier": number,
		"payload": {
			"id": call_id,
			"direction": direction,
			"customer_number": number,
			"status": status,
			"started_at": "2026-10-19T05:28:04+00:00",
			"ended_at": "2026-10-19T05:29:26+00:00",
			"category": direction,
			"duration": duration,
			"recording_filename": recording_filename or "",
			"ref_id": "",
			"client_ref_id": client_ref_id,
			"legs": legs,
			"billable": True,
			"comments": [],
		},
	}


def post_myoperator_webhook(event: dict, token: str | None = TEST_WEBHOOK_SECRET):
	"""Call the webhook as Guest with `event` as the JSON body and `token` in X-Webhook-Token
	(None: no header), the way MyOperator posts it; then return to the session user."""
	from tbo_smart.api import telephony

	headers = {"X-Webhook-Token": token} if token is not None else {}
	environ = EnvironBuilder(
		method="POST",
		base_url="https://tbosmart.test",
		path="/api/method/tbo_smart.api.telephony.myoperator_webhook",
		data=json.dumps(event),
		content_type="application/json",
		headers=headers,
	).get_environ()
	previous = getattr(frappe.local, "request", None), getattr(frappe.local, "request_ip", None)
	frappe.local.request = WerkzeugRequest(environ)
	frappe.local.request_ip = "127.0.0.1"
	try:
		return call_as_guest(telephony.myoperator_webhook)
	finally:
		frappe.local.request, frappe.local.request_ip = previous


def callerdesk_report(call_sid: str, **fields) -> dict:
	"""A CallerDesk Call Report shaped like the documented sample (type "call_report"): an
	answered incoming call (Direction IVR) from 9876543210 to the virtual number, answered by
	9000000001; CallDuration is the whole call (StartTime to EndTime), TalkDuration the
	conversation. `fields` override any of it."""
	return {
		"type": "call_report",
		"SourceNumber": "9876543210",
		"DestinationNumber": "1200000000",
		"DialWhomNumber": "9000000001",
		"CallDuration": "82",
		"coins": "2",
		"Status": "ANSWER",
		"StartTime": "2026-10-19 10:58:04",
		"EndTime": "2026-10-19 10:59:26",
		"CallSid": call_sid,
		"CallRecordingUrl": "",
		"Direction": "IVR",
		"campid": "",
		"TalkDuration": "74",
		"call_group": "TestGroup",
		"receiver_name": "Test Agent",
		"error_code": "0",
		"LegA_Picked_time": "2026-10-19 10:58:10",
		"LegB_Start_time": "2026-10-19 10:58:11",
		"LegB_Picked_time": "2026-10-19 10:58:20",
		"key_press": "",
		"hangup_cause": "ANSWER(16-customer)",
		"Uniqueid": call_sid,
		**fields,
	}


def callerdesk_time(seconds_ago: int = 0) -> str:
	"""A moment `seconds_ago`, written the way CallerDesk writes times (India time)."""
	moment = datetime.datetime.now(ZoneInfo("Asia/Kolkata")) - datetime.timedelta(seconds=seconds_ago)
	return moment.strftime("%Y-%m-%d %H:%M:%S")


def callerdesk_outgoing_report(call_sid: str, **fields) -> dict:
	"""A CallerDesk Call Report of a click-to-call that has just ended: the telecaller
	9000000001 rang the lead 9876543210 a minute ago and they spoke. `fields` override any of it."""
	return callerdesk_report(
		call_sid,
		**{
			"Direction": "WEBOBD",
			"SourceNumber": "9876543210",
			"DialWhomNumber": "9000000001",
			"StartTime": callerdesk_time(60),
			"EndTime": callerdesk_time(20),
			**fields,
		},
	)


def callerdesk_live(call_sid: str, **fields) -> dict:
	"""A CallerDesk Live Call event shaped like the documented sample (only the fields the
	Live Call table lists: no EndTime, no CallDuration): an outgoing click-to-call (campid
	57305000) whose party has picked up (Status ANSWER); `fields` override any of it."""
	return {
		"SourceNumber": "9000000001",
		"DestinationNumber": "1200000000",
		"DialWhomNumber": "9876543210",
		"Status": "ANSWER",
		"StartTime": "2026-10-19 10:58:04",
		"CallSid": call_sid,
		"Direction": "WEBOBD",
		"campid": "57305000",
		**fields,
	}


def callerdesk_list_row(sid_id: str, **fields) -> dict:
	"""A `call_list_v2` row shaped like the one the first real call returned: an answered
	click-to-call from the telecaller 9000000001 to the customer 9876543210; `fields` override."""
	return {
		"sid_id": sid_id,
		"file": f"https://brecording.callerdesk.test/outgoing/11_2026/14/130445/5533-7042-{sid_id}.wav",
		"caller_num": "09876543210",
		"member_num": "09000000001",
		"startdatetime": "2026-11-14 17:41:55",
		"enddatetime": "2026-11-14 17:43:47",
		"total_duration": "112",
		"talk_duration": "87",
		"ringing_duration": 25,
		"callresult": "Click-to-call",
		"callstatus": "ANSWER",
		**fields,
	}


def callerdesk_list_response(*rows: dict) -> MagicMock:
	"""A fake `call_list_v2` answer ({"result": rows}). Asked for another page it answers the
	same rows, which adds nothing new, so paging stops."""
	return ai_http_response(200, {"result": list(rows)})


def post_callerdesk_webhook(report: dict, token: str | None = TEST_CALLERDESK_TOKEN):
	"""Call the CallerDesk webhook as Guest with `report` as the JSON body and `token` as the
	`token` of its address (None: no token); then return to the session user."""
	from tbo_smart.api import telephony

	environ = EnvironBuilder(
		method="POST",
		base_url="https://tbosmart.test",
		path="/api/method/tbo_smart.api.telephony.callerdesk_webhook",
		query_string={"token": token} if token else None,
		data=json.dumps(report),
		content_type="application/json",
	).get_environ()
	previous = getattr(frappe.local, "request", None), getattr(frappe.local, "request_ip", None)
	frappe.local.request = WerkzeugRequest(environ)
	frappe.local.request_ip = "127.0.0.1"
	try:
		# as Frappe calls it for a JSON body: the address's token is not passed as an argument
		return call_as_guest(telephony.callerdesk_webhook)
	finally:
		frappe.local.request, frappe.local.request_ip = previous


def bonvoice_hangup(**fields) -> dict:
	"""A Bonvoice Call Hangup (JSON) shaped like the documented one: the caller's leg (A) of an
	answered incoming call from 9876543210, answered by the agent 9000000001, 82 seconds long
	(times in India time). AccountID carries the API token, as Bonvoice sends it. `fields`
	override any of it."""
	return {
		"SourceNumber": "9876543210",
		"DestinationNumber": "9000000001",
		"DisplayNumber": "4800000000",
		"StartTime": "2026-12-02 10:58:04",
		"EndTime": "2026-12-02 10:59:26",
		"DataSource": "Bonvoice",
		"callType": "2",
		"AccountID": TEST_BONVOICE_TOKEN,
		"callID": "BV-IN-1",
		"Direction": "Inbound",
		"Leg": "A",
		"Status": "ANSWERED",
		"AgentStatus": "",
		"ResourceURL": "",
		"DTMF": "",
		"eventID": "",
		"callBackParentID": None,
		"callBackParams": {},
		**fields,
	}


def bonvoice_outgoing_hangup(event_id: str, **fields) -> dict:
	"""The lead's leg (B) of a Bonvoice click-to-call `event_id`, answered by the lead 9876543210
	after the telecaller 9000000001, shaped as the first real ones (2026-12-04): the lead in
	SourceNumber, the telecaller in DestinationNumber, their answer in AgentStatus. `fields`
	override any of it."""
	return bonvoice_hangup(
		**{
			"SourceNumber": "9876543210",
			"DestinationNumber": "9000000001",
			"DisplayNumber": "8000000000",
			"AgentStatus": "ANSWERED",
			"callID": f"{event_id}-B",
			"Direction": "OutBound",
			"Leg": "B",
			"eventID": event_id,
			**fields,
		}
	)


def bonvoice_notification(**fields) -> dict:
	"""A Bonvoice Call Notification (no EndTime, no ResourceURL): an incoming call from
	9876543210 starting to ring the agent 9000000001 (callType 0). `fields` override any of it."""
	event = bonvoice_hangup(**{"callType": "0", **fields})
	for field in ("EndTime", "ResourceURL", "DTMF"):
		event.pop(field, None)
	return event


def post_bonvoice_webhook(event: dict, token: str | None = TEST_WEBHOOK_SECRET):
	"""Call the Bonvoice webhook as Guest with `event` as the JSON body and `token` in
	X-Webhook-Token (None: no header); then return to the session user."""
	from tbo_smart.api import telephony

	headers = {"X-Webhook-Token": token} if token is not None else {}
	environ = EnvironBuilder(
		method="POST",
		base_url="https://tbosmart.test",
		path="/api/method/tbo_smart.api.telephony.bonvoice_webhook",
		data=json.dumps(event),
		content_type="application/json",
		headers=headers,
	).get_environ()
	previous = getattr(frappe.local, "request", None), getattr(frappe.local, "request_ip", None)
	frappe.local.request = WerkzeugRequest(environ)
	frappe.local.request_ip = "127.0.0.1"
	try:
		return call_as_guest(telephony.bonvoice_webhook)
	finally:
		frappe.local.request, frappe.local.request_ip = previous


def myoperator_response(status: int = 200, body: dict | None = None, content: bytes = b"") -> MagicMock:
	"""A fake requests.Response from MyOperator: JSON `body` (default the OBD API's success),
	or `content` for a recording download."""
	response = ai_http_response(
		status,
		body
		if body is not None
		else {
			"details": "Request accepted successfully",
			"status": "success",
			"code": "200",
			"unique_id": "REQ-1",
		},
	)
	response.iter_content.return_value = [content] if content else []
	response.__enter__.return_value = response
	response.raise_for_status.side_effect = None if status < 400 else requests.HTTPError(str(status))
	return response


def delete_telephony_records(numbers: list[str] | tuple = ()) -> None:
	"""Every TBO Call (with its recording Files), and the leads, call Events and tasks of
	`numbers` that tests created."""
	for name in frappe.get_all("TBO Call", pluck="name"):
		for file in frappe.get_all(
			"File", filters={"attached_to_doctype": "TBO Call", "attached_to_name": name}, pluck="name"
		):
			frappe.delete_doc("File", file, ignore_permissions=True, force=True)
	frappe.db.delete("TBO Call")
	for number in numbers:
		for lead in frappe.get_all("Lead", filters={"mobile_no": ("like", f"%{number[-10:]}")}, pluck="name"):
			frappe.db.delete("ToDo", {"reference_type": "Lead", "reference_name": lead})
			frappe.db.delete("Comment", {"reference_doctype": "Lead", "reference_name": lead})
			events = frappe.get_all(
				"Event Participants",
				filters={"reference_doctype": "Lead", "reference_docname": lead},
				pluck="parent",
			)
			for event in events:
				frappe.delete_doc("Event", event, ignore_permissions=True, force=True)
			frappe.delete_doc("Lead", lead, ignore_permissions=True, force=True)


def clear_dial_locks(users: list[str] | tuple) -> None:
	"""Forget the users' click-to-call cool-down."""
	from tbo_smart.telephony.calls import DIAL_LOCK_KEY

	frappe.cache.delete_value(
		[frappe.cache.make_key(DIAL_LOCK_KEY.format(user)) for user in users], make_keys=False
	)


def transcription_answer(text: str) -> MagicMock:
	"""An OpenAI /audio/transcriptions 200 with `text`."""
	return ai_http_response(200, {"text": text, "usage": {"input_tokens": 900, "output_tokens": 120}})


def make_management_user(email: str, roles: list[str] | tuple = ()) -> str:
	"""A user with the TBO Management role (created if missing) and `roles`, for the Business
	overview's gate."""
	from tbo_smart.lead_pipeline.setup import ensure_management_role

	ensure_management_role()
	return make_user(email, ["TBO Management", *roles])


# ---------- Daily call batches (docs/call-batches.md) ----------


def make_batch_department(
	name: str,
	members: list[str] | tuple,
	heads: list[str] | tuple = (),
	slots: list[dict] | None = None,
	viewers: list[str] | tuple = (),
	**rules,
) -> str:
	"""A lead department that hands out call batches to `members`, planned by `heads` and watched
	by `viewers` (Assign leads, read-only). `slots` are call_slots rows
	(default: one all-day slot "Day" of 50, so a test passes at any hour; auto-assign at 11:00); `rules` are the
	department's call-batch fields (daily_call_cap, pull_unassigned, overdue_block_limit, ...)."""
	slots = slots or [{"label": "Day", "start_time": "00:00:00", "end_time": "23:59:00", "size": 50}]
	# a new document's Time fields get the time of day it is made, not their default
	rules.setdefault("auto_assign_at", "11:00:00")
	doc = frappe.get_doc(
		{
			"doctype": "TBO Lead Department",
			"department_name": name,
			"lead_type": "ERP / Software",
			"is_active": 1,
			"call_batches_enabled": 1,
			"heads": [{"user": user} for user in heads],
			"viewers": [{"user": user} for user in viewers],
			"members": [{"user": user} for user in members],
			"call_slots": slots,
			**rules,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def random_mobile() -> str:
	"""A 10-digit mobile number no other test lead is likely to have: Today's calls leaves out a
	lead sharing a number with an older one."""
	return f"6{random.randint(10**8, 10**9 - 1)}"


def make_callable_lead(owner: str | None, first_name: str, department: str, **fields) -> str:
	"""An open lead of `department` with a phone number of its own (`random_mobile`), owned by
	`owner` (None: unassigned, put in the department afterwards because a department with people
	refuses an outside owner, and so is its `tbo_product`: a product needs its department, which an
	unassigned lead lacks at insert)."""
	mobile = fields.pop("mobile_no", None) or random_mobile()
	if owner:
		return make_lead(owner, first_name, tbo_department=department, mobile_no=mobile, **fields)
	product = fields.pop("tbo_product", None)
	lead = make_lead("Administrator", first_name, mobile_no=mobile, **fields)
	frappe.db.set_value(
		"Lead",
		lead,
		{"tbo_department": department, "tbo_product": product, "lead_owner": None},
		update_modified=False,
	)
	return lead


def make_call_batch(
	user: str,
	department: str,
	leads: list[str],
	slot: str = "Day",
	days_ago: int = 0,
	status: str = "Active",
	ends_in_hours: float = 3,
	outcomes: dict | None = None,
) -> str:
	"""A TBO Call Batch of `user` holding `leads` (outcomes: {lead: outcome} for those already
	called), `days_ago` days back, running from an hour ago to `ends_in_hours` from now."""
	now = add_days(now_datetime(), -days_ago)
	outcomes = outcomes or {}
	return (
		frappe.get_doc(
			{
				"doctype": "TBO Call Batch",
				"user": user,
				"department": department,
				"batch_date": getdate(now),
				"slot": slot,
				"starts_at": add_to_date(now, hours=-1),
				"ends_at": add_to_date(now, hours=ends_in_hours),
				"status": status,
				"items": [
					{
						"lead": lead,
						"priority": 3,
						"priority_reason": "Never called",
						"outcome": outcomes.get(lead),
						"called_at": now if outcomes.get(lead) else None,
					}
					for lead in leads
				],
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def delete_call_batches(users: list[str] | tuple) -> None:
	"""Delete the call batches of `users` and commit."""
	for name in frappe.get_all("TBO Call Batch", filters={"user": ("in", list(users))}, pluck="name"):
		frappe.delete_doc("TBO Call Batch", name, force=True, ignore_permissions=True)
	frappe.db.commit()  # nosemgrep


def delete_bd_focus(users: list[str] | tuple) -> None:
	"""Delete the calling-for choices (TBO BD Focus) of `users` and commit."""
	frappe.db.delete("TBO BD Focus", {"user": ("in", list(users))})
	frappe.db.commit()  # nosemgrep


def get_batch_items(batch: str) -> list:
	"""The items of a call batch, in list order."""
	return frappe.get_doc("TBO Call Batch", batch).items


def enable_prospecting(**values) -> None:
	"""Find prospects on with OpenStreetMap only, a USD 20 cap and runs of up to 100 businesses,
	plus any `values` (settings fields)."""
	set_smart_lead_settings(
		**{
			"enable_prospecting": 1,
			"prospect_osm_enabled": 1,
			"prospect_dataforseo_enabled": 0,
			"prospect_serper_enabled": 0,
			"prospect_monthly_cap": 20,
			"prospect_max_results": 100,
			"prospect_default_department": None,
			**values,
		}
	)


def disable_prospecting() -> None:
	"""Find prospects off, the default department cleared."""
	set_smart_lead_settings(enable_prospecting=0, prospect_default_department=None)


def make_prospect_place(name: str = "Idukki") -> dict:
	"""A district as `geo.locate` returns it: a one-degree box around 9.8N 77E."""
	return {
		"name": name,
		"relation": 1819274,
		"south": 9.3,
		"north": 10.3,
		"west": 76.5,
		"east": 77.5,
		"lat": 9.8,
		"lng": 77.0,
	}


def make_prospect_business(name: str = "Prospect Test Resort", **fields) -> dict:
	"""A business as a provider returns it, inside `make_prospect_place`, with a phone and a place id."""
	return {
		"name": name,
		"phone": "+91 98470 12345",
		"website": "",
		"address": "Munnar Road",
		"city": "Munnar",
		"latitude": 9.8,
		"longitude": 77.0,
		"ref": f"gplace:{name.replace(' ', '-')}",
		"maps_url": "https://www.google.com/maps?cid=1",
		"category": "resort",
		**fields,
	}


def make_prospect_run(values: dict | None = None, **fields) -> str:
	"""A TBO Prospect Run in the Estimated state (Idukki, Resorts, OpenStreetMap) inserted as
	Administrator; `fields` override the run's fields."""
	run = frappe.get_doc(
		{
			"doctype": "TBO Prospect Run",
			"industry": "Resorts",
			"state": "Kerala",
			"districts": "Idukki",
			"provider": "OpenStreetMap",
			"max_results": 10,
			"require_phone": 1,
			"status": "Estimated",
			**(values or {}),
			**fields,
		}
	)
	run.insert(ignore_permissions=True)
	return run.name


def delete_prospect_runs() -> None:
	"""Delete every TBO Prospect Run and the leads they created, then commit."""
	delete_leads_matching(tbo_prospect_run=("is", "set"))
	for name in frappe.get_all("TBO Prospect Run", pluck="name"):
		frappe.delete_doc("TBO Prospect Run", name, force=True, ignore_permissions=True)
	frappe.db.commit()  # nosemgrep


def make_industry(name: str) -> str:
	"""The Industry Type `name`, if the site does not have it yet."""
	if not frappe.db.exists("Industry Type", name):
		frappe.get_doc({"doctype": "Industry Type", "industry": name}).insert(ignore_permissions=True)
	return name


def make_prospect_category(industry: str, **fields) -> None:
	"""A row of TBO Smart Settings' "Industry to provider categories" for `industry`; `fields`
	are osm_tags, dataforseo_category, search_phrase."""
	frappe.get_doc(
		{
			"doctype": "TBO Prospect Category",
			"parent": "TBO Smart Settings",
			"parenttype": "TBO Smart Settings",
			"parentfield": "prospect_categories",
			"industry": industry,
			**fields,
		}
	).insert(ignore_permissions=True)


# ---------- Outreach (docs/prospecting.md §10 and §11) ----------


def enable_outreach(**values) -> None:
	"""Outreach on with 30 emails per user a day, drafts of up to 50 leads per request and a send
	window of the whole day, plus any `values` (settings fields)."""
	set_smart_lead_settings(
		**{
			"enable_outreach": 1,
			"outreach_daily_cap": 30,
			"outreach_max_batch": 50,
			"outreach_window_start": "00:00:00",
			"outreach_window_end": "23:59:59",
			**values,
		}
	)


def disable_outreach() -> None:
	"""Outreach off, its numbers back to their defaults."""
	set_smart_lead_settings(
		enable_outreach=0,
		outreach_daily_cap=30,
		outreach_max_batch=50,
		outreach_window_start="09:30:00",
		outreach_window_end="18:00:00",
	)


def make_prospect_lead(owner: str | None, first_name: str = "Palm Resort", **fields) -> str:
	"""A lead Find prospects created (a source reference and its website findings: bookings by
	phone only, on a site last updated in 2019), with an email and a mobile number."""
	lead = make_lead(
		owner,
		first_name,
		company_name=first_name,
		email_id=f"{first_name.lower().replace(' ', '.')}@prospect.test",
		mobile_no="9847012345",
		tbo_source_ref=f"gplace:{first_name.replace(' ', '-')}",
		**fields,
	)
	profile = {
		"prospect": {
			"signals": {
				"has_website": True,
				"online_booking": False,
				"whatsapp": False,
				"last_updated_year": 2019,
				"email": "private@prospect.test",
			},
			"why_call": "Takes bookings by phone only.",
			"read_on": "2026-10-30 10:00:00",
		}
	}
	frappe.db.set_value("Lead", lead, "tbo_web_profile", json.dumps(profile), update_modified=False)
	return lead


def make_outreach_message(lead: str, channel: str = "Email", owner: str | None = None, **fields) -> str:
	"""A TBO Outreach Message for `lead` (a Draft unless `fields` say otherwise), created as `owner`."""
	previous = frappe.session.user
	if owner:
		frappe.set_user(owner)  # the message is theirs - nosemgrep
	try:
		doc = frappe.get_doc(
			{
				"doctype": "TBO Outreach Message",
				"lead": lead,
				"channel": channel,
				"subject": "Hello from TBO" if channel == "Email" else None,
				"body": "Hi, we help resorts take bookings online.",
				"recipient": frappe.db.get_value(
					"Lead", lead, "email_id" if channel == "Email" else "mobile_no"
				),
				**fields,
			}
		)
		doc.insert(ignore_permissions=True)
	finally:
		frappe.set_user(previous)  # nosemgrep
	return doc.name


def delete_outreach_messages() -> None:
	"""Delete every TBO Outreach Message and commit."""
	frappe.db.delete("TBO Outreach Message")
	frappe.db.commit()  # nosemgrep


def make_incoming_reply(lead: str, text: str, sender: str = "client@prospect.test", sent_on=None):
	"""A received email on `lead` from `sender` (someone outside the team), as a normal reply makes it.
	The job that sorts it is not queued: tests call `replies.process_reply` themselves."""
	with patch("frappe.enqueue"):
		return _insert_reply(lead, text, sender, sent_on)


def _insert_reply(lead: str, text: str, sender: str, sent_on):
	return frappe.get_doc(
		{
			"doctype": "Communication",
			"communication_type": "Communication",
			"communication_medium": "Email",
			"sent_or_received": "Received",
			"sender": sender,
			"recipients": "outbox@tbosmart.test",
			"subject": "Re: Hello from TBO",
			"content": text,
			"reference_doctype": "Lead",
			"reference_name": lead,
			"communication_date": sent_on or frappe.utils.now_datetime(),
		}
	).insert(ignore_permissions=True)


# ---------- WhatsApp through TBO Chat (docs/whatsapp-outreach.md) ----------


def make_queued_whatsapp(lead: str, owner: str, **fields) -> str:
	"""An Approved WhatsApp outreach message for `lead` that waits for TBO Chat (as after approving
	with the hub's inbox set), approved by `owner` a minute ago."""
	return make_outreach_message(
		lead,
		"WhatsApp",
		owner=owner,
		status="Approved",
		approved_by=owner,
		approved_on=frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-1),
		via_chat=1,
		chat_status="Queued",
		recipient=frappe.db.get_value("Lead", lead, "mobile_no"),
		**fields,
	)


def receive_chat(phone: str, text: str, **fields) -> dict:
	"""A WhatsApp message from `phone` arriving through the hub (`whatsapp.receive`), without
	queueing the reply sorter: tests call `replies.process_reply` on `result["communication"]`."""
	from tbo_smart.outreach import whatsapp

	with patch("frappe.enqueue"):
		return whatsapp.receive(phone, text, **fields)


def delete_chat_communications() -> None:
	"""Remove the WhatsApp (medium Chat) Communications the tests filed on leads."""
	for name in frappe.get_all("Communication", filters={"communication_medium": "Chat"}, pluck="name"):
		frappe.delete_doc("Communication", name, force=True, ignore_permissions=True)


# ---------- Sales commission (docs/commission.md) ----------


def delete_commission_records() -> None:
	"""Delete every commission statement, project set-up and plan with their child rows, and
	commit."""
	for doctype in (
		"TBO Commission Statement",
		"TBO Commission Statement Line",
		"TBO Commission Statement Slab",
		"TBO Commission Statement Payment",
		"TBO Project Commission",
		"TBO Project Commission Earner",
		"TBO Commission Plan",
		"TBO Commission Slab",
	):
		frappe.db.delete(doctype)
	frappe.db.commit()  # nosemgrep


def make_project(name: str) -> str:
	"""The name (PROJ-0001 style) of an ERPNext Project whose project_name is `name`, created when
	missing, for invoices and orders to carry."""
	found = frappe.db.get_value("Project", {"project_name": name})
	if found:
		return found
	return frappe.get_doc({"doctype": "Project", "project_name": name}).insert(ignore_permissions=True).name


def make_commission_plan(name: str, slabs: list[tuple], **fields) -> str:
	"""A TBO Commission Plan whose slabs are (from, to or None, rate %) rows; `fields` are plan
	fields (basis, monthly_target, above_target_rate, department, lead_type, project_type, user)."""
	doc = frappe.get_doc(
		{
			"doctype": "TBO Commission Plan",
			"plan_name": name,
			"slabs": [{"from_amount": a, "to_amount": b, "rate": r} for a, b, r in slabs],
			**fields,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def make_project_commission(project: str, earners: list[tuple] = (), **fields) -> str:
	"""A TBO Project Commission for `project` with (user, share %) earners; `fields` are its other
	fields (plan, use_override, override_target, override_slabs, ...)."""
	doc = frappe.get_doc(
		{
			"doctype": "TBO Project Commission",
			"project": project,
			"earners": [{"user": user, "share_percent": share} for user, share in earners],
			**fields,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc.name


def make_commission_receipt(
	owner: str, amount: float, project: str | None = None, department: str | None = None
):
	"""A lead owned by `owner` with a deal and a submitted Sales Order of `amount` (naming
	`project`), and a customer receipt for all of it. Returns (lead, receipt Payment Entry)."""
	fields = {"tbo_department": department} if department else {}
	lead = make_lead(owner, f"Commission {frappe.generate_hash(length=6)}", **fields)
	return lead, make_lead_receipt(lead, amount, project, deal_owner=owner)


def make_lead_receipt(
	lead: str, amount: float, project: str | None = None, deal_owner: str = "Administrator"
):
	"""A deal for the existing `lead` with a submitted Sales Order of `amount` (naming `project`)
	and a customer receipt for all of it: the receipt Payment Entry."""
	customer = make_customer(f"TBO Commission {frappe.generate_hash(length=8)}")
	deal = make_deal(deal_owner, opportunity_from="Customer", party_name=customer, tbo_lead=lead)
	order = make_vat_order(deal, amount, vat=0)
	if project:
		frappe.db.set_value("Sales Order", order.name, "project", project, update_modified=False)
	return make_receipt("Sales Order", order.name, amount)


# ---------- Lead Bank (docs/lead-bank.md) ----------

LEAD_BANK_EMAIL_DOMAIN = "leadbank.test"


def make_system_user(email: str, roles: list[str] | tuple = ()) -> str:
	"""A System User with `roles` (maybe none), like a hub agent synced to the ERP site: unlike
	`make_user`, whose user is a Website User while its roles give no desk access."""
	make_user(email, roles)
	frappe.db.set_value("User", email, "user_type", "System User")
	return email


def make_lead_bank_photos(count: int = 1) -> list[dict]:
	"""`count` small JPEG photos in the shape the Lead Bank takes them: [{filename, content}]."""
	return [{"filename": f"board-{n}.jpg", "content": make_image_base64("JPEG")} for n in range(count)]


def make_lead_bank_form(**fields) -> dict:
	"""The Lead Bank form of a shop with a fresh phone and email (so a duplicate check never
	matches an earlier test); `fields` replace or add to it."""
	token = frappe.generate_hash(length=8)
	phone = make_test_mobile()
	return {
		"company_name": f"Lead Bank Shop {token}",
		"contact_name": "Ravi Kumar",
		"mobile_no": f"+91{phone}",
		"email_id": f"shop-{token}@{LEAD_BANK_EMAIL_DOMAIN}",
		"business_type": "Hotels & Restaurants",
		"address": "MG Road, Kottayam",
		**fields,
	}


def make_collected_lead(collector: str, region: str = "India", owner: str | None = None, **fields) -> str:
	"""A Lead the Lead Bank would have made for `collector` in `region`, owned by `owner` (nobody
	by default), inserted as Administrator; `fields` are Lead fields (tbo_stage, ...)."""
	token = frappe.generate_hash(length=8)
	lead = make_lead(
		owner,
		f"Collected {token}",
		email_id=f"collected-{token}@{LEAD_BANK_EMAIL_DOMAIN}",
		tbo_collected_by=collector,
		tbo_collected_region=region,
		tbo_collected_on=now_datetime(),
		**fields,
	)
	# Frappe gives a lead without an owner to whoever inserts it
	frappe.db.set_value("Lead", lead, "lead_owner", owner, update_modified=False)
	return lead


def set_lead_stage_directly(lead: str, stage: str) -> None:
	"""Write a lead's stage without the pipeline's hooks (no deal, no stage log), for tests that
	only need the lead to be at a stage."""
	frappe.db.set_value("Lead", lead, "tbo_stage", stage, update_modified=False)


def set_referral_settings(**values) -> None:
	"""Set TBO Smart Settings fields of the referral (referral_rate_india, referral_cap,
	lead_bank_department_uae, ...)."""
	for field, value in values.items():
		frappe.db.set_single_value("TBO Smart Settings", field, value)


def reset_referral_settings(department: str | None = None) -> None:
	"""The Lead Bank defaults (India 2%, UAE and KSA 3%, a cap of 25,000); India's leads go to
	`department` and the others to none."""
	set_referral_settings(
		referral_rate_india=2,
		referral_rate_uae=3,
		referral_rate_ksa=3,
		referral_cap=25000,
		lead_bank_department_india=department,
		lead_bank_department_uae=None,
		lead_bank_department_ksa=None,
	)


def delete_lead_bank_records() -> None:
	"""Delete the leads the Lead Bank tests made (by their email domain) with their deals, the
	notifications they sent and every commission record, and commit."""
	leads = frappe.get_all(
		"Lead", filters={"email_id": ("like", f"%@{LEAD_BANK_EMAIL_DOMAIN}")}, pluck="name"
	)
	# a deleted lead's name is used again, so its deals must go or its receipts follow the name
	delete_lead_deals(leads)
	delete_leads_matching(email_id=("like", f"%@{LEAD_BANK_EMAIL_DOMAIN}"))
	frappe.db.delete("Notification Log", {"subject": ("like", "A Lead Bank lead%")})
	delete_commission_records()


# ---------- The hub's lead mirror (docs/hub-leads-api.md §2.32) ----------


def commit_lead_changes() -> None:
	"""Commit, which is when the change feed writes its rows (Frappe runs after-commit callbacks
	only on a real commit)."""
	frappe.db.commit()  # nosemgrep


def reset_lead_changes() -> None:
	"""Commit what is pending, then empty the change feed and commit, so a test starts from none."""
	commit_lead_changes()
	frappe.db.delete("TBO Lead Change")
	commit_lead_changes()


def get_lead_change_types(lead: str) -> list[str]:
	"""The change types logged for `lead`, oldest first."""
	return frappe.get_all("TBO Lead Change", filters={"lead": lead}, pluck="change_type", order_by="at asc")


def lead_visible_in_scope(scope: dict, entry: dict) -> bool:
	"""The hub's rule for showing a `get_leads_bulk` entry to a person with their
	`get_mirror_scopes` scope: everything, or the owner or an assignee in their team, or the
	lead's department among those they head."""
	team = set(scope["team"])
	return bool(
		scope["all"]
		or entry["owner"] in team
		or team & set(entry["assignees"])
		or (entry["department"] and entry["department"] in scope["departments"])
	)


def make_designation(name: str = "TBO Smart Hub Analyst") -> str:
	if not frappe.db.exists("Designation", name):
		frappe.get_doc({"doctype": "Designation", "designation_name": name}).insert(ignore_permissions=True)
	return name


def make_job_offer(applicant_email: str, submit: bool = True) -> tuple[str, str]:
	"""A Job Applicant and a Job Offer made to them (submitted unless `submit` is False):
	(applicant, offer). Made as Administrator: on HRMS 15 only HR User may, and accepting the offer
	saves the applicant as the session's user."""
	caller = frappe.session.user
	frappe.set_user("Administrator")
	applicant = frappe.db.get_value("Job Applicant", {"email_id": applicant_email})
	if not applicant:
		applicant = (
			frappe.get_doc(
				{
					"doctype": "Job Applicant",
					"applicant_name": applicant_email.split("@")[0],
					"email_id": applicant_email,
					"status": "Open",
				}
			)
			.insert(ignore_permissions=True)
			.name
		)
	offer = frappe.get_doc(
		{
			"doctype": "Job Offer",
			"job_applicant": applicant,
			"offer_date": nowdate(),
			"designation": make_designation(),
			"company": erpnext.get_default_company(),
			"status": "Accepted",
		}
	).insert(ignore_permissions=True)
	if submit:
		offer.submit()
	frappe.set_user(caller)
	return applicant, offer.name


def make_interview(applicant: str, kind: str = "TBO Smart Hub Round") -> str:
	"""A Pending interview of `applicant` on 5 January 2027, 9:00 to 9:30, online, in a round named
	`kind` (an Interview Type on HRMS 16, an Interview Round before it)."""
	meta = frappe.get_meta("Interview")
	round_field = "interview_type" if meta.has_field("interview_type") else "interview_round"
	round_doctype = meta.get_field(round_field).options
	if not frappe.db.exists(round_doctype, kind):
		skill = "TBO Smart Hub Skill"
		if not frappe.db.exists("Skill", skill):
			frappe.get_doc({"doctype": "Skill", "skill_name": skill}).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": round_doctype,
				"interview_type_name": kind,
				"round_name": kind,
				"expected_skill_set": [{"skill": skill}],
			}
		).insert(ignore_permissions=True)
	return (
		frappe.get_doc(
			{
				"doctype": "Interview",
				"job_applicant": applicant,
				round_field: kind,
				"status": "Pending",
				"scheduled_on": "2027-01-05",
				"from_time": "09:00",
				"to_time": "09:30",
				"tbo_interview_mode": "Online",
				"tbo_meeting_link": "https://meet.example.com/first",
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def make_interview_feedback(interview: str, interviewer: str) -> str:
	"""Submitted feedback of `interviewer` (a User) on an interview, which is moved to today, as
	HRMS takes none before the day."""
	doc = frappe.get_doc("Interview", interview)
	doc.append("interview_details", {"interviewer": interviewer})
	doc.save(ignore_permissions=True)
	doc.db_set("scheduled_on", nowdate())
	round_field = "interview_type" if doc.meta.has_field("interview_type") else "interview_round"
	feedback = frappe.get_doc(
		{
			"doctype": "Interview Feedback",
			"interview": interview,
			round_field: doc.get(round_field),
			"job_applicant": doc.job_applicant,
			"interviewer": interviewer,
			"result": "Cleared",
			"skill_assessment": [{"skill": "TBO Smart Hub Skill", "rating": 0.8}],
		}
	).insert(ignore_permissions=True)
	feedback.submit()
	return feedback.name


def make_job_opening(title: str) -> str:
	"""An open Job Opening of the default company."""
	return (
		frappe.get_doc(
			{
				"doctype": "Job Opening",
				"job_title": title,
				"designation": make_designation(),
				"company": erpnext.get_default_company(),
				"status": "Open",
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def make_onboarding_template(title: str = "TBO Smart Hub Onboarding") -> str:
	"""An Employee Onboarding Template with two activities, the first needed before the
	employee is created."""
	name = frappe.db.get_value("Employee Onboarding Template", {"title": title})
	if name:
		return name
	return (
		frappe.get_doc(
			{
				"doctype": "Employee Onboarding Template",
				"title": title,
				# HRMS 15 takes the onboarding's company from here
				"company": erpnext.get_default_company(),
				"activities": [
					{"activity_name": "Laptop", "user": "Administrator", "required_for_employee_creation": 1},
					{"activity_name": "Welcome lunch", "user": "Administrator"},
				],
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


TEST_M365_TENANT = "11111111-2222-3333-4444-555555555555"
TEST_M365_CLIENT = "66666666-7777-8888-9999-000000000000"
TEST_M365_SKU_ID = "3b555118-da6a-4418-894f-7df1e2096870"


def enable_microsoft365(**values) -> None:
	"""Microsoft 365 accounts on with a test app registration (teambackoffice.com, IN) and no
	cached Graph token; `values` override any setting."""
	settings = {
		"enable_m365_accounts": 1,
		"m365_tenant_id": TEST_M365_TENANT,
		"m365_client_id": TEST_M365_CLIENT,
		"m365_domain": "teambackoffice.com",
		"m365_usage_location": "IN",
		"m365_company": None,
		"m365_secret_expires_on": None,
	}
	set_smart_lead_settings(**{**settings, **values})
	store_settings_secret("m365_client_secret", "test-m365-secret")
	frappe.cache.delete_keys("tbo_m365_token")


def disable_microsoft365() -> None:
	set_smart_lead_settings(enable_m365_accounts=0)
	store_settings_secret("m365_client_secret", None)
	frappe.cache.delete_keys("tbo_m365_token")


def make_m365_employee(email: str, first_name: str, last_name: str | None = None, **fields) -> str:
	"""An active Employee of the default company for the Microsoft 365 tests, without an account
	(made again from scratch when an earlier run left it with one). Returns its name."""
	ensure_company_holiday_list()
	name = frappe.db.get_value("Employee", {"user_id": email})
	if name:
		frappe.delete_doc("Employee", name, force=True, ignore_permissions=True)
	make_user(email, ("Employee",))
	return (
		frappe.get_doc(
			{
				"doctype": "Employee",
				"first_name": first_name,
				"last_name": last_name,
				"company": erpnext.get_default_company(),
				"user_id": email,
				"date_of_birth": "1990-05-08",
				"date_of_joining": "2020-01-01",
				"gender": "Female",
				"status": "Active",
				**fields,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


class FakeGraph:
	"""Microsoft's sign-in and Graph as the Microsoft 365 tests need them, for patching
	`requests.post` (the token) and `requests.request` (Graph) in tbo_smart.microsoft365.

	`users`: the user principal names that exist; `deleted`: deleted users as Graph lists them;
	`seats`: Business Basic's (enabled, warning, consumed); `assign_statuses`: the statuses
	assignLicense answers in turn (then 200); `throttle`/`expire`: Graph answers the next call
	429 (Retry-After 3) or 401 first. Every Graph call is kept in `calls` as (method, path, json).
	"""

	def __init__(self, users=(), deleted=(), seats=(10, 0, 5), assign_statuses=(), licensed=False):
		self.users = set(users)
		self.deleted = list(deleted)
		self.seats = seats
		self.assign_statuses = list(assign_statuses)
		self.licensed = licensed
		self.throttle = False
		self.expire = False
		self.calls = []
		self.tokens = 0

	def post(self, url, data=None, timeout=None):
		self.tokens += 1
		return ai_http_response(200, {"access_token": f"token-{self.tokens}", "expires_in": 3599})

	def request(self, method, url, headers=None, timeout=None, json=None):
		path = url.removeprefix("https://graph.microsoft.com/v1.0")
		self.calls.append((method, path, json))
		if self.throttle:
			self.throttle = False
			response = ai_http_response(429, {"error": {"message": "Too many requests"}})
			response.headers = {"Retry-After": "3"}
			return response
		if self.expire:
			self.expire = False
			return ai_http_response(401, {"error": {"message": "Token expired"}})
		return self.answer(method, path, json)

	def answer(self, method, path, body):
		if method == "GET" and path.startswith("/users/") and "assignedLicenses" in path:
			licenses = [{"skuId": TEST_M365_SKU_ID}] if self.licensed else []
			return ai_http_response(200, {"assignedLicenses": licenses})
		if method == "GET" and path.startswith("/users/"):
			upn = path.split("?")[0].removeprefix("/users/").replace("%40", "@")
			if upn in self.users:
				return ai_http_response(200, {"id": "existing-id"})
			return ai_http_response(404, {"error": {"message": "Resource does not exist"}})
		if method == "GET" and path.startswith("/directory/deletedItems"):
			return ai_http_response(200, {"value": self.deleted})
		if method == "GET" and path == "/subscribedSkus":
			enabled, warning, consumed = self.seats
			sku = {
				"skuId": TEST_M365_SKU_ID,
				"skuPartNumber": "O365_BUSINESS_ESSENTIALS",
				"capabilityStatus": "Enabled",
				"prepaidUnits": {"enabled": enabled, "warning": warning, "suspended": 0},
				"consumedUnits": consumed,
			}
			other = {
				"skuId": "other",
				"skuPartNumber": "O365_BUSINESS_PREMIUM",
				"capabilityStatus": "Enabled",
				"prepaidUnits": {"enabled": 9, "warning": 0},
				"consumedUnits": 0,
			}
			return ai_http_response(200, {"value": [other, sku]})
		if method == "POST" and path == "/users":
			if body["userPrincipalName"] in self.users:
				return ai_http_response(400, {"error": {"message": "Another object with the same value"}})
			self.users.add(body["userPrincipalName"])
			return ai_http_response(201, {"id": "new-user-id", **body})
		if method == "POST" and path.endswith("/assignLicense"):
			status = self.assign_statuses.pop(0) if self.assign_statuses else 200
			if status == 200:
				self.licensed = True
				return ai_http_response(200, {"id": "new-user-id"})
			return ai_http_response(status, {"error": {"message": f"License error {status}"}})
		return ai_http_response(404, {"error": {"message": "Unexpected call"}})

	def paths(self, method: str | None = None) -> list[str]:
		return [path for m, path, _body in self.calls if method in (None, m)]

	@contextlib.contextmanager
	def patched(self):
		"""Graph and the sign-in answered by this fake, and no real waiting."""
		with (
			patch("tbo_smart.microsoft365.requests.post", side_effect=self.post),
			patch("tbo_smart.microsoft365.requests.request", side_effect=self.request),
			patch("tbo_smart.microsoft365.time.sleep") as sleep,
		):
			self.sleep = sleep
			yield self
