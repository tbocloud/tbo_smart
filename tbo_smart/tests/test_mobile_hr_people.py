"""HR policies, the org chart, the team leave calendar, photo changes and customer visits
(contract docs/tbo-smart-api-ess-crm.md §11, v1.13)."""

import base64
import struct
import zlib

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_to_date, getdate, now_datetime, nowdate

from tbo_smart.api.mobile import ess, hr_policy, manager, people, visits
from tbo_smart.hr_policy import notify_policy, run_policy_notifications
from tbo_smart.test_utils import (
	make_lead,
	make_leave_allocation,
	make_leave_application,
	make_leave_type,
	make_staff,
)

STAFF = "hrp.staff@tbosmart.test"
LEAD = "hrp.lead@tbosmart.test"
REPORT = "hrp.report@tbosmart.test"
HR = "hrp.hr@tbosmart.test"
SALES = "hrp.sales@tbosmart.test"


def png_pixel() -> str:
	"""A real 1x1 PNG, as the app sends it (base64)."""

	def chunk(kind: bytes, data: bytes) -> bytes:
		return (
			struct.pack(">I", len(data))
			+ kind
			+ data
			+ struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
		)

	header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
	png = (
		b"\x89PNG\r\n\x1a\n"
		+ chunk(b"IHDR", header)
		+ chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
		+ chunk(b"IEND", b"")
	)
	return base64.b64encode(png).decode()


PIXEL = png_pixel()


def make_policy(company: str, title: str = "Leave Policy", department: str | None = None, **fields):
	frappe.set_user("Administrator")
	policy = frappe.get_doc(
		{
			"doctype": "TBO HR Policy",
			"title": title,
			"company": company,
			"department": department,
			"posting_date": fields.pop("posting_date", nowdate()),
			"policy": "<p>Every employee gets 18 days.</p>",
			**fields,
		}
	)
	policy.insert()
	policy.submit()
	return policy


class TestHRPolicies(FrappeTestCase):
	def setUp(self):
		self.lead = make_staff(LEAD)
		self.staff = make_staff(STAFF)
		self.company = frappe.db.get_value("Employee", self.staff, "company")
		frappe.db.delete("TBO HR Policy Acknowledgement")
		frappe.db.delete("TBO HR Policy")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_my_company_policy_waits_for_me_and_is_acknowledged_once(self):
		policy = make_policy(self.company)
		frappe.set_user(STAFF)
		rows = hr_policy.get_policies()
		self.assertEqual([r["id"] for r in rows], [policy.name])
		self.assertTrue(rows[0]["pending"])
		self.assertIn("18 days", hr_policy.get_policy(policy.name)["text"])

		done = hr_policy.acknowledge_policy(policy.name, device="test")
		self.assertFalse(done["pending"])
		self.assertTrue(done["acknowledged_on"])
		with self.assertRaises(frappe.DuplicateEntryError):
			hr_policy.acknowledge_policy(policy.name)

		frappe.set_user("Administrator")
		policy.reload()
		self.assertEqual(policy.acknowledged_count, 1)
		# the lead (and anyone else in the company) still has to
		self.assertGreaterEqual(policy.pending_count, 1)

	def test_a_future_or_other_department_policy_is_not_mine(self):
		future = make_policy(self.company, "Later", posting_date=add_days(nowdate(), 5))
		other_department = frappe.get_all("Department", filters={"is_group": 0}, pluck="name", limit=1)
		frappe.db.set_value("Employee", self.staff, "department", None)
		hidden = (
			make_policy(self.company, "Other team", department=other_department[0])
			if other_department
			else None
		)
		frappe.set_user(STAFF)
		ids = [r["id"] for r in hr_policy.get_policies()]
		self.assertNotIn(future.name, ids)
		with self.assertRaises(frappe.DoesNotExistError):
			hr_policy.get_policy(future.name)
		if hidden:
			self.assertNotIn(hidden.name, ids)

	def test_employees_are_alerted_and_reminded(self):
		policy = make_policy(self.company, reminder_after_days=1)
		frappe.db.delete("Notification Log", {"document_type": "TBO HR Policy"})
		self.assertGreaterEqual(notify_policy(policy.name), 2)
		self.assertTrue(
			frappe.db.exists("Notification Log", {"for_user": STAFF, "document_name": policy.name})
		)
		frappe.set_user(STAFF)
		hr_policy.acknowledge_policy(policy.name)
		frappe.set_user("Administrator")

		# one reminder after the days, to those still pending only
		frappe.db.set_value("TBO HR Policy", policy.name, "notified_on", add_to_date(now_datetime(), days=-2))
		frappe.db.delete("Notification Log", {"document_type": "TBO HR Policy"})
		run_policy_notifications()
		self.assertFalse(
			frappe.db.exists("Notification Log", {"for_user": STAFF, "document_name": policy.name})
		)
		self.assertTrue(
			frappe.db.exists("Notification Log", {"for_user": LEAD, "document_name": policy.name})
		)
		self.assertTrue(frappe.db.get_value("TBO HR Policy", policy.name, "reminded_on"))

	def test_an_amendment_is_a_new_version(self):
		policy = make_policy(self.company)
		policy.cancel()
		amended = frappe.copy_doc(policy)
		amended.docstatus = 0
		amended.amended_from = policy.name
		amended.insert()
		self.assertEqual(amended.version, 2)


