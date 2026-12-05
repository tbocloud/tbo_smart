"""An employee's HR records are theirs (tbo_smart/hr_access.py): through the desk lists,
/api/resource and the mobile app, a plain employee reads only their own salary slips, expense
claims, advances, leave and check-ins. Their manager reads their reports' (not their salary),
a named approver what they approve, HR everything as before."""

import frappe
import frappe.client
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_months, get_first_day, nowdate

from tbo_smart.api.mobile import ess
from tbo_smart.test_utils import (
	make_employee_advance,
	make_leave_application,
	make_leave_type,
	make_salary_slip_record,
	make_staff,
	make_user,
)

ME = "hra.me@tbosmart.test"
COLLEAGUE = "hra.colleague@tbosmart.test"
MANAGER = "hra.manager@tbosmart.test"
APPROVER = "hra.approver@tbosmart.test"
HR = "hra.hr@tbosmart.test"
NOBODY = "hra.nobody@tbosmart.test"

DOCTYPES = ("Salary Slip", "Leave Application", "Employee Advance")


def remove_user_permissions(*users):
	"""A site that never made Employee User Permissions: the hooks alone must hold."""
	frappe.db.delete("User Permission", {"user": ("in", users), "allow": "Employee"})
	frappe.clear_cache()


class TestHrAccess(FrappeTestCase):
	# the records are made once for the class: FrappeTestCase rolls back only after the last
	# test, so making them in setUp made the same leave again for every test (OverlapError)
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		cls.manager = make_staff(MANAGER)
		make_user(APPROVER, ["Employee", "Leave Approver"])
		cls.me = make_staff(ME, reports_to=cls.manager)
		cls.colleague = make_staff(COLLEAGUE, reports_to=cls.manager)
		make_staff(HR, ["HR Manager"])
		make_user(NOBODY, ["Employee"])
		# HR too: ERPNext gives every linked Employee's user an Employee User Permission, which
		# would narrow HR's lists to their own records and hide what this test says HR reads
		remove_user_permissions(ME, COLLEAGUE, MANAGER, APPROVER, HR, NOBODY)
		leave_type = make_leave_type()
		month = get_first_day(add_months(nowdate(), -1))
		cls.records = {
			cls.me: {
				"Salary Slip": make_salary_slip_record(cls.me, month),
				"Leave Application": make_leave_application(cls.me, leave_type, 11, approver=APPROVER),
				"Employee Advance": make_employee_advance(cls.me),
			},
			cls.colleague: {
				"Salary Slip": make_salary_slip_record(cls.colleague, month),
				"Leave Application": make_leave_application(cls.colleague, leave_type, 12),
				"Employee Advance": make_employee_advance(cls.colleague),
			},
		}

	def setUp(self):
		frappe.set_user("Administrator")

	def tearDown(self):
		frappe.set_user("Administrator")

	def visible(self, user, doctype):
		"""What the user's list shows: nothing at all when they may not read the doctype."""
		frappe.set_user(user)
		try:
			return set(frappe.get_list(doctype, pluck="name", limit_page_length=0))
		except frappe.PermissionError:
			# ERPNext takes the Employee role away from a user with no Employee
			# (validate_employee_role), so NOBODY may be refused the doctype outright
			return set()
		finally:
			frappe.set_user("Administrator")

	def can_read(self, user, doctype, name):
		return frappe.has_permission(doctype, "read", frappe.get_doc(doctype, name), user=user)

	def test_an_employee_lists_and_opens_only_their_own(self):
		for doctype in DOCTYPES:
			mine, theirs = self.records[self.me][doctype], self.records[self.colleague][doctype]
			seen = self.visible(ME, doctype)
			self.assertIn(mine, seen, doctype)
			self.assertNotIn(theirs, seen, doctype)
			self.assertTrue(self.can_read(ME, doctype, mine), doctype)
			self.assertFalse(self.can_read(ME, doctype, theirs), doctype)

	def test_the_rest_api_refuses_a_colleagues_record(self):
		frappe.set_user(ME)
		for doctype in DOCTYPES:
			with self.assertRaises(frappe.PermissionError, msg=doctype):
				frappe.client.get(doctype, self.records[self.colleague][doctype])

	def test_the_app_shows_only_their_own(self):
		frappe.set_user(ME)
		slips = {row["name"] for row in ess.get_salary_slips()["data"]}
		self.assertEqual(slips, {self.records[self.me]["Salary Slip"]})
		leave = {row["name"] for row in ess.get_leave_applications()["data"]}
		self.assertEqual(leave, {self.records[self.me]["Leave Application"]})
		with self.assertRaises(frappe.PermissionError):
			frappe.local.response = frappe._dict()
			ess.download_salary_slip(self.records[self.colleague]["Salary Slip"])

	def test_a_manager_reads_their_reports_work_but_not_their_salary(self):
		for doctype in ("Leave Application", "Employee Advance"):
			seen = self.visible(MANAGER, doctype)
			self.assertIn(self.records[self.me][doctype], seen, doctype)
			self.assertIn(self.records[self.colleague][doctype], seen, doctype)
		self.assertFalse(
			self.visible(MANAGER, "Salary Slip") & {r["Salary Slip"] for r in self.records.values()}
		)
		self.assertFalse(self.can_read(MANAGER, "Salary Slip", self.records[self.me]["Salary Slip"]))

	def test_a_named_approver_reads_what_they_approve_only(self):
		seen = self.visible(APPROVER, "Leave Application")
		self.assertIn(self.records[self.me]["Leave Application"], seen)
		self.assertNotIn(self.records[self.colleague]["Leave Application"], seen)

	def test_a_shared_advance_reaches_its_approver(self):
		advance = self.records[self.colleague]["Employee Advance"]
		self.assertFalse(self.can_read(APPROVER, "Employee Advance", advance))
		frappe.share.add_docshare(
			"Employee Advance", advance, APPROVER, write=1, submit=1, flags={"ignore_share_permission": True}
		)
		self.assertIn(advance, self.visible(APPROVER, "Employee Advance"))
		self.assertTrue(self.can_read(APPROVER, "Employee Advance", advance))

	def test_hr_reads_everyone_as_before(self):
		for doctype in DOCTYPES:
			seen = self.visible(HR, doctype)
			for records in self.records.values():
				self.assertIn(records[doctype], seen, doctype)

	def test_a_user_without_an_employee_sees_nothing(self):
		for doctype in DOCTYPES:
			self.assertFalse(self.visible(NOBODY, doctype) & {r[doctype] for r in self.records.values()})
