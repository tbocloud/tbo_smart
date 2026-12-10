"""Handing a lead over to another lead department (tbo_smart/sales/handover.py): who may, to whom,
the reason, the flag a manager filters by and the follow-ups that move with the lead."""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import today

from tbo_smart.api import hub_leads as hub
from tbo_smart.test_utils import (
	delete_lead_departments,
	delete_sales_records,
	disable_sales_hierarchy,
	make_lead,
	make_lead_department,
	make_user,
)

OWNER = "handover.owner@tbosmart.test"
COLLEAGUE = "handover.colleague@tbosmart.test"
HEAD = "handover.head@tbosmart.test"
TO_HEAD = "handover.tohead@tbosmart.test"
TO_MEMBER = "handover.tomember@tbosmart.test"
MANAGER = "handover.manager@tbosmart.test"
PEOPLE = (OWNER, COLLEAGUE, HEAD, TO_HEAD, TO_MEMBER, MANAGER)
FROM = "TBO Test Handover From"
TO = "TBO Test Handover To"


class TestLeadHandover(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for user in (OWNER, COLLEAGUE, HEAD, TO_HEAD, TO_MEMBER):
			make_user(user, ["Sales User"])
		make_user(MANAGER, ["Sales Manager"])

	def setUp(self):
		frappe.set_user("Administrator")
		delete_sales_records(PEOPLE)
		delete_lead_departments((FROM, TO))
		disable_sales_hierarchy(PEOPLE)
		make_lead_department(FROM, heads=[HEAD], members=[OWNER, COLLEAGUE])
		make_lead_department(TO, "Content / Digital Marketing", heads=[TO_HEAD], members=[TO_MEMBER])
		self.lead = make_lead(OWNER, "Handover Lead", tbo_department=FROM)

	def tearDown(self):
		frappe.set_user("Administrator")
		delete_sales_records(PEOPLE)
		delete_lead_departments((FROM, TO))

	def hand_over(self, user, owner=TO_MEMBER, reason="Needs the digital team", department=TO):
		return hub.handover_lead(self.lead, department, owner, reason, acting_user=user)

	def test_the_owner_hands_it_over_and_it_is_flagged(self):
		self.hand_over(OWNER)
		lead = frappe.get_doc("Lead", self.lead)
		self.assertEqual(lead.tbo_department, TO)
		self.assertEqual(lead.lead_owner, TO_MEMBER)
		self.assertEqual(lead.tbo_lead_type, "Content / Digital Marketing")
		self.assertEqual(lead.tbo_handed_over, 1)
		self.assertEqual(lead.tbo_handed_over_from, FROM)
		self.assertEqual(lead.tbo_handed_over_by, OWNER)
		self.assertTrue(lead.tbo_handed_over_on)
		self.assertEqual(lead.tbo_handover_reason, "Needs the digital team")
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_doctype": "Lead",
					"reference_name": self.lead,
					"content": ("like", "Handed over%"),
				},
			)
		)

	def test_a_head_and_a_manager_may_too_but_not_a_colleague(self):
		with self.assertRaises(frappe.PermissionError):
			self.hand_over(COLLEAGUE)
		self.hand_over(HEAD)
		self.assertEqual(frappe.db.get_value("Lead", self.lead, "tbo_department"), TO)
		frappe.db.set_value("Lead", self.lead, {"tbo_department": FROM, "lead_owner": OWNER})
		self.hand_over(MANAGER)
		self.assertEqual(frappe.db.get_value("Lead", self.lead, "lead_owner"), TO_MEMBER)

	def test_the_new_owner_is_a_member_of_the_new_department(self):
		with self.assertRaises(frappe.ValidationError):
			self.hand_over(OWNER, owner=COLLEAGUE)
		self.assertEqual(frappe.db.get_value("Lead", self.lead, "tbo_department"), FROM)

	def test_a_reason_and_another_department_are_needed(self):
		with self.assertRaises(frappe.ValidationError):
			self.hand_over(OWNER, reason="  ")
		with self.assertRaises(frappe.ValidationError):
			self.hand_over(OWNER, owner=COLLEAGUE, department=FROM)

	def test_open_follow_ups_go_to_the_new_owner(self):
		todo = frappe.get_doc(
			{
				"doctype": "ToDo",
				"allocated_to": OWNER,
				"reference_type": "Lead",
				"reference_name": self.lead,
				"date": today(),
				"description": "Follow up",
			}
		).insert(ignore_permissions=True)
		self.hand_over(OWNER)
		self.assertEqual(frappe.db.get_value("ToDo", todo.name, "allocated_to"), TO_MEMBER)

	def test_the_choices_are_other_departments_with_their_members(self):
		answer = hub.get_handover_choices(self.lead, acting_user=OWNER)
		self.assertTrue(answer["can_hand_over"])
		rows = {row["name"]: row for row in answer["departments"]}
		self.assertNotIn(FROM, rows)
		self.assertEqual([person["user"] for person in rows[TO]["members"]], [TO_MEMBER])
		self.assertFalse(hub.get_handover_choices(self.lead, acting_user=HEAD)["departments"] == [])

	def test_a_manager_lists_the_handed_over_leads(self):
		other = make_lead(OWNER, "Stays Here", tbo_department=FROM)
		self.hand_over(OWNER)
		names = {row["name"] for row in hub.list_leads(handed_over=1, acting_user=MANAGER)["rows"]}
		self.assertIn(self.lead, names)
		self.assertNotIn(other, names)
		payload = hub.get_lead(self.lead, acting_user=MANAGER)["lead"]
		self.assertEqual(payload["tbo_handed_over_from"], FROM)
		self.assertTrue(payload["can_hand_over"])
