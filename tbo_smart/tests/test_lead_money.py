import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, nowdate

from tbo_smart.api import hub_leads as hub
from tbo_smart.api import lead_quotation
from tbo_smart.lead_pipeline import money
from tbo_smart.lead_pipeline.quotations import ACCEPTED, SENT
from tbo_smart.test_utils import (
	age_lead,
	configure_quotation_approval,
	deal_customer,
	delete_owner_lead_records,
	disable_lead_quotations,
	disable_proposals,
	disable_sales_hierarchy,
	enable_lead_quotations,
	enable_proposals,
	make_customer,
	make_customer_invoice,
	make_finance_deal,
	make_invoice_from_order,
	make_lead,
	make_outgoing_email_account,
	make_payment_terms_template,
	make_quotation_item,
	make_receipt,
	make_sent_proposal,
	make_user,
	save_lead_quotation,
	set_leaf_customer_group,
	set_smart_lead_settings,
)

HUB = "money.hub@tbosmart.test"
BDE = "money.bde@tbosmart.test"
BDE2 = "money.bde2@tbosmart.test"
MANAGER = "money.manager@tbosmart.test"
OWNERS = (BDE, BDE2, MANAGER)
SERVICE = "TBO Smart Money Implementation"
TEMPLATE = "ERPNext Implementation"
TERMS = "TBO Smart Money 40-60"
ADVANCE, SECOND = "TBO Smart Money Advance", "TBO Smart Money Second split"


class LeadMoneyTestCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_user(BDE, ["Sales User", "Business Development Executive"])
		make_user(BDE2, ["Sales User", "Business Development Executive"])
		make_user(MANAGER, ["Sales Manager"])
		disable_sales_hierarchy(OWNERS)
		set_leaf_customer_group()
		make_quotation_item(SERVICE)
		make_outgoing_email_account()
		make_payment_terms_template(TERMS, [(ADVANCE, 40, 0), (SECOND, 60, 45)])
		frappe.db.commit()  # nosemgrep

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		delete_owner_lead_records(OWNERS)
		disable_proposals()
		disable_lead_quotations()
		frappe.db.commit()  # nosemgrep
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Administrator")
		delete_owner_lead_records(OWNERS)
		enable_lead_quotations()
		configure_quotation_approval(enabled=0)
		self.lead = make_lead(
			BDE,
			"Asha Menon",
			company_name=f"Malabar Spices {frappe.generate_hash(length=6)}",
			email_id=f"asha.{frappe.generate_hash(length=6)}@malabar.example",
		)
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")

	def money(self, acting_user: str = BDE, **filters) -> dict:
		return hub.get_proposal_money(acting_user=acting_user, **filters)

	def splits_of(self, result: dict, lead: str) -> list[dict]:
		return [row for row in result["splits"] if row["lead"] == lead]


