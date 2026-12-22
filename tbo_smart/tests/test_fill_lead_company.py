"""The patch that gives every lead without a company its owner's company, else the default
sales company (patches/v1/fill_lead_company.py)."""

import frappe
from frappe.tests.utils import FrappeTestCase

from tbo_smart.finance import get_default_company
from tbo_smart.patches.v1 import fill_lead_company
from tbo_smart.test_utils import allow_company, delete_sales_records, make_company, make_lead, make_user

ONE = "fill.one@tbosmart.test"
TWO = "fill.two@tbosmart.test"
NONE = "fill.none@tbosmart.test"
OWNERS = (ONE, TWO, NONE)
OTHER_COMPANY = "TBO Fill Other Co"


class TestFillLeadCompany(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for user in OWNERS:
			make_user(user, ["Sales User"])
		cls.default = get_default_company()
		cls.other = make_company(OTHER_COMPANY, "TFOC")

	def setUp(self):
		frappe.set_user("Administrator")
		delete_sales_records(OWNERS)
		frappe.db.delete("User Permission", {"user": ("in", OWNERS)})
		allow_company(ONE, self.other)
		allow_company(TWO, self.other)
		allow_company(TWO, self.default)

	def tearDown(self):
		frappe.db.delete("User Permission", {"user": ("in", OWNERS)})

	def lead_without_company(self, owner: str) -> str:
		lead = make_lead(owner, "Fill Lead")
		frappe.db.set_value("Lead", lead, "company", None, update_modified=False)
		return lead

	def company_of(self, lead: str) -> str | None:
		return frappe.db.get_value("Lead", lead, "company")

	def test_each_lead_gets_its_owners_company_else_the_default(self):
		of_one, of_two, of_none = (self.lead_without_company(user) for user in OWNERS)
		kept = make_lead(ONE, "Fill Kept", company=self.default)
		modified = frappe.db.get_value("Lead", of_one, "modified")

		fill_lead_company.execute()

		company = self.company_of
		self.assertEqual(company(of_one), self.other)
		# an owner allowed several companies, or none, gets the default sales company
		self.assertEqual(company(of_two), self.default)
		self.assertEqual(company(of_none), self.default)
		# a lead that has a company keeps it, and a filled one keeps its modified
		self.assertEqual(company(kept), self.default)
		self.assertEqual(frappe.db.get_value("Lead", of_one, "modified"), modified)

	def test_a_lead_without_an_owner_goes_by_who_created_it(self):
		lead = self.lead_without_company(ONE)
		frappe.db.set_value("Lead", lead, {"lead_owner": None, "owner": ONE}, update_modified=False)

		fill_lead_company.execute()

		self.assertEqual(self.company_of(lead), self.other)
