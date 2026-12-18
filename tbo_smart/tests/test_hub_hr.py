import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate

from tbo_smart.api import hub_hr as hr
from tbo_smart.test_utils import (
	ensure_expense_claim_payable_account,
	make_approved_leave_record,
	make_expense_claim_type,
	make_job_offer,
	make_leave_type,
	make_onboarding_template,
	make_staff,
	make_user,
)

HUB = "hubhr.integration@tbosmart.test"
HR_MANAGER = "hubhr.hrmanager@tbosmart.test"
HR_USER = "hubhr.hruser@tbosmart.test"
WORKER = "hubhr.worker@tbosmart.test"
SELLER = "hubhr.seller@tbosmart.test"


class TestHubHr(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_staff(HR_MANAGER, ["HR Manager"])
		make_staff(HR_USER, ["HR User"])
		make_staff(SELLER, ["Sales User"])
		cls.worker = make_staff(WORKER, leave_approver=HR_MANAGER)
		cls.leave_type = make_leave_type()
		make_approved_leave_record(
			cls.worker,
			cls.leave_type,
			getdate(),
			getdate(),
			1,
			description="Family function",
		)
		frappe.db.commit()  # nosemgrep

	def setUp(self):
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_only_hr_may_ask(self):
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_rows("Employee", ["name"], acting_user=SELLER)

	def test_rows_leave_private_text_out(self):
		rows = hr.get_hr_rows(
			"Leave Application",
			["name", "employee", "description", "no_such_field"],
			[["employee", "=", self.worker]],
			acting_user=HR_MANAGER,
		)["rows"]
		self.assertTrue(rows)
		self.assertNotIn("description", rows[0])
		self.assertNotIn("no_such_field", rows[0])

	def test_only_hr_doctypes_and_salaries_for_hr_managers(self):
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_rows("User", ["name"], acting_user=HR_MANAGER)
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_rows("Salary Slip", ["name"], acting_user=HR_USER)
		self.assertIn("rows", hr.get_hr_rows("Salary Slip", ["name"], acting_user=HR_MANAGER))

	def test_a_record_types_own_list(self):
		listed = hr.get_hr_list("Leave Application", acting_user=HR_MANAGER)
		self.assertEqual(listed["actions"], ["approve", "reject"])
		self.assertTrue(listed["can_create"])
		self.assertTrue(listed["rows"])
		columns = {c["fieldname"] for c in listed["columns"]}
		self.assertIn("status", columns)
		self.assertNotIn("description", columns)
		self.assertEqual(hr.get_hr_list("Attendance", acting_user=HR_MANAGER)["actions"], ["submit"])
		# the leave dashboard's allocations, and the Leave step's lists
		self.assertIn("rows", hr.get_hr_rows("Leave Allocation", ["employee"], acting_user=HR_MANAGER))
		self.assertFalse(hr.get_hr_list("Holiday List", acting_user=HR_MANAGER)["can_create"])
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_list("Sales Invoice", acting_user=HR_MANAGER)

	def test_the_leave_form_asks_what_hrms_needs(self):
		form = hr.get_hr_form("Leave Application", acting_user=HR_MANAGER)
		self.assertTrue(form["submittable"])
		required = {f["fieldname"] for f in form["fields"] if f["reqd"]}
		self.assertTrue({"employee", "leave_type", "from_date", "to_date"} <= required)
		self.assertNotIn("description", {f["fieldname"] for f in form["fields"]})

	def test_links_search_what_the_forms_point_at(self):
		found = hr.search_hr_link("Employee", "", acting_user=HR_MANAGER)
		self.assertIn(self.worker, [r["value"] for r in found])
		with self.assertRaises(frappe.PermissionError):
			hr.search_hr_link("Sales Invoice", "", acting_user=HR_MANAGER)

	def test_create_leave_then_approve_it(self):
		day = add_days(getdate(), 20)
		made = hr.create_hr_record(
			"Leave Application",
			{
				"employee": self.worker,
				"leave_type": self.leave_type,
				"from_date": str(day),
				"to_date": str(day),
				"not_a_form_field": "ignored",
			},
			acting_user=HR_MANAGER,
		)
		self.assertEqual(made["docstatus"], 0)
		with self.assertRaises(frappe.ValidationError):
			hr.act_on_hr_record("Leave Application", made["name"], "reject", acting_user=HR_MANAGER)
		done = hr.act_on_hr_record("Leave Application", made["name"], "approve", acting_user=HR_MANAGER)
		self.assertEqual(done["docstatus"], 1)
		self.assertEqual(frappe.db.get_value("Leave Application", made["name"], "status"), "Approved")

	def test_an_expense_claim_asks_for_its_expenses_not_its_rate(self):
		frappe.set_user("Administrator")
		expense_type = make_expense_claim_type()
		ensure_expense_claim_payable_account()
		frappe.set_user(HUB)
		form = hr.get_hr_form("Expense Claim", acting_user=HR_MANAGER)
		self.assertNotIn("exchange_rate", {f["fieldname"] for f in form["fields"]})
		(table,) = form["tables"]
		self.assertEqual(table["fieldname"], "expenses")
		columns = {f["fieldname"]: f for f in table["fields"]}
		self.assertTrue({"expense_type", "amount"} <= set(columns))
		self.assertNotIn("sanctioned_amount", columns)
		self.assertTrue(columns["expense_type"]["can_create"])
		self.assertIn(
			expense_type,
			[r["value"] for r in hr.search_hr_link("Expense Claim Type", "", acting_user=HR_MANAGER)],
		)
		made = hr.create_hr_record(
			"Expense Claim",
			{
				"employee": self.worker,
				"posting_date": str(getdate()),
				"expenses": [
					{"expense_type": expense_type, "expense_date": str(getdate()), "amount": 1200},
					{"expense_type": expense_type, "amount": 300, "not_a_row_field": "ignored"},
				],
			},
			acting_user=HR_MANAGER,
		)
		claim = frappe.get_doc("Expense Claim", made["name"])
		self.assertEqual(claim.total_claimed_amount, 1500)
		self.assertEqual(claim.total_sanctioned_amount, 1500)
		if claim.meta.has_field("exchange_rate"):
			self.assertEqual(claim.exchange_rate, 1)

	def test_create_and_submit_attendance(self):
		made = hr.create_hr_record(
			"Attendance",
			{"employee": self.worker, "attendance_date": str(add_days(getdate(), -40)), "status": "Present"},
			submit=1,
			acting_user=HR_MANAGER,
		)
		self.assertEqual(made["docstatus"], 1)

	def test_a_setup_record_named_by_hand_is_made_on_the_spot(self):
		form = hr.get_hr_form("Job Offer", acting_user=HR_MANAGER)
		links = {f["fieldname"]: f for f in form["fields"] if f["fieldtype"] == "Link"}
		self.assertTrue(links["designation"]["can_create"])
		self.assertFalse(links["job_applicant"]["can_create"])
		kind = hr.get_hr_form("Interview Type", acting_user=HR_MANAGER)
		self.assertEqual(kind["fields"][0]["fieldname"], "__newname")
		made = hr.create_hr_record(
			"Interview Type", {"__newname": "Hub Technical Round"}, acting_user=HR_MANAGER
		)
		self.assertEqual(made["name"], "Hub Technical Round")
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_form("Company", acting_user=HR_MANAGER)

	def test_a_setup_record_named_by_its_field_asks_for_it(self):
		# HRMS names a Skill (and, on newer HRMS, an Interview Type) by a field it doesn't mark
		# required: without it the form was empty
		form = hr.get_hr_form("Skill", acting_user=HR_MANAGER)
		first = form["fields"][0]
		self.assertEqual((first["fieldname"], first["reqd"]), ("skill_name", 1))
		made = hr.create_hr_record("Skill", {"skill_name": "Hub Negotiation"}, acting_user=HR_MANAGER)
		self.assertEqual(made["name"], "Hub Negotiation")

	def test_a_list_filters_on_its_columns_and_searches(self):
		everything = hr.get_hr_list("Leave Application", acting_user=HR_MANAGER)["rows"]
		mine = hr.get_hr_list("Leave Application", {"employee": self.worker}, acting_user=HR_MANAGER)
		self.assertTrue(mine["rows"])
		self.assertTrue(all(r.employee == self.worker for r in mine["rows"]))
		self.assertLessEqual(len(mine["rows"]), len(everything))
		# a field the list doesn't show is no filter, so private text can't be probed
		probed = hr.get_hr_list(
			"Leave Application", {"description": "Family function"}, acting_user=HR_MANAGER
		)
		self.assertEqual(len(probed["rows"]), len(everything))
		found = hr.get_hr_list("Leave Application", search=mine["rows"][0].name, acting_user=HR_MANAGER)
		self.assertEqual([r.name for r in found["rows"]], [mine["rows"][0].name])

	def test_onboarding_from_the_hub_goes_as_on_the_desk(self):
		template = make_onboarding_template()
		applicant, offer = make_job_offer("hubhr.newjoiner@tbosmart.test")
		_other_applicant, other_offer = make_job_offer("hubhr.otherjoiner@tbosmart.test")
		# the Job Offer field offers only the applicant's submitted offers
		form = hr.get_hr_form("Employee Onboarding", acting_user=HR_MANAGER)
		job_offer = next(f for f in form["fields"] if f["fieldname"] == "job_offer")
		self.assertEqual(
			job_offer["link_filters"], {"job_applicant": {"field": "job_applicant"}, "docstatus": 1}
		)
		offers = hr.search_hr_link(
			"Job Offer", "", {"job_applicant": applicant, "docstatus": 1}, acting_user=HR_MANAGER
		)
		self.assertEqual([r["value"] for r in offers], [offer])
		self.assertNotIn(other_offer, [r["value"] for r in offers])

		# the template's activities come along, and submitting makes them tasks
		made = hr.create_hr_record(
			"Employee Onboarding",
			{
				"job_applicant": applicant,
				"job_offer": offer,
				"employee_onboarding_template": template,
				"date_of_joining": str(add_days(getdate(), 7)),
				"boarding_begins_on": str(getdate()),
			},
			submit=1,
			acting_user=HR_MANAGER,
		)
		onboarding = frappe.get_doc("Employee Onboarding", made["name"])
		self.assertEqual([a.activity_name for a in onboarding.activities], ["Laptop", "Welcome lunch"])
		self.assertTrue(onboarding.project)
		self.assertTrue(all(a.task for a in onboarding.activities))

		row = next(
			r
			for r in hr.get_hr_list("Employee Onboarding", acting_user=HR_MANAGER)["rows"]
			if r.name == made["name"]
		)
		self.assertEqual(row["done_actions"], ["create_employee", "complete"])

		# the employee waits for the tasks needed first, as on the desk
		with self.assertRaises(frappe.ValidationError):
			hr.get_hr_form("Employee", "Employee Onboarding", made["name"], acting_user=HR_MANAGER)
		frappe.set_user("Administrator")
		for activity in onboarding.activities:
			frappe.db.set_value("Task", activity.task, "status", "Completed")
		frappe.set_user(HUB)
		employee_form = hr.get_hr_form(
			"Employee", "Employee Onboarding", made["name"], acting_user=HR_MANAGER
		)
		defaults = {f["fieldname"]: f["default"] for f in employee_form["fields"]}
		self.assertEqual(defaults["first_name"], onboarding.employee_name)
		employee = hr.create_hr_record(
			"Employee",
			{"gender": "Female", "date_of_birth": "1995-04-01", "first_name": onboarding.employee_name},
			from_doctype="Employee Onboarding",
			from_name=made["name"],
			acting_user=HR_MANAGER,
		)
		self.assertEqual(
			frappe.db.get_value("Employee Onboarding", made["name"], "employee"), employee["name"]
		)

		hr.act_on_hr_record("Employee Onboarding", made["name"], "complete", acting_user=HR_MANAGER)
		self.assertEqual(
			frappe.db.get_value("Employee Onboarding", made["name"], "boarding_status"), "Completed"
		)
