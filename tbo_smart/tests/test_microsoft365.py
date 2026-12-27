from unittest.mock import patch

import erpnext
import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, today

from tbo_smart import microsoft365
from tbo_smart.api import microsoft365 as api
from tbo_smart.test_utils import (
	TEST_M365_SKU_ID,
	FakeGraph,
	disable_microsoft365,
	enable_microsoft365,
	make_company,
	make_m365_employee,
	make_user,
)

HR = "m365.hr@tbosmart.test"
HR_USER = "m365.hruser@tbosmart.test"
ADMIN = "m365.admin@tbosmart.test"
NEW_HIRE = "m365.jane@tbosmart.test"
UPN = "jane@teambackoffice.com"


class TestMicrosoft365(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HR, ["HR Manager"])
		make_user(HR_USER, ["HR User"])
		make_user(ADMIN, ["System Manager"])

	def setUp(self):
		frappe.set_user("Administrator")
		enable_microsoft365()
		self.department = frappe.db.get_value(
			"Department", {"is_group": 0, "company": erpnext.get_default_company()}
		)
		self.employee = make_m365_employee(NEW_HIRE, "Jane", "Doe Smith", department=self.department)

	def tearDown(self):
		frappe.set_user("Administrator")
		disable_microsoft365()

	def create(self, graph: FakeGraph, username: str = "jane", user: str = HR) -> dict:
		frappe.set_user(user)
		try:
			with graph.patched():
				return api.create_m365_account(self.employee, username)
		finally:
			frappe.set_user("Administrator")

	def employee_values(self) -> frappe._dict:
		return frappe.db.get_value(
			"Employee",
			self.employee,
			["company_email", microsoft365.USER_ID_FIELD, microsoft365.STATUS_FIELD],
			as_dict=True,
		)

	def test_creates_the_account_with_business_basic(self):
		graph = FakeGraph()
		result = self.create(graph)

		self.assertEqual(
			graph.paths(),
			[
				"/users/jane@teambackoffice.com?$select=id",
				"/directory/deletedItems/microsoft.graph.user?$select=id,userPrincipalName,mail,deletedDateTime",
				"/subscribedSkus",
				"/users",
				"/users/new-user-id/assignLicense",
			],
		)
		body = graph.calls[3][2]
		self.assertEqual(body["userPrincipalName"], UPN)
		self.assertEqual(body["mailNickname"], "jane")
		self.assertEqual(body["displayName"], "Jane Doe Smith")
		self.assertEqual(body["usageLocation"], "IN")
		self.assertEqual(body["employeeId"], self.employee)
		self.assertTrue(body["passwordProfile"]["forceChangePasswordNextSignIn"])
		if self.department:
			# ERPNext's " - ABC" company suffix is dropped
			self.assertEqual(body["department"], self.department.rsplit(" - ", 1)[0])
		self.assertNotIn("jobTitle", body)
		self.assertEqual(graph.calls[4][2]["addLicenses"], [{"skuId": TEST_M365_SKU_ID, "disabledPlans": []}])

		password = result["temporary_password"]
		self.assertEqual(result["upn"], UPN)
		self.assertTrue(result["licensed"])
		self.assertFalse(result["grace_seat"])
		self.assertEqual(len(password), microsoft365.PASSWORD_LENGTH)
		self.assertEqual(
			self.employee_values(),
			{"company_email": UPN, "tbo_m365_user_id": "new-user-id", "tbo_m365_status": "Active"},
		)
		# the password is shown once and kept nowhere
		comments = frappe.get_all(
			"Comment", filters={"reference_name": self.employee}, pluck="content", ignore_permissions=True
		)
		self.assertTrue(any(UPN in (c or "") for c in comments))
		self.assertFalse(any(password in (c or "") for c in comments))
		self.assertNotIn(password, frappe.as_json(frappe.get_doc("Employee", self.employee).as_dict()))

	def test_a_taken_username_stops_before_anything_is_made_and_suggests_initials(self):
		graph = FakeGraph(users=[UPN])
		with self.assertRaises(microsoft365.Microsoft365Error) as raised:
			self.create(graph)
		self.assertIn("jane.ds", str(raised.exception))
		self.assertEqual(graph.paths("POST"), [])
		self.assertIsNone(self.employee_values().tbo_m365_user_id)

	def test_a_deleted_account_with_the_username_must_be_restored(self):
		deleted = {
			"id": "d1",
			"userPrincipalName": "0123456789abcdef0123456789abcdef" + UPN,
			"mail": None,
			"deletedDateTime": "2026-12-20T10:00:00Z",
		}
		graph = FakeGraph(deleted=[deleted])
		with self.assertRaises(microsoft365.Microsoft365Error) as raised:
			self.create(graph)
		self.assertIn("2026-12-20", str(raised.exception))
		self.assertEqual(graph.paths("POST"), [])

	def test_no_free_seat_stops_hr_before_anything_is_made(self):
		# TBO's tenant on 2026-12-26: 56 seats, 60 in a grace period, 116 used
		graph = FakeGraph(seats=(56, 60, 116))
		with self.assertRaises(microsoft365.Microsoft365Error) as raised:
			self.create(graph)
		self.assertIn("No free Business Basic license", str(raised.exception))
		self.assertEqual(graph.paths("POST"), [])

	def test_a_seat_in_a_grace_period_is_used_and_said(self):
		result = self.create(FakeGraph(seats=(56, 60, 115)))
		self.assertTrue(result["licensed"])
		self.assertTrue(result["grace_seat"])

	def test_a_license_that_fails_leaves_the_account_pending_then_refresh_marks_it_active(self):
		graph = FakeGraph(assign_statuses=[400])
		result = self.create(graph)
		self.assertFalse(result["licensed"])
		self.assertEqual(result["license_error"], "License error 400")
		self.assertEqual(self.employee_values().tbo_m365_status, "License pending")

		frappe.set_user(HR)
		with graph.patched():
			self.assertEqual(api.refresh_m365_status(self.employee), "License pending")
			graph.licensed = True  # IT assigned it in the admin center
			self.assertEqual(api.refresh_m365_status(self.employee), "Active")
		frappe.set_user("Administrator")
		self.assertEqual(self.employee_values().tbo_m365_status, "Active")

	def test_a_new_user_not_visible_yet_is_retried(self):
		graph = FakeGraph(assign_statuses=[404, 404])
		result = self.create(graph)
		self.assertTrue(result["licensed"])
		self.assertEqual(len([p for p in graph.paths("POST") if p.endswith("/assignLicense")]), 3)

	def test_throttling_is_waited_out_and_an_expired_token_renewed(self):
		graph = FakeGraph()
		graph.throttle = True
		result = self.create(graph)
		self.assertTrue(result["licensed"])
		graph.sleep.assert_any_call(3)

		frappe.cache.delete_keys("tbo_m365_token")
		# made again: the employee has an account now
		self.employee = make_m365_employee(NEW_HIRE, "Jane", "Doe Smith", department=self.department)
		graph = FakeGraph(assign_statuses=[400])
		self.create(graph)
		graph.expire = True
		frappe.set_user(HR)
		with graph.patched():
			api.refresh_m365_status(self.employee)
		frappe.set_user("Administrator")
		self.assertEqual(graph.tokens, 2)  # the 401 got a new token

	def test_the_token_is_cached(self):
		graph = FakeGraph(assign_statuses=[400])
		self.create(graph)
		frappe.set_user(HR)
		with graph.patched():
			api.refresh_m365_status(self.employee)
		frappe.set_user("Administrator")
		self.assertEqual(graph.tokens, 1)

	def test_only_hr_manager_creates(self):
		# frappe.only_for lets everyone through while in_test is set
		with patch.dict(frappe.local.flags, {"in_test": False}):
			for user in (HR_USER, ADMIN):
				with self.subTest(user=user), self.assertRaises(frappe.PermissionError):
					self.create(FakeGraph(), user=user)

	def test_who_sees_what(self):
		frappe.set_user(HR)
		account = api.get_m365_account(self.employee)
		self.assertTrue(account["can_create"])
		self.assertEqual(account["suggestion"], "jane")
		self.assertEqual(account["domain"], "teambackoffice.com")
		frappe.set_user(HR_USER)
		self.assertIsNone(api.get_m365_account(self.employee))
		frappe.set_user("Administrator")
		disable_microsoft365()
		frappe.set_user(HR)
		self.assertIsNone(api.get_m365_account(self.employee))

	def test_usernames_microsoft_refuses_are_refused_first(self):
		for username in ("jane.", ".jane", "jane..doe", "jane doe", "jane@x.com", "a" * 65):
			with self.subTest(username=username), self.assertRaises(frappe.ValidationError):
				self.create(FakeGraph(), username=username)
		result = self.create(FakeGraph(), username="  Jane.Doe_1 ")
		self.assertEqual(result["upn"], "jane.doe_1@teambackoffice.com")

	def test_one_account_per_employee_active_only_and_the_company_limit(self):
		self.create(FakeGraph())
		with self.assertRaises(frappe.ValidationError):
			self.create(FakeGraph(), username="jane2")

		left = make_m365_employee("m365.left@tbosmart.test", "Left", status="Left", relieving_date=today())
		frappe.set_user(HR)
		with FakeGraph().patched(), self.assertRaises(frappe.ValidationError):
			api.create_m365_account(left, "left")
		frappe.set_user("Administrator")

		other = make_company("TBO M365 Other", "TMO")
		enable_microsoft365(m365_company=other)
		self.employee = make_m365_employee(NEW_HIRE, "Jane")
		with self.assertRaises(frappe.ValidationError):
			self.create(FakeGraph())

	def test_settings_refuse_wrong_values(self):
		settings = frappe.get_doc("TBO Smart Settings")
		settings.enable_m365_accounts = 1
		settings.m365_tenant_id = "common"
		self.assertRaises(frappe.ValidationError, settings.save)
		settings.reload()
		settings.m365_usage_location = "India"
		self.assertRaises(frappe.ValidationError, settings.save)
		settings.reload()
		settings.m365_domain = "@teambackoffice.com"
		self.assertRaises(frappe.ValidationError, settings.save)
		settings.reload()
		settings.m365_usage_location = " in "
		settings.save()
		self.assertEqual(settings.m365_usage_location, "IN")

	def test_system_managers_hear_before_the_secret_expires(self):
		def reminders():
			return frappe.db.count(
				"Notification Log", {"for_user": ADMIN, "document_type": "TBO Smart Settings"}
			)

		frappe.db.delete("Notification Log", {"for_user": ADMIN, "document_type": "TBO Smart Settings"})
		enable_microsoft365(m365_secret_expires_on=add_days(today(), 8))
		microsoft365.remind_secret_expiry()
		self.assertEqual(reminders(), 0)
		enable_microsoft365(m365_secret_expires_on=add_days(today(), 7))
		microsoft365.remind_secret_expiry()
		self.assertEqual(reminders(), 1)