class TestLeadIntake(LeadMoneyTestCase):
	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		self.second = make_lead(BDE, "Ravi Kumar")
		self.yesterday = make_lead(BDE, "Yesterday")
		age_lead(self.yesterday, 1)
		# copied in from the old CRM today: nobody took it today
		self.imported = make_lead(BDE, "Imported", crm_lead_ref="tboindia-old:CRM-LEAD-2025-00001")
		self.theirs = make_lead(BDE2, "Elsewhere")
		frappe.set_user(HUB)

	def intake(self, acting_user: str, **filters) -> dict:
		return hub.get_lead_intake(add_days(nowdate(), -1), nowdate(), acting_user=acting_user, **filters)

	def counts(self, day: dict) -> dict:
		"""This test's owners' counts (other tests' leads of today may be on the site too)."""
		return {row["user"]: row["count"] for row in day["by_owner"] if row["user"] in OWNERS}

	def test_counts_each_day_by_owner_without_imports(self):
		today, yesterday = self.intake(MANAGER)["days"]
		self.assertEqual(getdate(today["date"]), getdate(nowdate()))
		self.assertEqual(self.counts(today), {BDE: 2, BDE2: 1})
		self.assertEqual(today["total"], sum(row["count"] for row in today["by_owner"]))
		self.assertEqual(self.counts(yesterday), {BDE: 1})
		mine = next(row for row in today["by_owner"] if row["user"] == BDE)
		self.assertEqual(mine["full_name"], frappe.utils.get_fullname(BDE))

	def test_follows_the_scope_and_owner(self):
		mine = self.intake(BDE)
		self.assertEqual(self.counts(mine["days"][0]), {BDE: 2})
		self.assertEqual([row["user"] for row in mine["people"]], [BDE])
		everyone = self.intake(MANAGER)
		self.assertTrue({BDE, BDE2} <= {row["user"] for row in everyone["people"]})
		# the manager holds no Sales User role: not a salesperson with a target
		self.assertNotIn(MANAGER, {row["user"] for row in everyone["people"]})
		self.assertEqual(self.counts(self.intake(MANAGER, owner=BDE2)["days"][0]), {BDE2: 1})
		self.assertRaises(frappe.PermissionError, self.intake, BDE, owner=BDE2)
		self.assertRaises(
			frappe.ValidationError, hub.get_lead_intake, "2026-01-01", "2026-06-01", acting_user=MANAGER
		)

	def test_the_intake_metric_lists_the_leads_taken(self):
		rows = hub.list_leads(
			metric="intake",
			period="custom",
			from_date=nowdate(),
			to_date=nowdate(),
			acting_user=MANAGER,
			page_length=100,
		)["rows"]
		names = {row["name"] for row in rows}
		self.assertTrue({self.lead, self.second, self.theirs} <= names)
		self.assertFalse({self.imported, self.yesterday} & names)


class TestRowStatus(LeadMoneyTestCase):
	def test_a_row_shows_its_latest_quotation_and_proposal(self):
		enable_proposals()
		set_smart_lead_settings(proposal_service_item=None, proposal_day_rate=0)
		bare = make_lead(BDE, "No proposal yet")
		proposal, _token = make_sent_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		rows = {row["name"]: row for row in hub.list_leads(acting_user=BDE)["rows"]}
		quotation = rows[self.lead]["latest_quotation"]
		self.assertEqual(quotation["name"], frappe.db.get_value("TBO Proposal", proposal, "quotation"))
		self.assertEqual(quotation["tbo_quote_status"], SENT)
		self.assertTrue(quotation["tbo_sent_on"])
		self.assertEqual(
			flt(quotation["grand_total"]),
			flt(frappe.db.get_value("Quotation", quotation["name"], "grand_total")),
		)
		self.assertEqual(
			{key: rows[self.lead]["latest_proposal"][key] for key in ("name", "document_type", "status")},
			{"name": proposal, "document_type": "Proposal", "status": "Sent"},
		)
		self.assertIsNone(rows[bare]["latest_quotation"])
		self.assertIsNone(rows[bare]["latest_proposal"])


