import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate

from tbo_smart.api import hub_hr as hr
from tbo_smart.test_utils import (
	make_approved_leave_record,
	make_leave_type,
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

	def test_create_and_submit_attendance(self):
		made = hr.create_hr_record(
			"Attendance",
			{"employee": self.worker, "attendance_date": str(add_days(getdate(), -40)), "status": "Present"},
			submit=1,
			acting_user=HR_MANAGER,
		)
		self.assertEqual(made["docstatus"], 1)