class TestOrgChartAndPhotos(FrappeTestCase):
	def setUp(self):
		self.lead = make_staff(LEAD)
		self.staff = make_staff(STAFF)
		self.report = make_staff(REPORT)
		self.hr = make_staff(HR, ["HR Manager"])
		frappe.db.set_value("Employee", self.staff, "reports_to", self.lead)
		frappe.db.set_value("Employee", self.report, "reports_to", self.staff)
		frappe.db.set_value("Employee", self.lead, "reports_to", None)
		frappe.db.delete("TBO Photo Change Request")

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_an_employee_sees_their_line_and_the_people_below(self):
		frappe.set_user(STAFF)
		chart = people.get_org_chart()
		self.assertEqual(chart["scope"], "own")
		self.assertEqual(chart["node"]["id"], self.staff)
		self.assertIn(self.lead, [n["id"] for n in chart["chain"]])
		self.assertEqual([n["id"] for n in chart["children"]], [self.report])
		self.assertEqual(people.get_org_chart(root=self.report)["node"]["id"], self.report)
		# a manager above me is in my chain, but I can't open their team
		with self.assertRaises(frappe.DoesNotExistError):
			people.get_org_chart(root=self.lead)
		self.assertIn(self.report, [n["id"] for n in people.search_org_chart("hrp.report")])
		self.assertEqual(people.search_org_chart("hrp.lead"), [])

	def test_hr_sees_the_whole_company(self):
		frappe.set_user(HR)
		chart = people.get_org_chart()
		self.assertEqual(chart["scope"], "company")
		self.assertIsNone(chart["node"])
		self.assertIn(self.lead, [n["id"] for n in chart["children"]])
		opened = people.get_org_chart(root=self.lead)
		self.assertIn(self.staff, [n["id"] for n in opened["children"]])

	def test_a_new_photo_waits_for_hr(self):
		frappe.set_user(STAFF)
		request = people.request_photo_change("me.png", PIXEL)
		self.assertEqual(request["status"], "Pending")
		self.assertEqual(ess.get_me()["photo_request"]["id"], request["id"])

		frappe.set_user(HR)
		# an older app doesn't ask for photos, and can't show them
		self.assertNotIn("photo", [r["kind"] for r in manager.get_approvals()])
		rows = [r for r in manager.get_approvals(include_photos=1) if r["kind"] == "photo"]
		self.assertEqual([r["ref"] for r in rows], [request["id"]])
		with self.assertRaises(frappe.ValidationError):
			manager.decide_approval("photo", request["id"], approve=0)
		manager.decide_approval("photo", request["id"], approve=1)

		self.assertEqual(frappe.db.get_value("Employee", self.staff, "image"), request["image"])
		frappe.set_user(STAFF)
		self.assertIsNone(ess.get_me()["photo_request"])

	def test_a_photo_must_be_an_image(self):
		frappe.set_user(STAFF)
		with self.assertRaises(frappe.ValidationError):
			people.request_photo_change("me.exe", PIXEL)
		with self.assertRaises(frappe.ValidationError):
			people.request_photo_change("me.png", "not base64!")


