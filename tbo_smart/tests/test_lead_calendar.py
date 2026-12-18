"""The hub's lead calendar (hub_leads.get_lead_calendar): the follow-ups and meetings of the
leads a person may see, day by day."""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, nowdate

from tbo_smart.api import hub_leads as hub
from tbo_smart.test_utils import (
	delete_lead_meetings,
	delete_sales_records,
	disable_sales_hierarchy,
	make_lead,
	make_lead_meeting,
	make_lead_task,
	make_user,
)

HUB = "calendar.hub@tbosmart.test"
BDE = "calendar.bde@tbosmart.test"
BDE2 = "calendar.bde2@tbosmart.test"
MANAGER = "calendar.manager@tbosmart.test"
OWNERS = (BDE, BDE2)


def day(offset: int):
	return getdate(add_days(nowdate(), offset))


class TestLeadCalendar(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		for user in OWNERS:
			make_user(user, ["Sales User"])
		make_user(MANAGER, ["Sales Manager"])

	def setUp(self):
		frappe.set_user("Administrator")
		self.clean()
		disable_sales_hierarchy(OWNERS)
		self.mine = make_lead(BDE, "Calendar Mine", company_name="Mine Calendar Co")
		self.theirs = make_lead(BDE2, "Calendar Theirs", company_name="Their Calendar Co")
		make_lead_task(self.mine, day(2), BDE)
		make_lead_task(self.mine, day(4), BDE)  # only the earliest open one counts
		make_lead_task(self.theirs, day(3), BDE2)
		self.meeting = make_lead_meeting(self.mine, f"{day(5)} 10:30:00")
		self.held_by_me = make_lead_meeting(self.theirs, f"{day(6)} 15:00:00", bde=BDE)
		self.cancelled = make_lead_meeting(self.mine, f"{day(5)} 16:00:00")
		frappe.db.set_value("TBO Lead Meeting", self.cancelled, "status", "Cancelled")
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")
		self.clean()

	def clean(self):
		leads = frappe.get_all("Lead", filters={"lead_owner": ("in", OWNERS)}, pluck="name")
		delete_lead_meetings(leads)
		delete_sales_records(OWNERS)

	def calendar(self, start=0, end=10, **params):
		return hub.get_lead_calendar(str(day(start)), str(day(end)), acting_user=BDE, **params)

	def test_follow_ups_and_meetings_in_the_days(self):
		answer = self.calendar()
		follow_ups = {row["lead"]: row["date"] for row in answer["follow_ups"]}
		self.assertEqual(follow_ups[self.mine], day(2))
		meetings = {row["name"]: row for row in answer["meetings"]}
		self.assertIn(self.meeting, meetings)
		self.assertNotIn(self.cancelled, meetings)
		row = meetings[self.meeting]
		self.assertEqual(row["lead"], self.mine)
		self.assertEqual(row["lead_name"], "Calendar Mine")
		self.assertEqual(row["company_name"], "Mine Calendar Co")
		self.assertIn("scheduled_at", row)

	def test_mine_keeps_their_leads_and_the_meetings_they_hold(self):
		answer = self.calendar(mine=1)
		self.assertEqual([row["lead"] for row in answer["follow_ups"]], [self.mine])
		names = {row["name"] for row in answer["meetings"]}
		self.assertIn(self.meeting, names)
		if frappe.has_permission("Lead", "read", self.theirs, user=BDE):
			self.assertIn(self.held_by_me, names)

	def test_one_owner(self):
		# a manager picks one person's leads (the integration user never acts for itself)
		answer = hub.get_lead_calendar(str(day(0)), str(day(10)), owner=BDE2, acting_user=MANAGER)
		self.assertEqual([row["lead"] for row in answer["follow_ups"]], [self.theirs])
		self.assertEqual([row["name"] for row in answer["meetings"]], [self.held_by_me])

	def test_days_outside_are_left_out(self):
		answer = self.calendar(20, 30)
		self.assertEqual((answer["follow_ups"], answer["meetings"]), ([], []))

	def test_the_range_is_checked(self):
		with self.assertRaises(frappe.ValidationError):
			self.calendar(5, 1)
		with self.assertRaises(frappe.ValidationError):
			self.calendar(0, hub.MAX_CALENDAR_DAYS)
