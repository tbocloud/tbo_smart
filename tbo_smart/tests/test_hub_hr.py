import base64
from unittest.mock import patch

import frappe
from frappe.permissions import reset_perms, update_permission_property
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate

from tbo_smart.api import hub_hr as hr
from tbo_smart.api.mobile import people
from tbo_smart.test_utils import (
	call_in_company,
	ensure_expense_claim_payable_account,
	make_approved_leave_record,
	make_company,
	make_designation,
	make_expense_claim_type,
	make_image_bytes,
	make_interview,
	make_interview_feedback,
	make_job_offer,
	make_job_opening,
	make_leave_type,
	make_onboarding_template,
	make_pdf_bytes,
	make_staff,
	make_user,
)

HUB = "hubhr.integration@tbosmart.test"
HR_MANAGER = "hubhr.hrmanager@tbosmart.test"
HR_USER = "hubhr.hruser@tbosmart.test"
WORKER = "hubhr.worker@tbosmart.test"
SELLER = "hubhr.seller@tbosmart.test"
# what someone who accepted an offer fills in about themselves
JOINING_DETAILS = {
	"first_name": "Asha",
	"last_name": "Rao",
	"gender": "Female",
	"date_of_birth": "1998-04-12",
	"cell_number": "+91 9800000000",
	"current_address": "12 Lake Road",
	"permanent_address": "12 Lake Road",
	"person_to_be_contacted": "Ravi Rao",
	"relation": "Father",
	"emergency_phone_number": "+91 9800000001",
	"bank_ac_no": "000123",
}


