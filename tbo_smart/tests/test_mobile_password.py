"""Password sign-in on an ERP site (tbo_smart/api/mobile/password.py): Frappe's own password
check, the OAuth Client's Allowed Roles, and a refresh token that re-checks and rotates."""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime
from frappe.utils.password import update_password

from tbo_smart.api.mobile import password
from tbo_smart.test_utils import bearer_token_is_valid, make_oauth_client, make_staff, make_user

STAFF = "pwd.staff@tbosmart.test"
OUTSIDER = "pwd.outsider@tbosmart.test"
PASSWORD = "Tbo-Smart-Test-Pass-91!"


class TestMobilePassword(FrappeTestCase):
	def setUp(self):
		self.client = make_oauth_client(["Employee"])
		frappe.db.set_single_value("TBO Smart Settings", "oauth_client", self.client)
		frappe.db.set_single_value("System Settings", "disable_user_pass_login", 0)
		frappe.db.set_single_value("System Settings", "allow_consecutive_login_attempts", 0)
		make_staff(STAFF)
		update_password(STAFF, PASSWORD)
		# Frappe's lockout counts per IP too; a request always has one
		self.previous_ip = getattr(frappe.local, "request_ip", None)
		frappe.local.request_ip = "127.0.0.1"
		frappe.set_user("Guest")

	def tearDown(self):
		frappe.local.request_ip = self.previous_ip
		frappe.set_user("Administrator")

	def login(self, email=STAFF, pwd=PASSWORD):
		return password.login_with_password(email, pwd)["data"]

	def test_the_right_password_gives_a_usable_token_and_a_refresh_token(self):
		data = self.login(email=STAFF.upper())
		self.assertEqual(data["user"], STAFF)
		self.assertTrue(data["refresh_token"])
		self.assertTrue(bearer_token_is_valid(data["access_token"]))

	def test_a_wrong_password_is_refused(self):
		with self.assertRaises(frappe.AuthenticationError):
			self.login(pwd="not-it")

	def test_a_user_without_an_allowed_role_is_forbidden(self):
		frappe.set_user("Administrator")
		make_user(OUTSIDER)
		update_password(OUTSIDER, PASSWORD)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			self.login(email=OUTSIDER)

	def test_the_sites_password_switch_turns_it_off(self):
		frappe.db.set_single_value("System Settings", "disable_user_pass_login", 1)
		with self.assertRaises(frappe.PermissionError):
			self.login()

	def test_refresh_rotates_and_works_once(self):
		first = self.login()
		second = password.refresh_password_session(first["refresh_token"])["data"]
		self.assertNotEqual(second["refresh_token"], first["refresh_token"])
		self.assertTrue(bearer_token_is_valid(second["access_token"]))
		self.assertFalse(bearer_token_is_valid(first["access_token"]))
		with self.assertRaises(frappe.AuthenticationError):
			password.refresh_password_session(first["refresh_token"])

	def test_refresh_refuses_an_idle_session_and_a_disabled_user(self):
		data = self.login()
		frappe.db.set_value(
			"OAuth Bearer Token", data["access_token"], "creation", add_days(now_datetime(), -31)
		)
		with self.assertRaises(frappe.AuthenticationError):
			password.refresh_password_session(data["refresh_token"])
		data = self.login()
		frappe.db.set_value("User", STAFF, "enabled", 0)
		self.addCleanup(frappe.db.set_value, "User", STAFF, "enabled", 1)
		with self.assertRaises(frappe.PermissionError):
			password.refresh_password_session(data["refresh_token"])
