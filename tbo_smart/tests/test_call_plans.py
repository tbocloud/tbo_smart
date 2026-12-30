from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, now_datetime

from tbo_smart.api import hub_leads as hub
from tbo_smart.sales import departments
from tbo_smart.sales.activities import next_follow_ups
from tbo_smart.sales.call_batches import (
	auto_assign,
	clock,
	daily_cap,
	focus,
	handout,
	outcomes,
	plans,
	reads,
	settings,
)
from tbo_smart.sales.call_batches.fill import campaign_of
from tbo_smart.sales.call_batches.next_batch import create_next_batch
from tbo_smart.sales.call_batches.state import CallQueue
from tbo_smart.test_utils import (
	delete_bd_focus,
	delete_call_batches,
	delete_industries,
	delete_lead_departments,
	delete_sales_records,
	disable_sales_hierarchy,
	make_batch_department,
	make_call_batch,
	make_callable_lead,
	make_industry,
	make_lead_task,
	make_user,
)

BD = "plan.bd@tbosmart.test"
OTHER_BD = "plan.other@tbosmart.test"
HEAD = "plan.head@tbosmart.test"
MANAGER = "plan.manager@tbosmart.test"
OUTSIDER = "plan.outsider@tbosmart.test"
PEOPLE = (BD, OTHER_BD, HEAD, MANAGER, OUTSIDER)
GROWTHX = "TBO Test Plan GrowthX"
STAYVEX = "TBO Test Plan StayVeX"
DEPARTMENTS = (GROWTHX, STAYVEX)
PRODUCTS = [
	{"product_name": "PhoebiX", "is_active": 1, "intro_line": "PhoebiX - solar ERP"},
	{"product_name": "BillaX", "is_active": 1, "intro_line": "BillaX - billing"},
	{"product_name": "Foamia", "is_active": 0, "intro_line": "Foamia - old"},
]


