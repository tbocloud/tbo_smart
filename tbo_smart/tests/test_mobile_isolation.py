"""Isolation inside one division's ERP site (docs/tbo-smart-api-ess-crm.md, Isolation):
an approver never reaches another company's documents, an HR Manager without an
Employee never gets every company, a salesperson never opens a colleague's
organization, and the site tells the app its currency and time zone."""

import frappe
from frappe.tests.utils import FrappeTestCase

from tbo_smart.api.mobile import capabilities, crm, manager
from tbo_smart.test_utils import (
	ensure_company_holiday_list,
	make_leave_application,
	make_leave_type,
	make_staff,
	make_user,
)

HR = "iso.hr@tbosmart.test"
STAFF = "iso.staff@tbosmart.test"
ELSEWHERE = "iso.elsewhere@tbosmart.test"
HR_NO_EMPLOYEE = "iso.hr.noemp@tbosmart.test"
SELLER = "iso.seller@tbosmart.test"
OTHER_SELLER = "iso.seller2@tbosmart.test"
OTHER_COMPANY = "TBO Isolation Other Co"


def other_company() -> str:
	if not frappe.db.exists("Company", OTHER_COMPANY):
		frappe.get_doc(
			{
				"doctype": "Company",
				"company_name": OTHER_COMPANY,
				"abbr": "TIOC",
				"default_currency": "AED",
				"country": "United Arab Emirates",
			}
		).insert(ignore_permissions=True)
	# leave there needs a holiday list too (the test list isn't tied to a company)
	frappe.db.set_value("Company", OTHER_COMPANY, "default_holiday_list", ensure_company_holiday_list())
	return OTHER_COMPANY


class TestMobileIsolation(FrappeTestCase):
	def setUp(self):
		self.leave_type = make_leave_type()
		make_staff(HR, ["HR Manager"])
		# ERPNext gives a linked Employee's user an Employee User Permission, which would narrow
		# HR's lists to their own leave; here only the company decides what HR reaches
		frappe.db.delete("User Permission", {"user": HR, "allow": "Employee"})
		frappe.clear_cache(user=HR)
		self.staff = make_staff(STAFF)
		self.elsewhere = make_staff(ELSEWHERE)
		frappe.db.set_value("Employee", self.elsewhere, "company", other_company())

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_an_hr_manager_sees_and_decides_only_their_companys_leave(self):
		mine = make_leave_application(self.staff, self.leave_type, days_ahead=9)
		theirs = make_leave_application(self.elsewhere, self.leave_type, days_ahead=9)
		frappe.db.set_value("Leave Application", theirs, "company", OTHER_COMPANY)
		frappe.set_user(HR)
		refs = {row["ref"] for row in manager.get_approvals()}
		self.assertIn(mine, refs)
		self.assertNotIn(theirs, refs)
		with self.assertRaises(frappe.PermissionError):
			manager.decide_approval("leave", theirs, True, "ok")

	def test_an_hr_manager_without_an_employee_gets_nobody(self):
		make_user(HR_NO_EMPLOYEE, ["HR Manager"])
		frappe.set_user(HR_NO_EMPLOYEE)
		self.assertEqual(manager.get_insight_team("company"), [])

	def test_the_site_tells_its_currency_time_zone_and_company(self):
		frappe.set_user(STAFF)
		caps = capabilities.get_capabilities()
		self.assertEqual(caps.time_zone, frappe.utils.get_system_timezone())
		self.assertTrue(caps.currency)
		self.assertTrue(caps.company)

	def test_a_salesperson_cant_open_a_colleagues_organization(self):
		make_staff(SELLER, ["Sales User"])
		make_staff(OTHER_SELLER, ["Sales User"])
		frappe.set_user(OTHER_SELLER)
		# made as the colleague (they own it); whether a Sales User may create Prospects isn't the point
		prospect = frappe.get_doc({"doctype": "Prospect", "company_name": "Isolation Client LLC"}).insert(
			ignore_permissions=True
		)
		frappe.set_user(SELLER)
		self.assertNotIn(prospect.name, {row["name"] for row in crm.get_organizations()["data"]})
		with self.assertRaises(frappe.PermissionError):
			crm.get_organization(prospect.name)
