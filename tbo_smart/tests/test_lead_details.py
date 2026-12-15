import frappe
from frappe.desk.query_report import run
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from tbo_smart.test_utils import make_lead, make_user

OWNER = "lead.details.owner@tbosmart.test"


class TestLeadDetails(FrappeTestCase):
	def setUp(self):
		make_user(OWNER, roles=["Sales User"])
		self.company = frappe.db.get_value("Company", {}, "name")

	def run_lead_details(self):
		return run(
			"Lead Details",
			filters={"company": self.company, "from_date": add_days(today(), -1), "to_date": today()},
			ignore_prepared_report=True,
		)

	def test_organization_name_follows_lead_name(self):
		fieldnames = [column["fieldname"] for column in self.run_lead_details()["columns"]]
		self.assertEqual(fieldnames[fieldnames.index("lead_name") + 1], "company_name")

	def test_each_row_carries_its_leads_organization_name(self):
		with_organization = make_lead(
			OWNER, "Report Org Lead", company_name="Report Org Trading", company=self.company
		)
		without_organization = make_lead(OWNER, "Report Person Lead", company=self.company)

		rows = {row["name"]: row for row in self.run_lead_details()["result"]}

		self.assertEqual(rows[with_organization]["company_name"], "Report Org Trading")
		self.assertFalse(rows[without_organization]["company_name"])

	def test_other_reports_run_as_frappe_runs_them(self):
		columns = run(
			"Lead Owner Efficiency", filters={"from_date": add_days(today(), -1), "to_date": today()}
		)["columns"]
		self.assertTrue(columns)
		self.assertNotIn("company_name", [column["fieldname"] for column in columns])
