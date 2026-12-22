"""One company per hub call (docs/hub-leads-api.md §1, "One company"): a call naming
`erp_company` lists, opens, counts and creates that company's leads only, for a Sales Manager
too, and is refused for a company the acting user may not read. On "All companies" a new lead
gets its owner's company, never a group company."""

import erpnext
import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import today

from tbo_smart.api import hub_leads as hub
from tbo_smart.lead_pipeline.dashboard import PipelineDashboard
from tbo_smart.sales import company_scope
from tbo_smart.test_utils import (
	allow_company,
	delete_sales_records,
	disable_sales_hierarchy,
	hub_asks_for_company,
	make_company,
	make_lead,
	make_user,
)

HUB = "scope.integration@tbosmart.test"
SELLER = "scope.seller@tbosmart.test"
MANAGER = "scope.manager@tbosmart.test"
OWNERS = (SELLER, MANAGER)
OTHER_COMPANY = "TBO Scope Other Co"


class TestHubCompanyScope(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_user(SELLER, ["Sales User"])
		make_user(MANAGER, ["Sales User", "Sales Manager"])
		cls.home = erpnext.get_default_company()
		cls.other = make_company(OTHER_COMPANY, "TSOC")

	def setUp(self):
		frappe.set_user("Administrator")
		delete_sales_records(OWNERS)
		disable_sales_hierarchy(OWNERS)
		frappe.db.delete("User Permission", {"user": ("in", OWNERS)})
		self.at_home = make_lead(SELLER, "Scope Home", company=self.home)
		self.elsewhere = make_lead(SELLER, "Scope Elsewhere", company=self.other)
		self.no_company = make_lead(SELLER, "Scope Nowhere")
		# an insert fills the default company in; an older lead may have none
		frappe.db.set_value("Lead", self.no_company, "company", None, update_modified=False)
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("User Permission", {"user": ("in", OWNERS)})

	def listed(self, user: str) -> set[str]:
		return {row["name"] for row in hub.list_leads(acting_user=user, page_length=100)["rows"]}

	def test_without_a_company_every_company_is_listed(self):
		self.assertEqual(self.listed(SELLER), {self.at_home, self.elsewhere, self.no_company})

	def test_a_company_keeps_the_list_and_its_count_to_it(self):
		with hub_asks_for_company(self.home):
			self.assertEqual(self.listed(SELLER), {self.at_home})
			self.assertEqual(hub.list_leads(acting_user=SELLER)["total"], 1)
			# a Sales Manager sees every lead, but still only the company's
			self.assertEqual(self.listed(MANAGER), {self.at_home})
		self.assertIsNone(company_scope.current())
		self.assertEqual(frappe.session.user, HUB)

	def test_a_lead_of_another_company_does_not_open(self):
		with hub_asks_for_company(self.home):
			self.assertEqual(hub.get_lead(self.at_home, acting_user=SELLER)["lead"]["name"], self.at_home)
			self.assertRaises(frappe.PermissionError, hub.get_lead, self.elsewhere, acting_user=SELLER)
			self.assertRaises(frappe.PermissionError, hub.get_lead, self.no_company, acting_user=SELLER)

	def test_a_new_lead_gets_the_company(self):
		with hub_asks_for_company(self.other):
			name = hub.create_lead({"first_name": "Scope New"}, acting_user=SELLER)["lead"]["name"]
		self.assertEqual(frappe.db.get_value("Lead", name, "company"), self.other)

	def test_on_all_companies_a_new_lead_gets_its_owners_company(self):
		frappe.set_user("Administrator")
		allow_company(SELLER, self.other)
		frappe.set_user(HUB)
		name = hub.create_lead({"first_name": "Scope Owner's"}, acting_user=SELLER)["lead"]["name"]
		self.assertEqual(frappe.db.get_value("Lead", name, "company"), self.other)

	def test_on_all_companies_a_group_default_is_never_given(self):
		frappe.set_user("Administrator")
		group = make_company("TBO Scope Group Co", "TSGC", is_group=1)
		before = frappe.db.get_single_value("TBO Smart Settings", "sales_company")
		frappe.db.set_single_value("TBO Smart Settings", "sales_company", group)
		frappe.set_user(HUB)
		try:
			# the owner has no company of their own, and the default sales company is a group
			self.assertRaises(
				frappe.ValidationError, hub.create_lead, {"first_name": "Scope Group"}, acting_user=SELLER
			)
		finally:
			frappe.set_user("Administrator")
			frappe.db.set_single_value("TBO Smart Settings", "sales_company", before)

	def test_a_company_the_user_may_not_read_is_refused(self):
		frappe.set_user("Administrator")
		allow_company(SELLER, self.home)
		frappe.set_user(HUB)
		with hub_asks_for_company(self.other):
			self.assertRaises(frappe.PermissionError, hub.list_leads, acting_user=SELLER)
		with hub_asks_for_company("No Such Company"):
			self.assertRaises(frappe.DoesNotExistError, hub.list_leads, acting_user=SELLER)
		self.assertIsNone(company_scope.current())

	def test_the_figures_keep_to_the_company(self):
		with hub_asks_for_company(self.home), hub.acting_as(SELLER):
			board = PipelineDashboard(today(), today(), owners=[SELLER])
			self.assertEqual(board.narrowed_by()["company"], self.home)
			self.assertEqual(sum(row["count"] for row in board.leads_by_status()), 1)
		board = PipelineDashboard(today(), today(), owners=[SELLER])
		self.assertEqual(sum(row["count"] for row in board.leads_by_status()), 3)