class TestCallPlans(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for user in (BD, OTHER_BD, HEAD, OUTSIDER):
			make_user(user, ["Sales User"])
		make_user(MANAGER, ["Sales User", "Sales Manager"])

	def setUp(self):
		frappe.set_user("Administrator")
		self.clean()
		disable_sales_hierarchy(PEOPLE)
		for target in (
			"tbo_smart.sales.call_batches.next_batch.is_off_today",
			"tbo_smart.sales.call_batches.clock.is_off_today",
			# the plans are tested as on a working day, whatever day the tests run
			"tbo_smart.sales.call_batches.auto_assign.is_off_today",
		):
			patcher = patch(target, return_value=None)
			patcher.start()
			self.addCleanup(patcher.stop)
		make_batch_department(
			GROWTHX, members=[BD, OTHER_BD], heads=[HEAD], products=PRODUCTS, pull_unassigned=1
		)
		make_batch_department(STAYVEX, members=[BD])

	def tearDown(self):
		frappe.set_user("Administrator")
		self.clean()

	def clean(self):
		delete_bd_focus(PEOPLE)
		delete_call_batches(PEOPLE)
		delete_sales_records(PEOPLE)
		for lead in frappe.get_all("Lead", filters={"tbo_department": ("in", DEPARTMENTS)}, pluck="name"):
			frappe.delete_doc("Lead", lead, force=True, ignore_permissions=True)
		delete_lead_departments(DEPARTMENTS)

	def plan(self, users=(BD,), product=None, sizes=None, department=GROWTHX, **kwargs):
		return plans.save_call_plan(department, list(users), product, sizes, **kwargs)

	def unassigned(self, count: int, product: str | None = None) -> list[str]:
		return [
			make_callable_lead(None, f"Plan Pool {product or 'any'} {i}", GROWTHX, tbo_product=product)
			for i in range(count)
		]

	def batches_of(self, user: str, department: str = GROWTHX) -> list:
		return frappe.get_all(
			"TBO Call Batch", filters={"user": user, "department": department}, pluck="name"
		)

	def leads_in(self, batch: str) -> list[str]:
		return [row.lead for row in frappe.get_doc("TBO Call Batch", batch).items]

	# ---------- saving and reading ----------

	def test_a_plan_is_saved_on_the_members_and_read_back(self):
		result = self.plan([BD, OTHER_BD], "phoebix", {"Day": 30})
		members = {row["user"]: row for row in result["members"]}
		self.assertEqual(members[BD]["product"], "PhoebiX")
		self.assertEqual(members[BD]["sizes"], {"Day": 30})
		self.assertEqual(members[OTHER_BD]["total"], 30)
		self.assertTrue(members[BD]["has_plan"])
		self.assertEqual([p["product_name"] for p in result["products"]], ["PhoebiX", "BillaX"])
		self.assertEqual(result["slots"][0]["label"], "Day")

	def test_clearing_a_plan_hands_the_department_defaults_again(self):
		self.plan([BD], "PhoebiX", {"Day": 5})
		members = {row["user"]: row for row in self.plan([BD], clear=1)["members"]}
		self.assertIsNone(members[BD]["product"])
		self.assertEqual(members[BD]["sizes"], {"Day": 50})
		self.assertFalse(members[BD]["has_plan"])

	def test_wrong_plans_are_refused(self):
		with self.assertRaises(frappe.ValidationError):
			self.plan([OUTSIDER], sizes={"Day": 5})
		with self.assertRaises(frappe.ValidationError):
			self.plan([BD], "Foamia")
		with self.assertRaises(frappe.ValidationError):
			self.plan([BD], sizes={"Night": 5})
		with self.assertRaises(frappe.ValidationError):
			self.plan([BD], sizes={"Day": 501})
		with self.assertRaises(frappe.ValidationError):
			self.plan([], sizes={"Day": 5})

	def test_the_campaign_product_is_the_only_product_a_plan_can_take(self):
		frappe.db.set_value("TBO Lead Department", GROWTHX, "campaign_product", "PhoebiX")
		with self.assertRaises(frappe.ValidationError):
			self.plan([BD], "BillaX")
		self.assertEqual(self.plan([BD], "PhoebiX")["members"][0]["product"], "PhoebiX")

	def test_saving_the_department_keeps_the_plans(self):
		self.plan([BD], "PhoebiX", {"Day": 7})
		departments.save_department({"members": [BD, OTHER_BD]}, GROWTHX)
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		self.assertEqual(plans.plan_product(department, BD), "PhoebiX")
		self.assertEqual(plans.sizes_of(plans.member_row(department, BD)), {"Day": 7})

	# ---------- who may plan ----------

	def test_a_head_plans_only_their_departments_and_others_may_not(self):
		frappe.set_user(HEAD)
		self.assertEqual([d["department"] for d in plans.get_call_plans()["departments"]], [GROWTHX])
		self.plan([BD], sizes={"Day": 5})
		with self.assertRaises(frappe.PermissionError):
			self.plan([BD], sizes={"Day": 5}, department=STAYVEX)
		frappe.set_user(OUTSIDER)
		with self.assertRaises(frappe.PermissionError):
			plans.get_call_plans()
		frappe.set_user(MANAGER)
		self.assertCountEqual(
			[d["department"] for d in plans.get_call_plans()["departments"]], [GROWTHX, STAYVEX]
		)

	def test_a_viewer_sees_assign_leads_but_cannot_change_it(self):
		frappe.set_user("Administrator")
		doc = frappe.get_doc("TBO Lead Department", GROWTHX)
		doc.append("viewers", {"user": OUTSIDER})
		doc.save(ignore_permissions=True)
		doc = frappe.get_doc("TBO Lead Department", STAYVEX)
		doc.append("viewers", {"user": MANAGER})
		doc.save(ignore_permissions=True)
		self.unassigned(2)

		frappe.set_user(OUTSIDER)
		listed = plans.get_call_plans()["departments"]
		self.assertEqual([(d["department"], d["can_edit"]) for d in listed], [(GROWTHX, False)])
		self.assertEqual(handout.department_leads(GROWTHX)["total"], 2)
		with self.assertRaises(frappe.PermissionError):
			self.plan([BD], sizes={"Day": 5})
		with self.assertRaises(frappe.PermissionError):
			handout.assign_leads(GROWTHX, BD, count=1)
		with self.assertRaises(frappe.PermissionError):
			handout.department_leads(STAYVEX)

		# a Sales Manager listed as a viewer only watches that department; the rest stay theirs
		frappe.set_user(MANAGER)
		access = {d["department"]: d["can_edit"] for d in plans.get_call_plans()["departments"]}
		self.assertEqual(access, {GROWTHX: True, STAYVEX: False})
		with self.assertRaises(frappe.PermissionError):
			self.plan([BD], sizes={"Day": 5}, department=STAYVEX)

	def test_a_viewer_watches_a_members_calls_without_acting(self):
		frappe.set_user("Administrator")
		doc = frappe.get_doc("TBO Lead Department", GROWTHX)
		doc.append("viewers", {"user": OUTSIDER})
		doc.save(ignore_permissions=True)
		waiting = make_callable_lead(BD, "Plan Waiting", GROWTHX)
		done = make_callable_lead(BD, "Plan Done", GROWTHX)
		make_call_batch(BD, GROWTHX, [waiting, done], outcomes={done: "Not answered"})

		frappe.set_user(OUTSIDER)
		view = reads.get_member_calls(BD)
		self.assertEqual(view["member"]["user"], BD)
		self.assertIn(waiting, [call["lead"] for call in view["pending"]])
		self.assertEqual([(c["lead"], c["outcome"]) for c in view["called"]], [(done, "Not answered")])
		self.assertFalse(view["can_call"])
		self.assertFalse(view["next_batch"]["allowed"])
		self.assertEqual(view["focus_options"], [])

		# only the members of a department they plan or view
		with self.assertRaises(frappe.PermissionError):
			reads.get_member_calls(OUTSIDER)
		frappe.set_user(OTHER_BD)
		with self.assertRaises(frappe.PermissionError):
			reads.get_member_calls(BD)

	def test_a_members_past_days_count_what_was_handed_out_and_called(self):
		called = make_callable_lead(BD, "Plan Called", GROWTHX)
		missed = make_callable_lead(BD, "Plan Missed", GROWTHX)
		older = make_callable_lead(BD, "Plan Older", GROWTHX)
		retried = make_call_batch(
			BD, GROWTHX, [called, missed], days_ago=20, status="Closed", outcomes={called: "Not answered"}
		)
		batch = frappe.get_doc("TBO Call Batch", retried)
		batch.append(
			"items", {"lead": called, "is_repeat": 1, "outcome": "Connected", "called_at": batch.ends_at}
		)
		# a retry nobody made is not another lead handed out
		batch.append("items", {"lead": missed, "is_repeat": 1})
		batch.save(ignore_permissions=True)
		make_call_batch(BD, GROWTHX, [older], days_ago=22, status="Closed")
		make_call_batch(BD, GROWTHX, [older], days_ago=40, status="Closed")
		make_call_batch(OTHER_BD, GROWTHX, [older], days_ago=20, status="Closed")
		make_call_batch(BD, STAYVEX, [older], days_ago=20, status="Closed")
		day, before = (str(add_days(getdate(), -ago)) for ago in (20, 22))

		frappe.set_user(HEAD)
		history = reads.get_member_call_history(BD, GROWTHX, before, day)
		self.assertEqual(
			history["days"],
			[
				{"date": day, "size": 2, "called": 1, "connected": 1},
				{"date": before, "size": 1, "called": 0, "connected": 0},
			],
		)
		self.assertEqual(history["totals"], {"size": 3, "called": 1, "connected": 1})
		self.assertNotIn("calls", history)

		calls = reads.get_member_call_history(BD, GROWTHX, day, day, with_calls=1)["calls"]
		self.assertEqual(
			[(call["lead"], call["outcome"], call["is_repeat"]) for call in calls],
			[(called, "Not answered", 0), (missed, None, 0), (called, "Connected", 1)],
		)

	def test_past_days_are_for_the_departments_planners_and_viewers(self):
		day = str(add_days(getdate(), -20))
		for user in (BD, OUTSIDER):
			frappe.set_user(user)
			with self.assertRaises(frappe.PermissionError):
				reads.get_member_call_history(BD, GROWTHX, day, day)
		frappe.set_user("Administrator")
		doc = frappe.get_doc("TBO Lead Department", GROWTHX)
		doc.append("viewers", {"user": OUTSIDER})
		doc.save(ignore_permissions=True)
		frappe.set_user(OUTSIDER)
		self.assertEqual(reads.get_member_call_history(BD, GROWTHX, day, day)["days"], [])
		for from_date, to_date in (
			(day, None),
			(day, add_days(day, -1)),
			(add_days(day, -reads.MAX_HISTORY_DAYS), day),
		):
			with self.assertRaises(frappe.ValidationError):
				reads.get_member_call_history(BD, GROWTHX, from_date, to_date)

	def test_viewers_are_saved_and_listed_with_the_department(self):
		frappe.set_user(MANAGER)
		saved = departments.save_department({"viewers": [OUTSIDER, OUTSIDER]}, GROWTHX)
		self.assertEqual([p["user"] for p in saved["viewers"]], [OUTSIDER])
		frappe.set_user(OUTSIDER)
		mine = {d["name"]: d for d in departments.active_departments_for(OUTSIDER)}
		self.assertTrue(mine[GROWTHX]["is_viewer"])
		self.assertFalse(mine[GROWTHX]["is_head"])

	def test_the_hub_endpoints_take_json(self):
		result = hub.save_call_plan(
			GROWTHX, frappe.as_json([BD]), "BillaX", frappe.as_json({"Day": 3}), acting_user=MANAGER
		)
		self.assertEqual({row["user"]: row["product"] for row in result["members"]}[BD], "BillaX")
		listed = {d["department"]: d for d in hub.get_call_plans(acting_user=MANAGER)["departments"]}
		self.assertIn(GROWTHX, listed)

	# ---------- what the batches do ----------

	def test_the_clock_hands_the_planned_number_of_the_planned_product(self):
		solar = self.unassigned(4, "PhoebiX")
		self.unassigned(3, "BillaX")
		self.plan([BD], "PhoebiX", {"Day": 3})
		clock.run_call_batch_clock()
		[batch] = self.batches_of(BD)
		leads = self.leads_in(batch)
		self.assertEqual(len(leads), 3)
		self.assertTrue(set(leads) <= set(solar))

	def test_a_slot_planned_at_zero_hands_out_nothing(self):
		self.unassigned(2)
		self.plan([BD], sizes={"Day": 0})
		clock.run_call_batch_clock()
		self.assertEqual(self.batches_of(BD), [])
		self.assertTrue(self.batches_of(OTHER_BD))

	def test_a_member_without_a_plan_is_handed_the_slot_size(self):
		self.unassigned(3)
		self.plan([BD], sizes={"Day": 1})
		clock.run_call_batch_clock()
		self.assertEqual(len(self.leads_in(self.batches_of(OTHER_BD)[0])), 2)

	def test_the_plan_wins_over_the_persons_focus(self):
		self.unassigned(2, "BillaX")
		make_callable_lead(BD, "Plan Hotel", STAYVEX)
		focus.set_focus(BD, STAYVEX)
		self.plan([BD], "BillaX", {"Day": 2})
		clock.run_call_batch_clock()
		self.assertEqual(len(self.batches_of(BD, GROWTHX)), 1)
		option = focus.option_of(frappe.get_doc("TBO Lead Department", GROWTHX), BD)
		self.assertEqual(option["locked_product"], "BillaX")
		with self.assertRaises(frappe.ValidationError):
			focus.set_focus(BD, GROWTHX, "PhoebiX")

	def test_the_days_cap_grows_to_the_plan(self):
		frappe.db.set_value("TBO Lead Department", GROWTHX, "daily_call_cap", 10)
		self.plan([BD], sizes={"Day": 40})
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		self.assertEqual(daily_cap(department, BD), 40)
		self.assertEqual(daily_cap(department, OTHER_BD), 10)

	def test_the_next_batch_follows_the_plan(self):
		solar = self.unassigned(3, "PhoebiX")
		self.unassigned(2, "BillaX")
		self.plan([BD], "PhoebiX", {"Day": 2})
		frappe.set_user(BD)
		result = create_next_batch(BD, CallQueue(BD, now_datetime()), GROWTHX, {"product": "BillaX"})
		frappe.set_user("Administrator")
		self.assertTrue(result["created"])
		self.assertEqual(result["size"], 2)
		self.assertTrue(set(self.leads_in(result["batch"])) <= set(solar))

	def test_a_slot_planned_at_zero_says_so_when_asked_for_a_batch(self):
		self.unassigned(1)
		self.plan([BD], sizes={"Day": 0})
		result = create_next_batch(BD, CallQueue(BD, now_datetime()), GROWTHX, {})
		self.assertFalse(result["created"])
		self.assertIn("no calls in the Day slot", result["reason"])

	def test_the_page_counts_what_is_left_to_pull_and_what_was_handed_today(self):
		self.unassigned(2, "PhoebiX")
		self.unassigned(1)
		self.plan([BD], sizes={"Day": 1})
		clock.run_call_batch_clock()
		department = {d["department"]: d for d in plans.get_call_plans()["departments"]}[GROWTHX]
		self.assertEqual(sum(department["unassigned"].values()), 0)
		members = {row["user"]: row for row in department["members"]}
		self.assertEqual(members[BD]["today"], {"size": 1, "called": 0})
		self.assertEqual(members[OTHER_BD]["today"]["size"], 2)

	# ---------- handing leads by hand (§12) ----------

	def owner_of(self, lead: str) -> str | None:
		return frappe.db.get_value("Lead", lead, "lead_owner")

	def open_assignees(self, lead: str) -> list[str]:
		return frappe.get_all(
			"ToDo",
			filters={"reference_type": "Lead", "reference_name": lead, "status": "Open"},
			pluck="allocated_to",
		)

	def test_a_members_leads_and_the_pool_are_listed_with_product_counts(self):
		mine = make_callable_lead(BD, "Plan Mine", GROWTHX, tbo_product="PhoebiX")
		pool = self.unassigned(2, "BillaX")
		page = handout.department_leads(GROWTHX, BD)
		self.assertEqual([row["name"] for row in page["rows"]], [mine])
		self.assertEqual(page["rows"][0]["product"], "PhoebiX")
		free = handout.department_leads(GROWTHX, "")
		self.assertCountEqual([row["name"] for row in free["rows"]], pool)
		self.assertEqual(free["products"], {"BillaX": 2})
		self.assertEqual(handout.department_leads(GROWTHX, "", product="PhoebiX")["total"], 0)
		self.assertEqual(handout.department_leads(GROWTHX, "", search="BillaX 1")["total"], 1)
		listed = {d["department"]: d for d in plans.get_call_plans()["departments"]}
		members = {row["user"]: row for row in listed[GROWTHX]["members"]}
		self.assertEqual(members[BD]["leads"], 1)

	def test_picked_leads_move_to_the_member_with_their_assignment(self):
		lead = make_callable_lead(OTHER_BD, "Plan Move", GROWTHX)
		make_call_batch(OTHER_BD, GROWTHX, [lead])
		result = handout.assign_leads(GROWTHX, BD, [lead, lead])
		self.assertEqual(result["assigned"], 1)
		self.assertEqual(self.owner_of(lead), BD)
		self.assertIn(BD, self.open_assignees(lead))
		self.assertNotIn(OTHER_BD, self.open_assignees(lead))
		self.assertFalse(
			[row for row in CallQueue(OTHER_BD, now_datetime()).rows if row.lead == lead and not row.outcome]
		)
		again = handout.assign_leads(GROWTHX, BD, [lead])
		self.assertEqual(again["skipped"][0]["name"], lead)

	def test_a_handed_lead_is_not_a_follow_up_due_the_next_day(self):
		# Frappe dates an assignment today; dated, the lead jumped every later batch as a
		# follow-up due, whatever the product
		lead = make_callable_lead(None, "Plan Undated", GROWTHX)
		handout.assign_leads(GROWTHX, BD, [lead])
		self.assertIn(BD, self.open_assignees(lead))
		self.assertEqual(next_follow_ups("Lead", [lead]), {})

	def test_old_dated_assignments_lose_the_date_and_real_follow_ups_keep_it(self):
		from tbo_smart.patches.v1.undated_lead_assignments import execute

		handed = make_callable_lead(BD, "Plan Old Handed", GROWTHX)
		followed = make_callable_lead(BD, "Plan Followed Up", GROWTHX)
		frappe.get_doc(
			{
				"doctype": "ToDo",
				"status": "Open",
				"allocated_to": BD,
				"date": add_days(getdate(), -2),
				"description": handout.HANDED_NOTE,
				"reference_type": "Lead",
				"reference_name": handed,
			}
		).insert(ignore_permissions=True)
		make_lead_task(followed, add_days(getdate(), -1), BD)
		execute()
		self.assertEqual(next_follow_ups("Lead", [handed, followed]), {followed: add_days(getdate(), -1)})

	def test_unassigning_clears_the_old_owners_overdue_calls_too(self):
		lead = make_callable_lead(BD, "Plan Overdue", GROWTHX)
		done = make_callable_lead(BD, "Plan Called", GROWTHX)
		make_call_batch(BD, GROWTHX, [lead, done], days_ago=1, status="Closed", outcomes={done: "Connected"})
		make_call_batch(BD, GROWTHX, [lead])
		handout.unassign_leads(GROWTHX, [lead])
		self.assertFalse(frappe.db.exists("TBO Call Batch Item", {"lead": lead}))
		self.assertTrue(frappe.db.exists("TBO Call Batch Item", {"lead": done, "outcome": "Connected"}))
		self.assertNotIn(lead, [row.lead for row in CallQueue(BD, now_datetime()).overdue])

	def test_the_next_unassigned_leads_of_a_product_are_given_by_number(self):
		solar = self.unassigned(3, "PhoebiX")
		self.unassigned(2, "BillaX")
		result = handout.assign_leads(GROWTHX, BD, count=2, product="phoebix")
		self.assertEqual(result["assigned"], 2)
		owned = [lead for lead in solar if self.owner_of(lead) == BD]
		self.assertEqual(len(owned), 2)

	def pending_of(self, user: str) -> list[str]:
		return [row.lead for row in CallQueue(user, now_datetime()).pending]

	def test_leads_given_by_hand_are_in_todays_calls_at_once_at_any_open_stage(self):
		new = make_callable_lead(None, "Plan Given New", GROWTHX)
		warm = make_callable_lead(OTHER_BD, "Plan Given Interested", GROWTHX)
		frappe.db.set_value("Lead", warm, "tbo_stage", "Positive / Interested")
		slot_lead = make_callable_lead(BD, "Plan Slot", GROWTHX)
		make_call_batch(BD, GROWTHX, [slot_lead])
		result = handout.assign_leads(GROWTHX, BD, [new, warm])
		self.assertEqual((result["assigned"], result["queued"]), (2, 2))
		# first, before the slot's own calls
		self.assertCountEqual(self.pending_of(BD)[:2], [new, warm])
		self.assertIn(slot_lead, self.pending_of(BD))
		self.assertEqual(self.pending_of(OTHER_BD), [])
		frappe.set_user(BD)
		view = reads.get_my_calls()
		self.assertEqual(view["pending"][0]["reason"], "Assigned to you")
		self.assertEqual(view["batch"]["slot"], "Day")

	def test_a_given_lead_leaves_todays_calls_when_called_moved_or_taken_back(self):
		leads = [make_callable_lead(OTHER_BD, f"Plan Leaves {i}", GROWTHX) for i in range(3)]
		for lead in leads:
			frappe.db.set_value("Lead", lead, "tbo_stage", "Contacted")
		handout.assign_leads(GROWTHX, BD, leads)
		called, moved, taken = leads
		self.assertCountEqual(self.pending_of(BD), leads)
		frappe.set_user(BD)
		item = next(row for row in CallQueue(BD, now_datetime()).pending if row.lead == called)
		outcomes.record(item.name, "Connected")
		frappe.set_user("Administrator")
		self.assertCountEqual(self.pending_of(BD), [moved, taken])
		doc = frappe.get_doc("Lead", moved)
		doc.tbo_stage = "Follow-up Required"
		doc.save(ignore_permissions=True)
		self.assertEqual(self.pending_of(BD), [taken])
		handout.unassign_leads(GROWTHX, [taken])
		self.assertEqual(self.pending_of(BD), [])

	def test_a_given_lead_that_cannot_be_called_is_owned_but_not_queued(self):
		lead = make_callable_lead(OTHER_BD, "Plan Closed", GROWTHX)
		frappe.db.set_value("Lead", lead, "tbo_stage", "On Hold")
		result = handout.assign_leads(GROWTHX, BD, [lead])
		self.assertEqual((result["assigned"], result["queued"]), (1, 0))
		self.assertEqual(self.pending_of(BD), [])

	def test_giving_leads_twice_makes_two_batches_and_the_slot_does_not_repeat_them(self):
		first, second = (make_callable_lead(None, f"Plan Twice {i}", GROWTHX) for i in range(2))
		handout.assign_leads(GROWTHX, BD, [first])
		handout.assign_leads(GROWTHX, BD, [second])
		clock.run_call_batch_clock()
		self.assertCountEqual(self.pending_of(BD), [first, second])
		slots = frappe.get_all("TBO Call Batch", filters={"user": BD, "department": GROWTHX}, pluck="slot")
		self.assertCountEqual(slots, ["Assigned", "Assigned +2", "Day"])

	def test_leads_go_back_to_the_pool(self):
		lead = make_callable_lead(BD, "Plan Back", GROWTHX)
		result = handout.unassign_leads(GROWTHX, [lead])
		self.assertEqual(result["unassigned"], 1)
		self.assertFalse(self.owner_of(lead))
		self.assertNotIn(BD, self.open_assignees(lead))
		self.assertEqual(handout.unassign_leads(GROWTHX, [lead])["skipped"][0]["name"], lead)

	def test_handing_out_is_refused_outside_the_department_and_its_planners(self):
		hotel = make_callable_lead(BD, "Plan Hotel Elsewhere", STAYVEX)
		with self.assertRaises(frappe.ValidationError):
			handout.assign_leads(GROWTHX, OUTSIDER, count=1)
		self.assertEqual(handout.assign_leads(GROWTHX, OTHER_BD, [hotel])["assigned"], 0)
		with self.assertRaises(frappe.ValidationError):
			handout.assign_leads(GROWTHX, BD, count=1, product="Foamia")
		frappe.set_user(HEAD)
		with self.assertRaises(frappe.PermissionError):
			handout.unassign_leads(STAYVEX, [hotel])
		frappe.set_user(OUTSIDER)
		with self.assertRaises(frappe.PermissionError):
			handout.department_leads(GROWTHX)

	# ---------- the daily auto-assign (§14) ----------

	def auto_run(self, at: str = "2026-11-11 11:05:00"):
		"""The auto-assign of the test departments at `at` (11 Nov 2026 is a Wednesday)."""
		return auto_assign.run_auto_assign(at, departments=DEPARTMENTS)

	def test_auto_assign_tops_a_planned_member_up_to_the_plan_at_the_set_time(self):
		self.plan([BD], "PhoebiX", {"Day": 3})
		make_callable_lead(BD, "Plan Auto Uncalled", GROWTHX, tbo_product="PhoebiX")
		pool = self.unassigned(4, "PhoebiX")
		self.unassigned(2, "BillaX")
		self.assertEqual(self.auto_run("2026-11-11 10:55:00"), {})
		done = self.auto_run()
		# 3 planned, 1 of PhoebiX still uncalled: 2 more; OTHER_BD has no plan
		self.assertEqual(done[GROWTHX], {BD: 2})
		self.assertEqual(sum(self.owner_of(lead) == BD for lead in pool), 2)
		self.assertEqual(
			frappe.db.get_value("TBO Lead Department", GROWTHX, "auto_assigned_on"), getdate("2026-11-11")
		)
		# once a day
		self.assertEqual(self.auto_run("2026-11-11 15:00:00"), {})

	def test_a_member_handed_leads_by_hand_today_is_left_alone(self):
		self.plan([BD, OTHER_BD], "PhoebiX", {"Day": 2})
		handout.assign_leads(GROWTHX, BD, self.unassigned(1, "PhoebiX"))
		self.unassigned(5, "PhoebiX")
		done = auto_assign.assign_department(frappe.get_doc("TBO Lead Department", GROWTHX), getdate())
		self.assertEqual(done, {OTHER_BD: 2})

	def test_auto_assign_leaves_out_a_disabled_member(self):
		self.plan([BD, OTHER_BD], "PhoebiX", {"Day": 2})
		self.unassigned(4, "PhoebiX")
		frappe.db.set_value("User", OTHER_BD, "enabled", 0)
		self.addCleanup(frappe.db.set_value, "User", OTHER_BD, "enabled", 1)
		done = auto_assign.assign_department(frappe.get_doc("TBO Lead Department", GROWTHX), getdate())
		self.assertEqual(done, {BD: 2})

	def test_auto_assign_skips_sundays_and_the_saturdays_set(self):
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		sunday, first_saturday, second_saturday = "2026-11-15", "2026-11-07", "2026-11-14"
		self.assertTrue(auto_assign.skips(department, sunday))
		self.assertTrue(auto_assign.skips(department, second_saturday))
		self.assertFalse(auto_assign.skips(department, first_saturday))
		department.auto_assign_skip_sunday = 0
		department.auto_assign_skip_saturdays = "None"
		self.assertFalse(auto_assign.skips(department, sunday))
		self.assertFalse(auto_assign.skips(department, second_saturday))
		department.auto_assign_skip_saturdays = "2nd and 4th"
		self.assertTrue(auto_assign.skips(department, "2026-11-28"))

	def test_the_auto_assign_rules_are_read_and_saved_with_the_call_rules(self):
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		rules = settings.serialize(department)
		self.assertEqual(
			(rules["auto_assign"], rules["auto_assign_at"], rules["auto_assign_skip_saturdays"]),
			(1, "11:00", "2nd"),
		)
		settings.apply(department, {"auto_assign_at": "10:30", "auto_assign_skip_saturdays": "All"})
		self.assertEqual(settings.serialize(department)["auto_assign_at"], "10:30")
		self.assertRaises(frappe.ValidationError, settings.apply, department, {"auto_assign_at": "soon"})
		self.assertRaises(
			frappe.ValidationError, settings.apply, department, {"auto_assign_skip_saturdays": "3rd"}
		)

	# ---------- planning by industry (a department without products) ----------

	def by_industry(self):
		for name in ("Test Plan Hotels", "Test Plan Hospitals"):
			make_industry(name)
		self.addCleanup(delete_industries, ("Test Plan Hotels", "Test Plan Hospitals"))
		hotels = [
			make_callable_lead(None, f"Plan Hotel Pool {i}", STAYVEX, industry="Test Plan Hotels")
			for i in range(3)
		]
		make_callable_lead(None, "Plan Hospital Pool", STAYVEX, industry="Test Plan Hospitals")
		return hotels

	def test_a_department_without_products_plans_and_hands_out_by_industry(self):
		hotels = self.by_industry()
		result = self.plan([BD], sizes={"Day": 2}, department=STAYVEX, industry="Test Plan Hotels")
		[member] = [row for row in result["members"] if row["user"] == BD]
		self.assertEqual(member["industry"], "Test Plan Hotels")
		self.assertTrue(member["has_plan"])
		self.assertEqual(result["unassigned_industries"]["Test Plan Hotels"], 3)
		self.assertIn("Test Plan Hospitals", result["industries"])
		self.assertEqual(
			handout.assign_leads(STAYVEX, BD, count=5, industry="Test Plan Hotels")["assigned"], 3
		)
		self.assertEqual({self.owner_of(lead) for lead in hotels}, {BD})
		mine = handout.department_leads(STAYVEX, BD, industry="Test Plan Hotels")
		self.assertEqual((mine["total"], mine["industries"]), (3, {"Test Plan Hotels": 3}))
		self.assertRaises(
			frappe.ValidationError, self.plan, [BD], department=STAYVEX, industry="No Such Industry"
		)

	def test_the_batches_and_the_auto_assign_follow_the_plans_industry(self):
		self.by_industry()
		self.plan([BD], sizes={"Day": 1}, department=STAYVEX, industry="Test Plan Hospitals")
		department = frappe.get_doc("TBO Lead Department", STAYVEX)
		self.assertEqual(campaign_of(department, user=BD)["industry"], "test plan hospitals")
		with patch("tbo_smart.sales.call_batches.auto_assign.is_off_today", return_value=None):
			done = auto_assign.assign_department(department, getdate())
		self.assertEqual(done, {BD: 1})
		[lead] = frappe.get_all(
			"Lead", filters={"tbo_department": STAYVEX, "lead_owner": BD}, pluck="industry"
		)
		self.assertEqual(lead, "Test Plan Hospitals")

	# ---------- planning by district ----------

	def in_districts(self) -> list[str]:
		ernakulam = [
			make_callable_lead(
				None, f"Plan Ernakulam Pool {i}", GROWTHX, tbo_product="PhoebiX", tbo_district="Ernakulam"
			)
			for i in range(3)
		]
		make_callable_lead(None, "Plan Kannur Pool", GROWTHX, tbo_product="BillaX", tbo_district="Kannur")
		return ernakulam

	def test_a_plan_calls_for_a_district_and_its_leads_are_counted_listed_and_given(self):
		ernakulam = self.in_districts()
		result = self.plan([BD], "PhoebiX", {"Day": 2}, district=" Ernakulam ")
		[member] = [row for row in result["members"] if row["user"] == BD]
		self.assertEqual(member["district"], "Ernakulam")
		self.assertTrue(member["has_plan"])
		self.assertEqual(result["districts"], ["Ernakulam", "Kannur"])
		self.assertEqual(result["unassigned_districts"]["Ernakulam"]["products"], {"PhoebiX": 3})
		self.assertEqual(result["unassigned_districts"]["Kannur"]["products"], {"BillaX": 1})
		self.assertEqual(
			handout.assign_leads(GROWTHX, BD, count=5, product="PhoebiX", district="Ernakulam")["assigned"], 3
		)
		self.assertEqual({self.owner_of(lead) for lead in ernakulam}, {BD})
		mine = handout.department_leads(GROWTHX, BD, district="Ernakulam")
		self.assertEqual((mine["total"], mine["districts"]), (3, {"Ernakulam": 3}))
		self.assertEqual({row["district"] for row in mine["rows"]}, {"Ernakulam"})
		self.assertEqual(handout.department_leads(GROWTHX, district="-")["total"], 0)
		# the plan stays when the department's people are saved again in Settings
		departments.save_department({"members": [BD, OTHER_BD]}, GROWTHX)
		self.assertEqual(plans.plan_district(frappe.get_doc("TBO Lead Department", GROWTHX), BD), "Ernakulam")
		members = {row["user"]: row for row in self.plan([BD], clear=1)["members"]}
		self.assertIsNone(members[BD]["district"])

	def test_a_district_typed_two_ways_is_one_district(self):
		make_callable_lead(None, "Plan Kochi 1", GROWTHX, tbo_district="Kochi")
		make_callable_lead(None, "Plan Kochi 2", GROWTHX, tbo_district="kochi ")
		result = plans.serialize(frappe.get_doc("TBO Lead Department", GROWTHX), getdate())
		[place] = result["districts"]
		self.assertEqual(place.casefold(), "kochi")
		self.assertEqual(
			result["unassigned_districts"], {place: {"products": {"": 2}, "industries": {"": 2}}}
		)

	def test_the_batches_the_auto_assign_and_calling_for_follow_the_plans_district(self):
		self.in_districts()
		self.plan([BD], sizes={"Day": 1}, district="Kannur")
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		self.assertEqual(campaign_of(department, user=BD)["district"], "kannur")
		self.assertEqual(focus.option_of(department, BD)["locked_district"], "Kannur")
		with patch("tbo_smart.sales.call_batches.auto_assign.is_off_today", return_value=None):
			done = auto_assign.assign_department(department, getdate())
		self.assertEqual(done, {BD: 1})
		[district] = frappe.get_all(
			"Lead", filters={"tbo_department": GROWTHX, "lead_owner": BD}, pluck="tbo_district"
		)
		self.assertEqual(district, "Kannur")

	def test_the_campaign_district_is_the_only_district_a_plan_can_take(self):
		frappe.db.set_value("TBO Lead Department", GROWTHX, "campaign_district", "Kannur")
		self.assertRaises(frappe.ValidationError, self.plan, [BD], district="Ernakulam")
		result = self.plan([BD], district="kannur")
		self.assertEqual(result["campaign_district"], "Kannur")

	# ---------- each slot split by district ----------

	def split(self, users=(BD,), department=GROWTHX, **slots):
		"""Save `users`' plan with each slot (keyword: label) as [(district, calls)]; "" is Mixed."""
		return plans.save_call_plan(
			department,
			list(users),
			slot_districts={
				label: [{"district": district, "calls": calls} for district, calls in shares]
				for label, shares in slots.items()
			},
		)

	def test_a_slot_split_by_district_is_saved_and_read_back(self):
		result = self.split(Day=[("", 10), (" Idukki ", 20), ("Kannur", 0)])
		[member] = [row for row in result["members"] if row["user"] == BD]
		# Mixed is listed last; a row of 0 calls is dropped; the slot's size is the total
		self.assertEqual(
			member["slot_districts"],
			{"Day": [{"district": "Idukki", "calls": 20}, {"district": "", "calls": 10}]},
		)
		self.assertEqual((member["sizes"], member["total"]), ({"Day": 30}, 30))
		self.assertIsNone(member["district"])
		self.assertTrue(member["has_plan"])
		# a member without a plan reads as one Mixed share of the slot's size
		[other] = [row for row in result["members"] if row["user"] == OTHER_BD]
		self.assertEqual(other["slot_districts"], {"Day": [{"district": "", "calls": 50}]})
		# a split replaces the plan's one district
		self.plan([BD], sizes={"Day": 5}, district="Kannur")
		self.split(Day=[("Idukki", 5)])
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		self.assertEqual(plans.plan_district(department, BD), "")
		# kept when the department's people are saved again, gone when the plan is removed
		departments.save_department({"members": [BD, OTHER_BD]}, GROWTHX)
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		self.assertEqual(plans.slot_shares(department, BD, plans.slots_of(department)[0]), [("Idukki", 5)])
		members = {row["user"]: row for row in self.plan([BD], clear=1)["members"]}
		self.assertFalse(members[BD]["has_plan"])
		self.assertEqual(members[BD]["slot_districts"], {"Day": [{"district": "", "calls": 50}]})

	def test_a_plan_by_district_of_no_calls_hands_out_nothing(self):
		self.unassigned(2)
		self.split(Day=[])
		clock.run_call_batch_clock()
		self.assertEqual(self.batches_of(BD), [])

	def test_wrong_slot_districts_are_refused(self):
		for slots in (
			{"Day": [("Idukki", 5), ("idukki", 5)]},
			{"Day": [("", 5), ("", 5)]},
			{"Night": [("Idukki", 5)]},
			{"Day": [("Idukki", 501)]},
			{"Day": [("Idukki", 300), ("Kannur", 201)]},
		):
			with self.subTest(slots=slots), self.assertRaises(frappe.ValidationError):
				self.split(**slots)
		with self.assertRaises(frappe.ValidationError):
			plans.save_call_plan(GROWTHX, [BD], slot_districts={"Day": "Idukki"})
		frappe.db.set_value("TBO Lead Department", GROWTHX, "campaign_district", "Kannur")
		with self.assertRaises(frappe.ValidationError):
			self.split(Day=[("Idukki", 5)])
		self.split(Day=[("kannur", 5), ("", 5)])

	def test_the_clock_fills_each_district_of_the_slot_then_mixed(self):
		ernakulam = self.in_districts()
		kannur = frappe.get_all(
			"Lead", filters={"tbo_department": GROWTHX, "tbo_district": "Kannur"}, pluck="name"
		)
		mine = make_callable_lead(BD, "Plan Kannur Mine", GROWTHX, tbo_district="Kannur")
		self.split(Day=[("", 1), ("Kannur", 2)])
		clock.run_call_batch_clock()
		[batch] = self.batches_of(BD)
		leads = self.leads_in(batch)
		self.assertEqual(len(leads), 3)
		# Kannur first: their own Kannur lead, then the pool's; Mixed takes one of the rest
		self.assertEqual(set(leads[:2]), {mine, *kannur})
		self.assertIn(leads[2], ernakulam)

	def test_the_next_batch_follows_the_slots_districts(self):
		ernakulam = self.in_districts()
		self.split(Day=[("Ernakulam", 2)])
		result = create_next_batch(BD, CallQueue(BD, now_datetime()), GROWTHX, {"district": "Kannur"})
		self.assertTrue(result["created"])
		self.assertEqual(result["size"], 2)
		self.assertTrue(set(self.leads_in(result["batch"])) <= set(ernakulam))

	def test_the_days_shares_add_up_every_slot(self):
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		department.set(
			"call_slots",
			[
				{"label": "Morning", "start_time": "10:00:00", "end_time": "13:00:00", "size": 40},
				{"label": "Afternoon", "start_time": "14:00:00", "end_time": "18:00:00", "size": 30},
			],
		)
		department.save(ignore_permissions=True)
		self.split(Morning=[("Kochi", 40)], Afternoon=[("Idukki", 20), ("", 10)])
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		self.assertEqual(plans.day_shares(department, BD), [("Kochi", 40), ("Idukki", 20), ("", 10)])
		self.assertEqual(plans.plan_total(department, BD), 70)
		# a slot left out of the split keeps its size, from the plan's one district (none: Mixed)
		self.split(Afternoon=[("kochi", 10)])
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		self.assertEqual(plans.day_shares(department, BD), [("kochi", 10), ("", 40)])

	def test_auto_assign_tops_up_each_district_then_mixed(self):
		self.in_districts()
		make_callable_lead(BD, "Plan Ernakulam Mine", GROWTHX, tbo_district="Ernakulam")
		make_callable_lead(BD, "Plan Wayanad Mine", GROWTHX, tbo_district="Wayanad")
		self.split(Day=[("Ernakulam", 2), ("Kannur", 1), ("", 1)])
		department = frappe.get_doc("TBO Lead Department", GROWTHX)
		with patch("tbo_smart.sales.call_batches.auto_assign.is_off_today", return_value=None):
			# Ernakulam: 2 planned, 1 of theirs uncalled; Kannur: 1, none; Mixed: their Wayanad lead
			self.assertEqual(
				auto_assign.missing(department, BD, getdate()), [("Ernakulam", 1), ("Kannur", 1)]
			)
			done = auto_assign.assign_department(department, getdate())
		self.assertEqual(done, {BD: 2})
		owned = frappe.get_all(
			"Lead", filters={"tbo_department": GROWTHX, "lead_owner": BD}, pluck="tbo_district"
		)
		self.assertEqual(sorted(owned), ["Ernakulam", "Ernakulam", "Kannur", "Wayanad"])