class TestTeamLeaveCalendar(FrappeTestCase):
	def setUp(self):
		self.approver = LEAD
		make_staff(LEAD, ["Leave Approver"])
		self.staff = make_staff(STAFF)
		frappe.db.set_value("Employee", self.staff, "leave_approver", LEAD)
		self.leave_type = make_leave_type()
		make_leave_allocation(self.staff, self.leave_type)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_the_approver_sees_the_leave_they_approve(self):
		name = make_leave_application(self.staff, self.leave_type, days_ahead=3, approver=LEAD)
		day = getdate(add_days(nowdate(), 3))
		frappe.set_user(LEAD)
		rows = people.get_team_leave_calendar(day.year, day.month)
		row = next(r for r in rows if r["id"] == name)
		self.assertTrue(row["can_decide"])
		self.assertEqual(row["status"], "Open")


class TestCustomerVisits(FrappeTestCase):
	def setUp(self):
		make_staff(SALES, ["Sales User"])
		self.lead = make_lead(SALES, "Visit Lead", company_name="Visit Co")
		frappe.db.delete("TBO Customer Visit", {"user": SALES})

	def tearDown(self):
		frappe.set_user("Administrator")

	def check_in(self):
		return visits.check_in_visit(
			"Lead", self.lead, "Demo", "visit.png", PIXEL, latitude=10.0159, longitude=76.3419, accuracy=8
		)

	def test_check_in_with_a_photo_then_check_out(self):
		frappe.set_user(SALES)
		visit = self.check_in()
		self.assertEqual(visit["status"], "In Progress")
		self.assertEqual(visit["party_name"], "Visit Co")
		self.assertEqual(visits.get_active_visit()["id"], visit["id"])
		self.assertTrue(frappe.db.get_value("TBO Customer Visit", visit["id"], "check_in_photo"))
		with self.assertRaises(frappe.ValidationError):
			self.check_in()

		done = visits.check_out_visit(
			visit["id"], "Interested", notes="Wants pricing", next_follow_up=add_days(nowdate(), 3)
		)
		self.assertEqual(done["status"], "Completed")
		self.assertIsNotNone(done["duration_minutes"])
		# checked out with the GPS off: no point, not 0,0
		self.assertIsNone(done["check_out"]["latitude"])
		self.assertIsNone(visits.get_active_visit())
		with self.assertRaises(frappe.ValidationError):
			visits.check_out_visit(visit["id"], "Interested")

	def test_a_photo_and_a_location_are_needed(self):
		frappe.set_user(SALES)
		with self.assertRaises(frappe.ValidationError):
			visits.check_in_visit("Lead", self.lead, "Demo", "visit.png", "", latitude=10, longitude=76)
		with self.assertRaises(frappe.ValidationError):
			visits.check_in_visit("Lead", self.lead, "Demo", "visit.png", PIXEL)

	def test_a_visit_left_open_closes_itself(self):
		frappe.set_user(SALES)
		visit = self.check_in()
		frappe.set_user("Administrator")
		frappe.db.set_value(
			"TBO Customer Visit", visit["id"], "check_in_time", add_to_date(now_datetime(), days=-1)
		)
		visits.close_forgotten_visits()
		self.assertEqual(frappe.db.get_value("TBO Customer Visit", visit["id"], "status"), "Auto-closed")
