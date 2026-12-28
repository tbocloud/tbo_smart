import json

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, now_datetime, today

from tbo_smart import lead_source
from tbo_smart.api import hub_leads as hub
from tbo_smart.lead_pipeline.statuses import CLOSED_LOST, CLOSED_WON, CONTACTED, STATUS_NAMES
from tbo_smart.telephony.calls import log_manual_call
from tbo_smart.test_utils import (
	delete_sales_records,
	disable_sales_hierarchy,
	make_lead,
	make_lead_source,
	make_lead_task,
	make_user,
	set_user_enabled,
)

HUB = "hub.integration@tbosmart.test"
BDE = "hub.bde@tbosmart.test"
BDE2 = "hub.bde2@tbosmart.test"
STAFF = "hub.staff@tbosmart.test"
GONE = "hub.gone@tbosmart.test"
OWNERS = (BDE, BDE2, GONE)


class TestHubLeads(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_user(BDE, ["Sales User"])
		make_user(BDE2, ["Sales User"])
		make_user(STAFF, ["Employee"])
		make_user(GONE, ["Sales User"])

	def setUp(self):
		frappe.set_user("Administrator")
		delete_sales_records(OWNERS)
		disable_sales_hierarchy(OWNERS)
		set_user_enabled(GONE, False)
		self.mine = make_lead(BDE, "Hub Mine", company_name="Mine Traders", tbo_segment="Small")
		self.theirs = make_lead(BDE2, "Hub Theirs", company_name="Their Traders")
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")
		set_user_enabled(GONE, True)

	def created_by_bde(self, first_name: str) -> str:
		frappe.set_user("Administrator")
		lead = make_lead(BDE2, first_name)
		frappe.db.set_value("Lead", lead, "owner", BDE, update_modified=False)
		frappe.set_user(HUB)
		return lead

	def test_list_rows_carry_the_source(self):
		frappe.set_user("Administrator")
		web = make_lead(BDE, "Hub Web", **{lead_source.field(): make_lead_source("Website")})
		frappe.set_user(HUB)
		rows = {row["name"]: row for row in hub.list_leads(view="mine", acting_user=BDE)["rows"]}
		self.assertEqual(rows[web]["source"], "Website")
		self.assertIsNone(rows[self.mine]["source"])

	def test_my_leads_lists_what_they_created_too_and_only_reads_it(self):
		created = self.created_by_bde("Hub Created")
		rows = {row["name"]: row for row in hub.list_leads(view="mine", acting_user=BDE)["rows"]}
		self.assertEqual(set(rows), {self.mine, created})
		self.assertEqual(rows[created]["created_by"], BDE)
		self.assertEqual(rows[created]["lead_owner"], BDE2)
		only = hub.list_leads(view="all", mine=1, created_by_me=1, acting_user=BDE)["rows"]
		self.assertEqual([row["name"] for row in only], [created])
		frappe.set_user(BDE)
		self.assertTrue(frappe.has_permission("Lead", "read", created))
		self.assertFalse(frappe.has_permission("Lead", "write", created))
		self.assertFalse(frappe.has_permission("Lead", "read", self.theirs))

	def test_my_leads_lists_what_is_assigned_to_them_while_it_is_open(self):
		self.assertFalse(hub.get_lead(self.mine, acting_user=BDE)["lead"]["assigned_to_me"])
		frappe.set_user("Administrator")
		task = make_lead_task(self.theirs, today(), BDE)
		frappe.set_user(HUB)
		for params in ({"view": "mine"}, {"view": "all", "mine": 1}, {"view": "follow_up", "mine": 1}):
			rows = hub.list_leads(acting_user=BDE, **params)["rows"]
			self.assertIn(self.theirs, [row["name"] for row in rows], params)
		self.assertEqual(hub.get_follow_up_counts(mine=1, acting_user=BDE)["today"], 1)
		self.assertTrue(hub.get_lead(self.theirs, acting_user=BDE)["lead"]["assigned_to_me"])
		# created by me stays only what they created
		only = hub.list_leads(view="mine", created_by_me=1, acting_user=BDE)["rows"]
		self.assertNotIn(self.theirs, [row["name"] for row in only])
		frappe.db.set_value("ToDo", task, "status", "Closed")
		rows = hub.list_leads(view="mine", acting_user=BDE)["rows"]
		self.assertEqual([row["name"] for row in rows], [self.mine])

	def test_list_rows_name_who_the_lead_is_assigned_to_while_it_is_open(self):
		def assigned():
			rows = hub.list_leads(acting_user=BDE2)["rows"]
			return next(row["assigned_to"] for row in rows if row["name"] == self.theirs)

		self.assertEqual(assigned(), [])
		frappe.set_user("Administrator")
		# two follow-ups of one person name them once
		tasks = [make_lead_task(self.theirs, today(), BDE) for _ in range(2)]
		frappe.set_user(HUB)
		self.assertEqual(assigned(), [frappe.utils.get_fullname(BDE)])
		for task in tasks:
			frappe.db.set_value("ToDo", task, "status", "Closed")
		self.assertEqual(assigned(), [])

	def test_assigned_to_keeps_the_leads_assigned_to_that_person_while_it_is_open(self):
		def assigned(acting_user=BDE2, **params):
			answer = hub.list_leads(assigned_to=BDE, acting_user=acting_user, **params)
			self.assertEqual(answer["total"], len(answer["rows"]))
			return [row["name"] for row in answer["rows"]]

		self.assertTrue(hub.get_options(acting_user=BDE2)["can_filter_assigned_to"])
		self.assertEqual(assigned(), [])
		frappe.set_user("Administrator")
		task = make_lead_task(self.theirs, today(), BDE)
		make_lead_task(self.mine, today(), BDE)
		frappe.set_user(HUB)
		# only what the acting user may see: not BDE's own lead
		self.assertEqual(assigned(), [self.theirs])
		self.assertEqual(assigned(view="follow_up"), [self.theirs])
		# together with the owner filter
		self.assertEqual(assigned(acting_user=BDE, owner=BDE), [self.mine])
		frappe.db.set_value("ToDo", task, "status", "Closed")
		self.assertEqual(assigned(), [])

	def test_my_leads_lists_what_they_collected_through_the_lead_bank_and_only_reads_it(self):
		# the Lead Bank inserts as the integration user and gives the lead to someone else
		frappe.set_user("Administrator")
		collected = make_lead(BDE2, "Hub Collected")
		frappe.db.set_value("Lead", collected, "tbo_collected_by", BDE, update_modified=False)
		frappe.set_user(HUB)
		mine = hub.list_leads(view="mine", acting_user=BDE)["rows"]
		self.assertEqual({row["name"] for row in mine}, {self.mine, collected})
		only = hub.list_leads(view="all", created_by_me=1, acting_user=BDE)["rows"]
		self.assertEqual([row["name"] for row in only], [collected])
		frappe.set_user(BDE)
		self.assertTrue(frappe.has_permission("Lead", "read", collected))
		self.assertFalse(frappe.has_permission("Lead", "write", collected))

	def test_called_lists_the_leads_called_last_called_first_with_their_counts(self):
		frappe.set_user("Administrator")
		older = make_lead(BDE, "Hub Called Before", mobile_no="9847011112")
		frappe.db.set_value("Lead", older, "tbo_last_call_on", add_days(today(), -3))
		called = make_lead(BDE, "Hub Called Now", mobile_no="9847011111")
		frappe.set_user(BDE)
		log_manual_call(called, "Not answered")
		log_manual_call(called, "Connected")
		frappe.set_user("Administrator")
		frappe.db.set_value("Lead", called, "tbo_last_call_on", now_datetime(), update_modified=False)
		frappe.set_user(HUB)
		rows = hub.list_leads(view="called", mine=1, acting_user=BDE)["rows"]
		# the lead never called (self.mine) is not listed
		self.assertEqual([row["name"] for row in rows], [called, older])
		self.assertEqual([row["call_count"] for row in rows], [2, 0])
		recent = hub.list_leads(view="called", mine=1, from_date=today(), to_date=today(), acting_user=BDE)
		self.assertEqual([row["name"] for row in recent["rows"]], [called])

	def test_follow_ups_are_counted_and_listed_by_when_they_are_due(self):
		frappe.set_user("Administrator")
		leads = {when: make_lead(BDE, f"Hub Due {when}") for when in ("today", "tomorrow", "week", "later")}
		make_lead_task(self.mine, add_days(today(), -2), BDE)
		for when, days in (("today", 0), ("tomorrow", 1), ("week", 5), ("later", 20)):
			make_lead_task(leads[when], add_days(today(), days), BDE)
		# only the earliest open follow-up of a lead counts
		make_lead_task(leads["later"], add_days(today(), 30), BDE)
		make_lead_task(self.theirs, add_days(today(), -1), BDE2)
		frappe.set_user(HUB)
		counts = hub.get_follow_up_counts(mine=1, acting_user=BDE)
		self.assertEqual(counts, {"overdue": 1, "today": 1, "tomorrow": 1, "week": 1, "later": 1})
		tomorrow = hub.list_leads(view="follow_up", due="tomorrow", mine=1, acting_user=BDE)["rows"]
		self.assertEqual([row["name"] for row in tomorrow], [leads["tomorrow"]])
		due = hub.list_leads(view="follow_up", mine=1, acting_user=BDE)["rows"]
		self.assertEqual([row["name"] for row in due], [self.mine, leads["today"]])
		self.assertRaises(
			frappe.ValidationError, hub.list_leads, view="follow_up", due="soon", acting_user=BDE
		)

	def test_follow_ups_are_listed_by_the_days_they_are_due(self):
		frappe.set_user("Administrator")
		soon = make_lead(BDE, "Hub Due Soon")
		later = make_lead(BDE, "Hub Due Later")
		make_lead_task(self.mine, add_days(today(), -2), BDE)
		make_lead_task(soon, add_days(today(), 3), BDE)
		make_lead_task(later, add_days(today(), 10), BDE)
		frappe.set_user(HUB)

		def names(**kwargs):
			return [row["name"] for row in hub.list_leads(mine=1, acting_user=BDE, **kwargs)["rows"]]

		week = {"due_from": today(), "due_to": add_days(today(), 7)}
		self.assertEqual(names(view="follow_up", **week), [soon])
		# the days take the place of a due card
		self.assertEqual(names(view="follow_up", due="later", **week), [soon])
		# either side may be left out, earliest first
		self.assertEqual(names(view="mine", due_from=today()), [soon, later])
		self.assertEqual(names(view="mine", due_to=today()), [self.mine])
		# only Follow-up and Mine take the days
		self.assertEqual(len(names(view="all", due_to=today())), 3)
		self.assertRaises(
			frappe.ValidationError,
			hub.list_leads,
			view="mine",
			due_from=today(),
			due_to=add_days(today(), -1),
			acting_user=BDE,
		)

	def test_the_integration_user_must_name_a_real_sales_user(self):
		self.assertRaises(frappe.PermissionError, hub.list_leads)
		for who in ("nobody@tbosmart.test", GONE, STAFF, HUB):
			self.assertRaises(frappe.PermissionError, hub.list_leads, acting_user=who)
		self.assertEqual(frappe.session.user, HUB)

	def test_anyone_else_acts_as_themselves_only(self):
		frappe.set_user(BDE)
		self.assertRaises(frappe.PermissionError, hub.list_leads, acting_user=BDE2)
		names = {row["name"] for row in hub.list_leads(acting_user=BDE)["rows"]}
		self.assertEqual(names, {self.mine})
		self.assertEqual({row["name"] for row in hub.list_leads()["rows"]}, {self.mine})

	def test_visibility_follows_the_acting_user(self):
		result = hub.list_leads(acting_user=BDE)
		self.assertEqual([row["name"] for row in result["rows"]], [self.mine])
		self.assertEqual(result["total"], 1)
		row = result["rows"][0]
		self.assertEqual(
			(row["company_name"], row["segment"], row["tbo_stage"], row["owner_name"]),
			("Mine Traders", "Small", "New Lead", "hub.bde"),
		)
		self.assertRaises(frappe.PermissionError, hub.get_lead, self.theirs, acting_user=BDE)
		self.assertEqual(frappe.session.user, HUB)
		# filters and views
		self.assertEqual(hub.list_leads(segment="Large", acting_user=BDE)["rows"], [])
		self.assertEqual(hub.list_leads(search="Mine", acting_user=BDE)["total"], 1)
		self.assertEqual(hub.list_leads(view="mine", acting_user=BDE2)["total"], 1)
		self.assertRaises(frappe.ValidationError, hub.list_leads, stage="Nope", acting_user=BDE)

	def test_follow_up_view(self):
		frappe.set_user("Administrator")
		make_lead_task(self.mine, add_days(today(), -1), BDE)
		later = make_lead(BDE, "Hub Later")
		make_lead_task(later, add_days(today(), 5), BDE)
		frappe.set_user(HUB)
		rows = hub.list_leads(view="follow_up", acting_user=BDE)["rows"]
		self.assertEqual([row["name"] for row in rows], [self.mine])
		self.assertEqual(str(rows[0]["next_follow_up"]), add_days(today(), -1))

	def test_writes_are_the_acting_users(self):
		created = hub.create_lead(
			json.dumps(
				{
					"lead_name": "Hub Created",
					"company_name": "Created Co",
					"mobile_no": "9847000777",
					"segment": "Large",
					"note": "From the hub's form",
				}
			),
			acting_user=BDE,
		)
		self.assertEqual(frappe.session.user, HUB)
		name = created["lead"]["name"]
		owner, lead_owner, segment = frappe.db.get_value("Lead", name, ["owner", "lead_owner", "tbo_segment"])
		self.assertEqual((owner, lead_owner, segment), (BDE, BDE, "Large"))
		[note] = [item for item in created["timeline"] if item["kind"] == "note"]
		self.assertEqual((note["who"], note["text"]), (BDE, "From the hub's form"))
		self.assertEqual(created["allowed_stages"], [stage for stage in STATUS_NAMES if stage != "New Lead"])

		updated = hub.update_lead(name, {"job_title": "Owner", "segment": "Large"}, acting_user=BDE)
		self.assertEqual((updated["lead"]["job_title"], updated["lead"]["segment"]), ("Owner", "Large"))
		# the segment sets the discount band: only preset editors move it (lead-pipeline.md §9.8)
		self.assertRaises(
			frappe.ValidationError, hub.update_lead, name, {"segment": "Premium"}, acting_user=BDE
		)
		self.assertRaises(frappe.PermissionError, hub.update_lead, name, {"job_title": "x"}, acting_user=BDE2)
		self.assertRaises(frappe.ValidationError, hub.update_lead, name, {"status": "Open"}, acting_user=BDE)
		self.assertRaises(frappe.ValidationError, hub.update_lead, name, {"segment": "Huge"}, acting_user=BDE)

		moved = hub.set_stage(name, CONTACTED, "Spoke to the owner", acting_user=BDE)
		self.assertEqual(moved["lead"]["tbo_stage"], CONTACTED)
		kinds = [item["kind"] for item in moved["timeline"]]
		self.assertIn("stage", kinds)
		self.assertEqual(kinds.count("note"), 2)
		self.assertRaises(frappe.ValidationError, hub.set_stage, name, CLOSED_LOST, acting_user=BDE)
		lost = hub.set_stage(name, CLOSED_LOST, "Bought elsewhere", acting_user=BDE)
		self.assertEqual(
			(lost["lead"]["tbo_lost_reason"], lost["lead"]["tbo_lost_notes"]), ("Other", "Bought elsewhere")
		)
		# Closed – Won asks for no amount
		won = hub.set_stage(name, CLOSED_WON, acting_user=BDE)
		self.assertEqual((won["lead"]["tbo_stage"], won["lead"]["won_amount"]), (CLOSED_WON, None))

		entry = hub.add_note(name, "Called back", acting_user=BDE)
		self.assertEqual((entry["who"], entry["text"]), (BDE, "Called back"))
		self.assertEqual(frappe.db.get_value("Comment", entry["ref"], "owner"), BDE)
		self.assertRaises(frappe.PermissionError, hub.add_note, self.theirs, "Not mine", acting_user=BDE)
		self.assertEqual(frappe.session.user, HUB)

	def test_a_follow_up_date_from_the_hub_schedules_one(self):
		due = add_days(today(), 3)
		created = hub.create_lead({"lead_name": "Hub Follow Up", "next_follow_up": due}, acting_user=BDE)
		name = created["lead"]["name"]
		self.assertEqual(str(created["lead"]["next_follow_up"]), due)
		task = {"reference_type": "Lead", "reference_name": name, "status": "Open"}
		self.assertEqual(
			frappe.db.get_value("ToDo", task, ["allocated_to", "tbo_task_type"]), (BDE, "Sales follow-up")
		)
		# saving the same date again adds nothing; an earlier one comes first
		hub.update_lead(name, {"next_follow_up": due}, acting_user=BDE)
		self.assertEqual(frappe.db.count("ToDo", task), 1)
		sooner = add_days(today(), 1)
		updated = hub.update_lead(name, {"next_follow_up": sooner}, acting_user=BDE)
		self.assertEqual(str(updated["lead"]["next_follow_up"]), sooner)

	def test_a_stage_move_ignores_an_unrelated_empty_mandatory_field(self):
		make_property_setter("Lead", "source", "reqd", 1, "Check")
		try:
			frappe.clear_cache(doctype="Lead")
			moved = hub.set_stage(self.mine, CONTACTED, acting_user=BDE)
			self.assertEqual(moved["lead"]["tbo_stage"], CONTACTED)
		finally:
			frappe.delete_doc("Property Setter", "Lead-source-reqd", force=True, ignore_permissions=True)
			frappe.clear_cache(doctype="Lead")

	def test_owner_and_fields_are_checked(self):
		self.assertRaises(
			frappe.PermissionError,
			hub.create_lead,
			{"lead_name": "Given Away", "lead_owner": BDE2},
			acting_user=BDE,
		)
		self.assertRaises(
			frappe.ValidationError, hub.create_lead, {"lead_name": "Odd", "status": "x"}, acting_user=BDE
		)
		self.assertRaises(frappe.ValidationError, hub.create_lead, {"note": "No name"}, acting_user=BDE)

	def test_options(self):
		options = hub.get_options(acting_user=BDE)
		self.assertEqual([row["name"] for row in options["stages"]], list(STATUS_NAMES))
		self.assertEqual(set(options["stages"][0]), {"name", "label", "type", "color"})
		self.assertEqual(options["segments"], ["Retail", "Small", "Medium", "Large", "Premium"])
		self.assertIn({"email": BDE, "full_name": "hub.bde"}, options["owners"])
		self.assertNotIn(STAFF, [row["email"] for row in options["owners"]])
		self.assertTrue({"sources", "territories", "industries"} <= set(options))