class TestCollections(LeadMoneyTestCase):
	def test_a_sent_proposal_splits_by_its_payment_milestones(self):
		enable_proposals()
		set_smart_lead_settings(proposal_service_item=None, proposal_day_rate=0)
		proposal, _token = make_sent_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		quotation = frappe.db.get_value("TBO Proposal", proposal, "quotation")
		total = flt(frappe.db.get_value("Quotation", quotation, "base_grand_total"))
		result = self.money()
		splits = self.splits_of(result, self.lead)
		# the quotation has only ERPNext's own 100% row: the proposal's milestones say the splits
		self.assertEqual([row["percent"] for row in splits], [30, 30, 30, 10])
		self.assertEqual({row["source"] for row in splits}, {"proposal"})
		self.assertEqual(
			{(row["document_type"], row["document"]) for row in splits}, {("Quotation", quotation)}
		)
		self.assertAlmostEqual(sum(row["amount"] for row in splits), total, places=2)
		self.assertEqual({row["due_date"] for row in splits}, {None})
		self.assertEqual({row["status"] for row in splits}, {money.UPCOMING})
		self.assertTrue(all(row["label"] for row in splits))
		self.assertEqual(splits[0]["lead_name"], "Asha Menon")
		self.assertEqual(splits[0]["lead_owner"], BDE)
		totals = result["totals"]
		self.assertEqual((totals["proposals_sent"], totals["proposals_value"]), (1, total))
		self.assertEqual(totals["to_collect"], total)
		self.assertEqual(result["by_month"]["undated"], total)
		self.assertEqual(totals["advances"], 0)
		# someone else's scope doesn't see it
		self.assertEqual(self.splits_of(self.money(BDE2), self.lead), [])
		# the hub's integration user, acting for nobody, reads the whole site (Divisions page)
		site = hub.get_proposal_money(period="month")
		self.assertEqual(len(self.splits_of(site, self.lead)), 4)
		self.assertGreaterEqual(site["totals"]["to_collect"], total)
		# anyone else still needs to be themselves
		frappe.set_user(BDE)
		self.assertRaises(frappe.PermissionError, hub.get_proposal_money, acting_user=BDE2)

	def test_an_order_settles_its_schedule_with_what_came_in(self):
		frappe.set_user(BDE)
		# the schedule falls due on Valid till: the advance in 5 days, the balance 45 days after it
		name = save_lead_quotation(
			self.lead, SERVICE, 100000, payment_terms_template=TERMS, valid_till=add_days(nowdate(), 5)
		)["name"]
		lead_quotation.mark_sent(name, "Manual", follow_up_days=0)
		frappe.set_user(HUB)
		quoted = self.splits_of(self.money(), self.lead)
		self.assertEqual([(row["label"], row["percent"]) for row in quoted], [(ADVANCE, 40), (SECOND, 60)])
		# a quotation isn't a commitment yet: its first split is due, the second comes later
		self.assertEqual([row["status"] for row in quoted], [money.DUE, money.UPCOMING])

		frappe.set_user(BDE)
		lead_quotation.set_quote_status(name, ACCEPTED)
		order = lead_quotation.make_sales_order(name)["sales_order"]
		frappe.set_user("Administrator")
		doc = frappe.get_doc("Sales Order", order)
		doc.submit()
		# ERPNext doesn't carry the quotation's payment terms to the order: the quotation's split it
		advance, second = flt(doc.base_grand_total) * 0.4, flt(doc.base_grand_total) * 0.6
		make_receipt("Sales Order", order, advance)
		frappe.set_user(HUB)

		result = self.money()
		splits = self.splits_of(result, self.lead)
		self.assertEqual({(row["document"], row["source"]) for row in splits}, {(order, "quotation")})
		self.assertEqual(
			[(row["label"], row["received"], row["outstanding"], row["status"]) for row in splits],
			[(ADVANCE, advance, 0, money.RECEIVED), (SECOND, 0, second, money.UPCOMING)],
		)
		self.assertEqual(getdate(splits[1]["due_date"]), getdate(add_days(nowdate(), 50)))
		totals = result["totals"]
		self.assertEqual((totals["advances"], totals["to_collect"], totals["overdue"]), (advance, second, 0))
		month = getdate(get_first_day(add_days(nowdate(), 50)))
		by_month = {getdate(row["month"]): row["amount"] for row in result["by_month"]["months"]}
		self.assertEqual(by_month[month], second)

		# the second split's day passes unpaid: the order's split is overdue. The advance's date moves
		# back too, since splits settle in due order and the second must not jump ahead of it.
		for term, days in ((ADVANCE, -10), (SECOND, -3)):
			frappe.db.set_value(
				"Payment Schedule",
				{"parenttype": "Quotation", "parent": name, "payment_term": term},
				"due_date",
				add_days(nowdate(), days),
			)
		result = self.money()
		self.assertEqual(self.splits_of(result, self.lead)[1]["status"], money.OVERDUE)
		self.assertEqual((result["totals"]["overdue"], result["by_month"]["overdue"]), (second, second))

		# paid in full: the order drops off the list
		frappe.set_user("Administrator")
		make_receipt("Sales Order", order, second)
		frappe.set_user(HUB)
		self.assertEqual(self.splits_of(self.money(), self.lead), [])

	def test_an_invoice_shows_on_the_lead_and_counts_in_its_period(self):
		frappe.set_user(BDE)
		name = save_lead_quotation(self.lead, SERVICE, 100000)["name"]
		lead_quotation.mark_sent(name, "Manual", follow_up_days=0)
		frappe.set_user(HUB)
		billing = hub.get_lead(self.lead, acting_user=BDE)["billing"]
		# quoted, nothing ordered or invoiced yet: the whole quotation is still to invoice
		self.assertTrue(billing["quoted"])
		self.assertEqual(
			(billing["ordered"], billing["invoiced"], billing["to_invoice"], billing["invoices"]),
			(0, 0, billing["quoted"], []),
		)

		frappe.set_user(BDE)
		lead_quotation.set_quote_status(name, ACCEPTED)
		order = lead_quotation.make_sales_order(name)["sales_order"]
		frappe.set_user("Administrator")
		doc = frappe.get_doc("Sales Order", order)
		doc.submit()
		invoice = make_invoice_from_order(order)
		total = flt(invoice.base_rounded_total) or flt(invoice.base_grand_total)
		paid = flt(total * 0.4, 2)
		make_receipt("Sales Invoice", invoice.name, paid)
		frappe.set_user(HUB)

		billing = hub.get_lead(self.lead, acting_user=BDE)["billing"]
		self.assertEqual(billing["orders"], [order])
		self.assertEqual(
			(billing["ordered"], billing["invoiced"], billing["received"], billing["outstanding"]),
			(flt(doc.base_grand_total), total, paid, flt(total - paid, 2)),
		)
		self.assertEqual(billing["to_invoice"], flt(max(flt(doc.base_grand_total) - total, 0), 2))
		# due today: owed, not overdue yet
		self.assertEqual(billing["overdue"], 0)
		(row,) = billing["invoices"]
		self.assertEqual(
			(row["name"], row["amount"], row["outstanding"], row["overdue"]),
			(invoice.name, total, flt(total - paid, 2), False),
		)
		# its details for the hub's invoice dialog: the order's lines, the totals, the receipt
		self.assertEqual(row["grand_total"], total)
		self.assertEqual(
			[(item["item_code"], item["amount"]) for item in row["items"]],
			[(line.item_code, flt(line.base_net_amount, 2)) for line in invoice.items],
		)
		(payment,) = row["payments"]
		self.assertEqual((payment["amount"], payment["advance"]), (paid, False))

		# the money totals count it in the month it was posted, and not in another; the receipt
		# against the invoice is collected
		result = self.money()
		totals = result["totals"]
		self.assertEqual((totals["invoiced"], totals["advances"]), (total, paid))
		# and the rows behind both totals
		(sold,), (receipt,) = result["invoices"], result["receipts"]
		self.assertEqual((sold["invoice"], sold["lead"], sold["amount"]), (invoice.name, self.lead, total))
		self.assertEqual(sold["lead_owner"], BDE)
		self.assertEqual(
			(receipt["document"], receipt["lead"], receipt["amount"]), (invoice.name, self.lead, paid)
		)
		last_month = getdate(add_months(get_first_day(nowdate()), -1))
		earlier = self.money(
			period="custom", from_date=str(last_month), to_date=str(add_days(get_first_day(nowdate()), -1))
		)
		self.assertEqual((earlier["totals"]["invoiced"], earlier["totals"]["advances"]), (0, 0))
		self.assertEqual((earlier["invoices"], earlier["receipts"]), ([], []))

		# past its due date and still owed: overdue
		frappe.db.set_value("Sales Invoice", invoice.name, "due_date", add_days(nowdate(), -1))
		billing = hub.get_lead(self.lead, acting_user=BDE)["billing"]
		self.assertEqual(
			(billing["overdue"], billing["invoices"][0]["overdue"]), (flt(total - paid, 2), True)
		)

	def test_two_proposals_of_a_lead_both_count_until_each_is_invoiced(self):
		frappe.set_user(BDE)
		names = [save_lead_quotation(self.lead, SERVICE, rate)["name"] for rate in (100000, 30000)]
		for name in names:
			lead_quotation.mark_sent(name, "Manual", follow_up_days=0)
			lead_quotation.set_quote_status(name, ACCEPTED)
		frappe.set_user("Administrator")
		first, second = (flt(frappe.db.get_value("Quotation", name, "base_grand_total")) for name in names)
		both = flt(first + second, 2)

		def billing():
			frappe.set_user(HUB)
			found = hub.get_lead(self.lead, acting_user=BDE)["billing"]
			return found["quoted"], found["ordered"], found["invoiced"], found["to_invoice"]

		def order_and_invoice(name):
			frappe.set_user(BDE)
			order = lead_quotation.make_sales_order(name)["sales_order"]
			frappe.set_user("Administrator")
			frappe.get_doc("Sales Order", order).submit()
			self.assertEqual(billing()[3], flt(both - invoiced, 2), "an order alone changes nothing")
			frappe.set_user("Administrator")
			invoice = make_invoice_from_order(order)
			return flt(invoice.base_rounded_total) or flt(invoice.base_grand_total)

		invoiced = 0
		self.assertEqual(billing(), (both, 0, 0, both))
		totals = self.money()["totals"]
		self.assertEqual((totals["proposals_sent"], totals["proposals_value"]), (1, both))
		self.assertEqual(totals["to_collect"], both)

		# one ordered and invoiced: the other is still to invoice and to collect
		invoiced = order_and_invoice(names[0])
		self.assertEqual(billing(), (both, first, invoiced, flt(both - invoiced, 2)))
		self.assertEqual(self.money()["totals"]["to_collect"], both)

		invoiced += order_and_invoice(names[1])
		self.assertEqual(billing(), (both, both, invoiced, flt(max(both - invoiced, 0), 2)))
		totals = self.money()["totals"]
		self.assertEqual((totals["invoiced"], totals["to_collect"]), (invoiced, both))

	def test_an_invoice_made_by_hand_counts_through_the_deal_or_the_customer_from_the_lead(self):
		frappe.set_user("Administrator")
		# to the lead's deal, due yesterday and unpaid
		deal = make_finance_deal(BDE, tbo_lead=self.lead)
		by_deal = make_customer_invoice(deal_customer(deal), 1000, due_in=-1, opportunity=deal)
		# to a customer made from the lead (From Lead), paid in full
		customer = make_customer(f"TBO Money From Lead {frappe.generate_hash(length=6)}")
		frappe.db.set_value("Customer", customer, "lead_name", self.lead)
		by_customer = make_customer_invoice(customer, 500)
		make_receipt("Sales Invoice", by_customer.name)
		# someone else's customer: never this lead's
		make_customer_invoice(make_customer(f"TBO Money Other {frappe.generate_hash(length=6)}"), 700)
		frappe.set_user(HUB)

		def total(invoice):
			return flt(invoice.base_rounded_total) or flt(invoice.base_grand_total)

		billing = hub.get_lead(self.lead, acting_user=BDE)["billing"]
		# no quotation or order, yet the invoices show
		self.assertEqual([row["name"] for row in billing["invoices"]], [by_deal.name, by_customer.name])
		self.assertEqual(
			(billing["invoiced"], billing["received"], billing["outstanding"], billing["overdue"]),
			(
				flt(total(by_deal) + total(by_customer), 2),
				total(by_customer),
				total(by_deal),
				total(by_deal),
			),
		)
		self.assertEqual((billing["quoted"], billing["to_invoice"]), (0, 0))
		paid = billing["invoices"][1]
		self.assertEqual([item["amount"] for item in paid["items"]], [flt(by_customer.base_net_total, 2)])
		self.assertEqual([payment["amount"] for payment in paid["payments"]], [total(by_customer)])

		# both count in the period's invoiced money; the other customer's doesn't
		result = self.money(period="custom", from_date=add_days(nowdate(), -1), to_date=nowdate())
		self.assertEqual(result["totals"]["invoiced"], flt(total(by_deal) + total(by_customer), 2))
		self.assertEqual(
			{(row["invoice"], row["lead"]) for row in result["invoices"]},
			{(by_deal.name, self.lead), (by_customer.name, self.lead)},
		)
		# the receipt for the invoice made by hand is collected
		self.assertEqual(result["totals"]["advances"], total(by_customer))

	def test_a_paid_invoice_made_by_hand_settles_the_quotation_splits(self):
		other = make_lead(BDE, "Ravi Kumar")
		frappe.set_user(BDE)
		quotations = {}
		for lead in (self.lead, other):
			name = save_lead_quotation(
				lead, SERVICE, 100000, payment_terms_template=TERMS, valid_till=add_days(nowdate(), 5)
			)["name"]
			lead_quotation.mark_sent(name, "Manual", follow_up_days=0)
			quotations[lead] = name
		frappe.set_user("Administrator")
		total = flt(frappe.db.get_value("Quotation", quotations[self.lead], "base_grand_total"))
		advance, second = flt(total * 0.4, 2), flt(total * 0.6, 2)
		# no Sales Order: the invoice is typed by hand to the customer made from the lead
		customer = make_customer(f"TBO Money By Hand {frappe.generate_hash(length=6)}")
		frappe.db.set_value("Customer", customer, "lead_name", self.lead)
		invoice = make_customer_invoice(customer, total)
		frappe.set_user(HUB)
		# invoiced but unpaid: both quotations are still to collect in full
		self.assertEqual(self.money()["totals"]["to_collect"], flt(total * 2, 2))

		frappe.set_user("Administrator")
		make_receipt("Sales Invoice", invoice.name, advance)
		frappe.set_user(HUB)
		result = self.money()
		self.assertEqual(
			[
				(row["document"], row["label"], row["received"], row["outstanding"], row["status"])
				for row in self.splits_of(result, self.lead)
			],
			[
				(quotations[self.lead], ADVANCE, advance, 0, money.RECEIVED),
				(quotations[self.lead], SECOND, 0, second, money.UPCOMING),
			],
		)
		# the other lead's quotation keeps its splits whole
		self.assertEqual([row["received"] for row in self.splits_of(result, other)], [0, 0])
		totals = result["totals"]
		self.assertEqual((totals["advances"], totals["to_collect"]), (advance, flt(total + second, 2)))

		# paid in full: the quotation drops off the list
		frappe.set_user("Administrator")
		make_receipt("Sales Invoice", invoice.name)
		frappe.set_user(HUB)
		result = self.money()
		self.assertEqual(self.splits_of(result, self.lead), [])
		self.assertEqual(result["totals"]["to_collect"], total)

	def test_an_advance_pulled_into_the_invoice_is_collected_once(self):
		frappe.set_user(BDE)
		name = save_lead_quotation(self.lead, SERVICE, 100000)["name"]
		lead_quotation.mark_sent(name, "Manual", follow_up_days=0)
		lead_quotation.set_quote_status(name, ACCEPTED)
		order = lead_quotation.make_sales_order(name)["sales_order"]
		frappe.set_user("Administrator")
		doc = frappe.get_doc("Sales Order", order)
		doc.submit()
		advance = flt(flt(doc.base_grand_total) * 0.4, 2)
		make_receipt("Sales Order", order, advance)
		# the invoice pulls the advance in: ERPNext moves the receipt's allocation onto the invoice
		invoice = make_invoice_from_order(order, submit=False)
		invoice.allocate_advances_automatically = 1
		invoice.set_advances()
		invoice.save()
		invoice.submit()
		self.assertTrue(invoice.advances)
		frappe.set_user(HUB)
		result = self.money()
		self.assertEqual(result["totals"]["advances"], advance)
		self.assertEqual([row["amount"] for row in result["receipts"]], [advance])

	def test_a_lead_with_no_quotation_or_order_has_no_billing(self):
		self.assertIsNone(hub.get_lead(self.lead, acting_user=BDE)["billing"])

	def test_splits_settle_in_due_order(self):
		splits = money.ProposalMoney.document_splits("Sales Order", "SO-1", 1000, [], [("A", 30), ("B", 70)])
		money.settle(splits, 500)
		self.assertEqual([(row["received"], row["outstanding"]) for row in splits], [(300, 0), (200, 500)])
		whole = money.ProposalMoney.document_splits("Quotation", "Q-1", 1000, [], [])
		self.assertEqual(
			[(row["percent"], row["amount"], row["due_date"]) for row in whole], [(100, 1000, None)]
		)
