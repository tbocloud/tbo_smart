import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, today

from tbo_smart.api import hub_leads as hub
from tbo_smart.lead_pipeline.statuses import CLOSED_LOST, CLOSED_WON, CONTACTED, PROPOSAL_SENT
from tbo_smart.test_utils import (
	delete_sales_records,
	disable_sales_hierarchy,
	make_lead,
	make_lead_source,
	make_user,
)

HUB = "bulk.integration@tbosmart.test"
BDE = "bulk.bde@tbosmart.test"
BDE2 = "bulk.bde2@tbosmart.test"
MANAGER = "bulk.manager@tbosmart.test"
OWNERS = (BDE, BDE2, MANAGER)
SOURCE = "Tbo Test Bulk Source"


class TestBulkEdit(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_user(BDE, ["Sales User"])
		make_user(BDE2, ["Sales User"])
		make_user(MANAGER, ["System Manager", "Sales Manager"])
		make_lead_source(SOURCE)

	def setUp(self):
		frappe.set_user("Administrator")
		delete_sales_records(OWNERS)
		disable_sales_hierarchy(OWNERS)
		self.first = make_lead(BDE, "Bulk First", company_name="First Bulk Co")
		self.second = make_lead(BDE, "Bulk Second", company_name="Second Bulk Co", city="Kochi")
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")
		delete_sales_records(OWNERS)

	def edit(self, values, leads=None, user=MANAGER):
		leads = [self.first, self.second] if leads is None else leads
		return hub.bulk_update_leads(leads, values, acting_user=user)

	def test_sets_owner_source_segment_and_city_on_every_lead(self):
		result = self.edit({"lead_owner": BDE2, "source": SOURCE, "segment": "Medium", "city": " Kozhikode "})
		self.assertEqual(result, {"updated": 2, "skipped": []})
		for name in (self.first, self.second):
			lead = frappe.db.get_value(
				"Lead", name, ["lead_owner", "tbo_segment", "city", hub.lead_source.field()], as_dict=True
			)
			self.assertEqual(
				(lead.lead_owner, lead.tbo_segment, lead.city, lead[hub.lead_source.field()]),
				(BDE2, "Medium", "Kozhikode", SOURCE),
			)

	def test_assigns_one_more_person_and_keeps_the_owner(self):
		self.assertTrue(hub.get_options(acting_user=MANAGER)["can_assign_leads"])
		self.assertEqual(self.edit({"assign_to": BDE2}), {"updated": 2, "skipped": []})
		rows = hub.list_leads(assigned_to=BDE2, acting_user=MANAGER)
		self.assertEqual({row["name"] for row in rows["rows"]}, {self.first, self.second})
		self.assertEqual(rows["total"], 2)
		self.assertEqual(frappe.db.get_value("Lead", self.first, "lead_owner"), BDE)
		# an undated assignment, not a follow-up due today
		todo = {"reference_name": self.first, "allocated_to": BDE2, "status": "Open"}
		self.assertIsNone(frappe.db.get_value("ToDo", todo, "date"))
		again = self.edit({"assign_to": BDE2}, leads=[self.first])
		self.assertEqual((again["updated"], len(again["skipped"])), (0, 1))
		self.assertEqual(frappe.db.count("ToDo", todo), 1)

	def test_only_a_manager_assigns_and_someone_must_be_picked(self):
		with self.assertRaises(frappe.PermissionError):
			self.edit({"assign_to": BDE2}, user=BDE)
		with self.assertRaises(frappe.ValidationError):
			self.edit({"assign_to": ""})

	def test_what_is_not_named_is_left_alone_and_empty_clears(self):
		self.edit({"city": ""}, leads=[self.second])
		lead = frappe.db.get_value("Lead", self.second, ["city", "lead_owner"], as_dict=True)
		self.assertFalse(lead.city)
		self.assertEqual(lead.lead_owner, BDE)

	def test_moves_the_stage_and_a_lost_stage_needs_its_reason(self):
		self.edit({"stage": CONTACTED})
		self.assertEqual(frappe.db.get_value("Lead", self.first, "tbo_stage"), CONTACTED)
		self.assertRaises(frappe.ValidationError, self.edit, {"stage": CLOSED_LOST})
		self.edit({"stage": CLOSED_LOST, "lost_reason": "Bought elsewhere"})
		lead = frappe.db.get_value("Lead", self.first, ["tbo_stage", "tbo_lost_notes"], as_dict=True)
		self.assertEqual((lead.tbo_stage, lead.tbo_lost_notes), (CLOSED_LOST, "Bought elsewhere"))

	def test_won_and_proposal_sent_are_one_at_a_time(self):
		for stage in (CLOSED_WON, PROPOSAL_SENT):
			self.assertRaises(frappe.ValidationError, self.edit, {"stage": stage})
		self.assertNotIn(frappe.db.get_value("Lead", self.first, "tbo_stage"), (CLOSED_WON, PROPOSAL_SENT))

	def test_the_next_follow_up_replaces_the_open_one(self):
		first_day, next_day = add_days(today(), 1), add_days(today(), 3)
		self.edit({"next_follow_up": first_day}, leads=[self.first])
		self.edit({"next_follow_up": next_day}, leads=[self.first])
		open_days = frappe.get_all(
			"ToDo",
			filters={"reference_type": "Lead", "reference_name": self.first, "status": "Open"},
			pluck="date",
		)
		self.assertEqual(open_days, [getdate(next_day)])
		self.edit({"next_follow_up": ""}, leads=[self.first])
		self.assertFalse(
			frappe.db.exists(
				"ToDo",
				{
					"reference_type": "Lead",
					"reference_name": self.first,
					"status": "Open",
					"date": ("is", "set"),
				},
			)
		)

	def test_a_missing_lead_is_skipped_and_the_others_change(self):
		result = self.edit({"segment": "Large"}, leads=[self.first, "NO-SUCH-LEAD"])
		self.assertEqual(result, {"updated": 1, "skipped": [{"name": "NO-SUCH-LEAD", "reason": "missing"}]})

	def test_a_salesperson_may_not_bulk_edit(self):
		self.assertRaises(frappe.PermissionError, self.edit, {"segment": "Large"}, user=BDE)

	def test_checks_its_values_once(self):
		for values in (
			{"nope": 1},
			{"lead_owner": ""},
			{"source": "No Such Source"},
			{"segment": "Huge"},
			{"stage": "Nowhere"},
			{"lost_reason": "why"},
		):
			self.assertRaises(frappe.ValidationError, self.edit, values)
		self.assertRaises(frappe.ValidationError, self.edit, {"segment": "Large"}, leads=[])

	def test_categories_alone_keep_their_own_rules(self):
		result = self.edit({"state": "kerala"})
		self.assertEqual(result["updated"], 2)
		self.assertEqual(frappe.db.get_value("Lead", self.first, "state"), "Kerala")