class TestHubHr(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		# without the Employee User Permission ERPNext gives a linked user, which would leave HR
		# only their own record
		# HR User too: on HRMS 15 only it reads Job Applicants and Job Offers; Projects User: whoever
		# submits an onboarding assigns its Tasks, so must read them
		make_staff(HR_MANAGER, ["HR Manager", "HR User", "Projects User"], create_user_permission=0)
		make_staff(HR_USER, ["HR User"], create_user_permission=0)
		make_staff(SELLER, ["Sales User"])
		cls.worker = make_staff(WORKER, leave_approver=HR_MANAGER, expense_approver=HR_MANAGER)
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

	def test_a_call_for_one_company_reads_its_records_only(self):
		frappe.set_user("Administrator")
		home = frappe.db.get_value("Employee", self.worker, "company")
		other = make_company("TBO Hub HR Other Co", "THHO")
		frappe.set_user(HUB)

		def ask(company, method, *args):
			return call_in_company(company, method, *args, acting_user=HR_MANAGER)

		def people(company):
			return [r["name"] for r in ask(company, hr.get_hr_rows, "Employee", ["name"])["rows"]]

		def found(company):
			return [r["value"] for r in ask(company, hr.search_hr_link, "Employee", WORKER)]

		self.assertIn(self.worker, people(home))
		self.assertIn(self.worker, people(None))
		self.assertEqual(people(other), [])
		self.assertIn("rows", ask(other, hr.get_hr_rows, "Job Applicant", ["name"]))
		self.assertTrue(ask(home, hr.get_hr_list, "Leave Application")["rows"])
		self.assertEqual(ask(other, hr.get_hr_list, "Leave Application")["rows"], [])
		self.assertNotIn(self.worker, found(other))
		# a setup record belongs to every company, and a new record starts in this one
		types = [r["value"] for r in ask(other, hr.search_hr_link, "Leave Type", self.leave_type)]
		self.assertIn(self.leave_type, types)
		form = ask(other, hr.get_hr_form, "Employee")
		company = next(f for f in form["fields"] if f["fieldname"] == "company")
		self.assertEqual(company["default"], other)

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
		self.assertEqual(
			hr.get_hr_list("Holiday List", acting_user=HR_MANAGER)["can_create"],
			bool(frappe.has_permission("Holiday List", "create", user=HR_MANAGER)),
		)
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
		# the form doesn't ask for the approver HRMS may require: the employee's is taken
		self.assertEqual(claim.expense_approver, HR_MANAGER)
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
		# the employee's name is a column on every HRMS; the employee itself only on newer ones
		name = frappe.db.get_value("Employee", self.worker, "employee_name")
		mine = hr.get_hr_list("Leave Application", {"employee_name": name}, acting_user=HR_MANAGER)
		self.assertTrue(mine["rows"])
		theirs = frappe.get_all("Leave Application", {"employee": self.worker}, pluck="name")
		self.assertEqual({r.name for r in mine["rows"]}, set(theirs))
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
		self.assertIn("employee_onboarding_template", {f["fieldname"] for f in form["fields"]})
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
		self.assertEqual(
			onboarding.holiday_list,
			frappe.db.get_value("Company", onboarding.company, "default_holiday_list"),
		)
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

	def test_an_employee_is_made_from_an_accepted_job_offer_once(self):
		applicant, offer = make_job_offer("hubhr.offeraccepted@tbosmart.test")
		page = hr.get_hr_doc("Employee", None, "Job Offer", offer, acting_user=HR_USER)
		self.assertTrue(page["doc"]["__islocal"])
		self.assertEqual(page["doc"]["status"], "Active")
		self.assertEqual(page["doc"]["first_name"], page["doc"]["employee_name"])
		self.assertEqual(page["doc"]["designation"], make_designation())

		frappe.db.set_value("Job Offer", offer, "status", "Awaiting Response")
		with self.assertRaises(frappe.ValidationError):
			hr.get_hr_doc("Employee", None, "Job Offer", offer, acting_user=HR_USER)

		frappe.db.set_value("Job Offer", offer, "status", "Accepted")
		linked = {"job_offer": offer, "job_applicant": applicant}
		has_field = frappe.get_meta("Employee").has_field
		frappe.db.set_value("Employee", self.worker, {k: v for k, v in linked.items() if has_field(k)})
		with self.assertRaises(frappe.ValidationError):
			hr.get_hr_doc("Employee", None, "Job Offer", offer, acting_user=HR_USER)

	def test_an_employee_starts_with_what_the_person_filled_in(self):
		details = {**JOINING_DETAILS, "status": "Left"}
		_applicant, offer = make_job_offer("hubhr.joining@tbosmart.test")
		with self.assertRaises(frappe.PermissionError):
			hr.save_joining_details(offer, details, acting_user=SELLER)
		with self.assertRaises(frappe.ValidationError):
			hr.save_joining_details(offer, {**details, "date_of_birth": "2999-01-01"}, acting_user=HR_USER)
		hr.save_joining_details(offer, {**details, "blood_group": "O+"}, acting_user=HR_USER)
		# sent again, the newer answer counts
		hr.save_joining_details(offer, details, acting_user=HR_USER)

		# HRMS 15 lets only an HR User read a job offer, and only an HR Manager sees bank details
		both = "hubhr.hrboth@tbosmart.test"
		make_user(both, ("HR Manager", "HR User"))
		page = hr.get_hr_doc("Employee", None, "Job Offer", offer, acting_user=both)["doc"]
		self.assertEqual((page["first_name"], page["last_name"]), ("Asha", "Rao"))
		self.assertEqual(str(page["date_of_birth"]), "1998-04-12")
		self.assertEqual(page["bank_ac_no"], "000123")
		self.assertEqual(page["status"], "Active")
		self.assertFalse(page.get("blood_group"))
		# bank details only for the salary roles
		kept = hr.get_hr_doc("TBO Joining Details", offer, acting_user=HR_USER)["doc"]
		self.assertEqual(kept["cell_number"], details["cell_number"])
		self.assertNotIn("bank_ac_no", kept)

		# not for an offer that isn't accepted
		frappe.db.set_value("Job Offer", offer, "status", "Awaiting Response")
		with self.assertRaises(frappe.ValidationError):
			hr.save_joining_details(offer, details, acting_user=HR_USER)

		# HRMS gives a deleted offer's number again: the details don't stay for the next person
		frappe.set_user("Administrator")
		doc = frappe.get_doc("Job Offer", offer)
		doc.cancel()
		doc.delete()
		self.assertFalse(frappe.db.exists("TBO Joining Details", offer))

	# --- a record's own page ------------------------------------------------------------

	def test_a_record_page_shows_every_field_the_user_may_read(self):
		leave = frappe.get_all("Leave Application", {"employee": self.worker}, pluck="name")[0]
		page = hr.get_hr_doc("Leave Application", leave, acting_user=HR_MANAGER)
		fields = page_fields(page)
		self.assertTrue({"employee", "leave_type", "from_date", "to_date"} <= set(fields))
		# the reason stays out of lists but shows on the record, as on the desk
		self.assertIn("description", fields)
		self.assertEqual(page["doc"]["description"], "Family function")
		self.assertEqual(page["doc"]["name"], leave)
		self.assertTrue(page["submittable"])
		self.assertFalse(
			{"Section Break", "Column Break", "Tab Break"} & {f["fieldtype"] for f in fields.values()}
		)

	def test_pay_details_only_for_salary_roles_and_kept_when_others_save(self):
		frappe.set_user("Administrator")
		frappe.db.set_value("Employee", self.worker, "ctc", 50000)
		frappe.set_user(HUB)
		page = hr.get_hr_doc("Employee", self.worker, acting_user=HR_USER)
		self.assertNotIn("ctc", page["doc"])
		self.assertNotIn("ctc", page_fields(page))
		manager = hr.get_hr_doc("Employee", self.worker, acting_user=HR_MANAGER)
		self.assertEqual(manager["doc"]["ctc"], 50000)
		page["doc"]["ctc"] = 1
		page["doc"]["cell_number"] = "9876543210"
		hr.save_hr_doc(page["doc"], acting_user=HR_USER)
		saved = frappe.db.get_value("Employee", self.worker, ["ctc", "cell_number"], as_dict=True)
		self.assertEqual((saved.ctc, saved.cell_number), (50000, "9876543210"))

	def test_create_change_submit_cancel_and_amend_from_the_record_page(self):
		# HRMS 15 lets no role amend an Attendance
		frappe.set_user("Administrator")
		update_permission_property("Attendance", "HR Manager", 0, "amend", 1)
		self.addCleanup(frappe.clear_cache, doctype="Attendance")
		self.addCleanup(reset_perms, "Attendance")
		frappe.set_user(HUB)
		page = hr.get_hr_doc("Attendance", acting_user=HR_MANAGER)
		self.assertTrue(page["doc"]["__islocal"])
		self.assertTrue(page["permissions"]["save"])
		page["doc"].update(
			{"employee": self.worker, "attendance_date": str(add_days(getdate(), -50)), "status": "Present"}
		)
		saved = hr.save_hr_doc(page["doc"], acting_user=HR_MANAGER)
		name = saved["doc"]["name"]
		self.assertEqual(saved["doc"]["docstatus"], 0)
		# a page read before someone else's change is refused
		stale = dict(saved["doc"])
		saved["doc"]["status"] = "Work From Home"
		hr.save_hr_doc(saved["doc"], acting_user=HR_MANAGER)
		with self.assertRaises(frappe.TimestampMismatchError):
			hr.save_hr_doc(stale, acting_user=HR_MANAGER)
		latest = hr.get_hr_doc("Attendance", name, acting_user=HR_MANAGER)
		self.assertEqual(latest["doc"]["status"], "Work From Home")
		submitted = hr.save_hr_doc(latest["doc"], "Submit", acting_user=HR_MANAGER)
		self.assertEqual(submitted["doc"]["docstatus"], 1)
		self.assertTrue(submitted["permissions"]["cancel"])
		cancelled = hr.act_on_hr_doc("Attendance", name, "cancel", acting_user=HR_MANAGER)
		self.assertEqual(cancelled["doc"]["docstatus"], 2)
		self.assertTrue(cancelled["permissions"]["amend"])
		amendment = hr.act_on_hr_doc("Attendance", name, "amend", acting_user=HR_MANAGER)
		self.assertEqual(amendment["doc"]["amended_from"], name)
		amended = hr.save_hr_doc(amendment["doc"], acting_user=HR_MANAGER)
		self.assertEqual(frappe.db.get_value("Attendance", amended["doc"]["name"], "amended_from"), name)

	def test_a_draft_can_be_deleted(self):
		page = hr.get_hr_doc("Attendance", acting_user=HR_MANAGER)
		page["doc"].update(
			{"employee": self.worker, "attendance_date": str(add_days(getdate(), -60)), "status": "Absent"}
		)
		name = hr.save_hr_doc(page["doc"], acting_user=HR_MANAGER)["doc"]["name"]
		gone = hr.act_on_hr_doc("Attendance", name, "delete", acting_user=HR_MANAGER)
		self.assertTrue(gone["deleted"])
		self.assertFalse(frappe.db.exists("Attendance", name))

	def hired_for(self, title, email):
		"""An opening with one applicant: an interview with feedback, a submitted offer with the
		person's details, and a CV: ({doctype: name}, the CV's File)."""
		frappe.set_user("Administrator")
		opening = make_job_opening(title)
		applicant, offer = make_job_offer(email)
		frappe.db.set_value("Job Applicant", applicant, "job_title", opening)
		interview = make_interview(applicant)
		feedback = make_interview_feedback(interview, HR_MANAGER)
		frappe.set_user(HUB)
		hr.save_joining_details(offer, JOINING_DETAILS, acting_user=HR_MANAGER)
		file_url = hr.attach_hr_file(
			"Job Applicant",
			"cv.pdf",
			base64.b64encode(make_pdf_bytes()).decode(),
			name=applicant,
			acting_user=HR_MANAGER,
		)["file_url"]
		records = {
			"Job Opening": opening,
			"Job Applicant": applicant,
			"Interview": interview,
			"Interview Feedback": feedback,
			"Job Offer": offer,
			"TBO Joining Details": offer,
		}
		return records, frappe.db.get_value("File", {"file_url": file_url, "attached_to_name": applicant})

	def left(self, records):
		return {kind for kind, name in records.items() if frappe.db.exists(kind, name)}

	def test_an_applicant_is_deleted_with_what_was_made_while_hiring(self):
		records, cv = self.hired_for("Delete applicant role", "hubhr.delapplicant@tbosmart.test")
		applicant = records["Job Applicant"]
		plan = hr.get_hr_delete_plan("Job Applicant", applicant, acting_user=HR_MANAGER)
		listed = {group["doctype"]: [row["name"] for row in group["rows"]] for group in plan["groups"]}
		expected = {kind: [name] for kind, name in records.items() if kind != "Job Opening"}
		self.assertEqual(listed, {**expected, "File": [cv]})
		self.assertIsNone(plan["blocked"])
		# each says whose it is
		person = frappe.db.get_value("Job Applicant", applicant, "applicant_name")
		for group in plan["groups"]:
			if group["doctype"] != "File":
				self.assertTrue(group["rows"][0]["label"].startswith(person), group)

		done = hr.act_on_hr_doc(
			"Job Applicant", applicant, "delete", plan_key=plan["key"], acting_user=HR_MANAGER
		)
		self.assertEqual(done["records"], listed)
		self.assertEqual(self.left(records), {"Job Opening"})
		self.assertFalse(frappe.db.exists("File", cv))

	def test_an_opening_is_deleted_with_its_applicants(self):
		records, _cv = self.hired_for("Delete opening role", "hubhr.delopening@tbosmart.test")
		opening = records["Job Opening"]
		plan = hr.get_hr_delete_plan("Job Opening", opening, acting_user=HR_MANAGER)
		self.assertEqual(plan["title"], "Delete opening role")

		# someone applies after HR read the list
		late, _offer = make_job_offer("hubhr.dellate@tbosmart.test", submit=False)
		frappe.db.set_value("Job Applicant", late, "job_title", opening)
		with self.assertRaises(frappe.ValidationError):
			hr.act_on_hr_doc("Job Opening", opening, "delete", plan_key=plan["key"], acting_user=HR_MANAGER)
		self.assertEqual(self.left(records), set(records))

		plan = hr.get_hr_delete_plan("Job Opening", opening, acting_user=HR_MANAGER)
		hr.act_on_hr_doc("Job Opening", opening, "delete", plan_key=plan["key"], acting_user=HR_MANAGER)
		self.assertEqual(self.left({**records, "Job Applicant": late}), set())

	def test_a_refused_part_keeps_everything(self):
		records, cv = self.hired_for("Delete refused role", "hubhr.delrefused@tbosmart.test")
		opening = records["Job Opening"]
		# an interview for this opening of someone who applied for another
		other, _offer = make_job_offer("hubhr.delother@tbosmart.test", submit=False)
		frappe.db.set_value("Interview", make_interview(other), "job_opening", opening)
		plan = hr.get_hr_delete_plan("Job Opening", opening, acting_user=HR_MANAGER)
		frappe.db.savepoint("before_delete")
		with self.assertRaises(frappe.LinkExistsError):
			hr.act_on_hr_doc("Job Opening", opening, "delete", plan_key=plan["key"], acting_user=HR_MANAGER)
		# what the request does when it fails
		frappe.db.rollback(save_point="before_delete")
		self.assertEqual(self.left(records), set(records))
		self.assertEqual(
			frappe.db.get_value("File", cv, "attached_to_name"), records["Job Applicant"], "the CV stays"
		)
		hr.get_hr_file(frappe.db.get_value("File", cv, "file_url"), acting_user=HR_MANAGER)

	def test_a_hired_applicant_is_kept(self):
		records, _cv = self.hired_for("Delete hired role", "hubhr.delhired@tbosmart.test")
		applicant = records["Job Applicant"]
		frappe.db.set_value("Employee", self.worker, "job_applicant", applicant)
		for doctype in ("Job Applicant", "Job Opening"):
			plan = hr.get_hr_delete_plan(doctype, records[doctype], acting_user=HR_MANAGER)
			self.assertIn(self.worker, plan["blocked"])
			with self.assertRaises(frappe.ValidationError):
				hr.act_on_hr_doc(
					doctype, records[doctype], "delete", plan_key=plan["key"], acting_user=HR_MANAGER
				)
		self.assertEqual(self.left(records), set(records))

	def test_only_who_may_delete_sees_what_would_go(self):
		records, _cv = self.hired_for("Delete forbidden role", "hubhr.delforbidden@tbosmart.test")
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_delete_plan("Job Applicant", records["Job Applicant"], acting_user=SELLER)
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_delete_plan("Employee", self.worker, acting_user=HR_MANAGER)

	def test_files_go_on_the_record_and_come_back_to_hr(self):
		content = make_pdf_bytes()
		made = hr.attach_hr_file(
			"Employee",
			"offer.pdf",
			base64.b64encode(content).decode(),
			name=self.worker,
			acting_user=HR_MANAGER,
		)
		self.assertTrue(made["file_url"].startswith("/private/files/"))
		hr.get_hr_file(made["file_url"], acting_user=HR_MANAGER)
		self.assertEqual(frappe.local.response.filecontent, content)
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_file(made["file_url"], acting_user=SELLER)

	def test_an_employees_photo_is_set_from_the_record_page(self):
		photo = page_fields(hr.get_hr_doc("Employee", self.worker, acting_user=HR_MANAGER))["image"]
		self.assertEqual((photo["fieldtype"], photo["read_only"]), ("Attach Image", 0))
		pixel = (
			"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
		)
		made = hr.attach_hr_file(
			"Employee", "photo.png", pixel, name=self.worker, fieldname="image", acting_user=HR_MANAGER
		)
		page = hr.get_hr_doc("Employee", self.worker, acting_user=HR_MANAGER)
		saved = hr.save_hr_doc({**page["doc"], "image": made["file_url"]}, acting_user=HR_MANAGER)
		self.assertEqual(saved["doc"]["image"], made["file_url"])
		self.assertEqual(frappe.db.get_value("Employee", self.worker, "image"), made["file_url"])

	def test_a_photo_sent_from_the_mobile_app_opens_once_it_is_the_employees(self):
		content = make_image_bytes(size=(7, 5))
		frappe.set_user(WORKER)
		request = people.request_photo_change("me.png", base64.b64encode(content).decode())
		frappe.set_user(HUB)
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_file(request["image"], acting_user=HR_MANAGER)
		# what approving it does
		frappe.db.set_value("Employee", self.worker, "image", request["image"])
		hr.get_hr_file(request["image"], acting_user=HR_MANAGER)
		self.assertEqual(frappe.local.response.filecontent, content)
		self.assertEqual(frappe.local.response.content_type, "image/png")
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_file(request["image"], acting_user=SELLER)

	def test_fetched_values_and_links_go_by_what_the_user_may_read(self):
		values = hr.get_hr_link_values("Employee", self.worker, ["employee_name", "ctc"], acting_user=HR_USER)
		self.assertIn("employee_name", values)
		self.assertNotIn("ctc", values)
		self.assertIsInstance(hr.search_hr_link("Department", "", acting_user=HR_MANAGER), list)
		with self.assertRaises(frappe.PermissionError):
			hr.search_hr_link("Salary Slip", "", acting_user=HR_USER)

	# --- the rest of HRMS (v1.44) --------------------------------------------------------

	def test_every_hr_doctype_opens_as_a_new_record(self):
		for doctype in sorted(hr.MORE_DOCTYPES - hr.PAY_DOCTYPES):
			if not frappe.db.exists("DocType", doctype):
				continue
			if not frappe.has_permission(doctype, "create", user=HR_MANAGER):
				continue
			with self.subTest(doctype=doctype):
				page = hr.get_hr_doc(doctype, acting_user=HR_MANAGER)
				self.assertTrue(page["doc"]["__islocal"])
				self.assertTrue(page_fields(page))
				self.assertEqual(page["methods"], [])

	def test_payroll_records_are_for_salary_roles(self):
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_doc("Payroll Entry", acting_user=HR_USER)
		with self.assertRaises(frappe.PermissionError):
			hr.get_hr_list("Salary Structure", acting_user=HR_USER)
		self.assertTrue(hr.get_hr_doc("Payroll Entry", acting_user=HR_MANAGER)["doc"]["__islocal"])

	def test_an_interview_asks_whether_it_is_online_or_offline(self):
		fields = page_fields(hr.get_hr_doc("Interview", acting_user=HR_MANAGER))
		self.assertEqual(fields["tbo_interview_mode"]["options"].split("\n"), ["", "Online", "Offline"])
		self.assertIn("Online", fields["tbo_meeting_link"]["mandatory_depends_on"])
		self.assertIn("Offline", fields["tbo_interview_place"]["mandatory_depends_on"])

	def test_an_interview_still_to_be_held_moves_without_hrms_emailing(self):
		applicant, _offer = make_job_offer("hubhr.interviewed@tbosmart.test", submit=False)
		name = make_interview(applicant)

		def save(**values):
			doc = hr.get_hr_doc("Interview", name, acting_user=HR_USER)["doc"]
			return hr.save_hr_doc({**doc, **values}, acting_user=HR_USER)["doc"]

		with patch("frappe.sendmail") as sendmail:
			# the page's 09:00 is HRMS's 9:00:00, so the time hasn't changed here
			save(from_time="09:00", tbo_meeting_link="https://meet.example.com/second")
			moved = save(scheduled_on="2027-01-06", from_time="08:15", to_time="08:45")
		sendmail.assert_not_called()
		self.assertEqual(
			(moved["scheduled_on"], moved["from_time"], moved["to_time"], moved["tbo_meeting_link"]),
			("2027-01-06", "8:15:00", "8:45:00", "https://meet.example.com/second"),
		)
		# once held it stays when it was
		save(status="Cleared")
		with self.assertRaises(frappe.CannotChangeConstantError):
			save(from_time="07:00")

	def test_only_the_desk_buttons_listed_can_be_pressed(self):
		leave = frappe.get_all("Leave Application", {"employee": self.worker}, pluck="name")[0]
		with self.assertRaises(frappe.PermissionError):
			hr.run_hr_doc_method("Leave Application", leave, "on_submit", acting_user=HR_MANAGER)
		with self.assertRaises(frappe.PermissionError):
			hr.run_hr_doc_method("Payroll Entry", "anything", "fill_employee_details", acting_user=HR_USER)


def page_fields(page: dict) -> dict:
	"""{fieldname: field} of every field a record page lays out."""
	return {
		f["fieldname"]: f
		for tab in page["tabs"]
		for section in tab["sections"]
		for column in section["columns"]
		for f in column
	}
