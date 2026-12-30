import json
from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate, nowdate

from tbo_smart.api import hub_leads, lead_quotation
from tbo_smart.api import hub_proposals as hub
from tbo_smart.api import proposal_page as page
from tbo_smart.lead_pipeline import brd, document_steps, srs
from tbo_smart.lead_pipeline import client_documents as documents
from tbo_smart.lead_pipeline import document_types as kinds
from tbo_smart.lead_pipeline import proposals as p
from tbo_smart.lead_pipeline import quotations as q
from tbo_smart.lead_pipeline.statuses import CLOSED_WON, NEGOTIATION, PROPOSAL_SENT
from tbo_smart.lead_pipeline.transitions import advance_lead
from tbo_smart.sales.opportunity import make_opportunity
from tbo_smart.sales.stages import won_refusal
from tbo_smart.test_utils import (
	accept_as_client,
	assign_lead_to,
	brd_answer,
	call_as_guest,
	change_lead_stage,
	client_page_html,
	configure_ai_providers,
	configure_quotation_approval,
	decline_as_client,
	delete_owner_lead_records,
	disable_client_documents,
	disable_lead_pipeline,
	disable_lead_quotations,
	disable_proposals,
	disable_smart_leads,
	enable_client_documents,
	enable_lead_pipeline,
	enable_proposals,
	make_accepted_proposal,
	make_accepted_quotation_document,
	make_approved_brd,
	make_approved_document,
	make_content_lead,
	make_customer,
	make_customised_proposal,
	make_gst_template,
	make_hub_document,
	make_hub_document_from_lead,
	make_hub_proposal,
	make_lead,
	make_outgoing_email_account,
	make_pdf_bytes,
	make_plan_document,
	make_quotation_item,
	make_sent_proposal,
	make_signed_agreement,
	make_user,
	mark_hub_accepted,
	mark_hub_sent_outside,
	mock_ai,
	price_hub_proposal,
	send_hub_proposal,
	set_leaf_customer_group,
	set_segment_rates,
	set_smart_lead_settings,
	skip_hub_steps,
	srs_answer,
)

HUB = "docs.hub@tbosmart.test"
BDE = "docs.bde@tbosmart.test"
# assigned to a lead (may write it) without owning it
OTHER_BDE = "docs.other@tbosmart.test"
MANAGER = "docs.manager@tbosmart.test"
OWNERS = (BDE,)
SERVICE = "TBO Smart Document Implementation"
# the customisation days' service item in ERPNext's Day, which takes fractions (Nos doesn't)
DAY_SERVICE = "TBO Smart Document Day"
TEMPLATE = "ERPNext Implementation"


class ClientDocumentTestCase(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(HUB, ["System Manager", "Hub Integration"])
		make_user(BDE, ["Sales User", "Business Development Executive"])
		set_leaf_customer_group()
		make_quotation_item(SERVICE)
		make_quotation_item(DAY_SERVICE, uom="Day")
		make_outgoing_email_account()
		cls.gst = make_gst_template(18, is_default=True)
		frappe.db.commit()  # nosemgrep

	@classmethod
	def tearDownClass(cls):
		frappe.set_user("Administrator")
		delete_owner_lead_records(OWNERS)
		frappe.db.set_value("Sales Taxes and Charges Template", cls.gst, "is_default", 0)
		disable_client_documents()
		disable_proposals()
		disable_smart_leads()
		disable_lead_quotations()
		configure_quotation_approval(enabled=0)
		set_segment_rates()
		frappe.db.commit()  # nosemgrep
		super().tearDownClass()

	def setUp(self):
		frappe.set_user("Administrator")
		delete_owner_lead_records(OWNERS)
		enable_proposals()
		enable_client_documents()
		set_smart_lead_settings(proposal_service_item=None, proposal_day_rate=0)
		configure_quotation_approval(enabled=0)
		set_segment_rates([{"segment": "Medium", "max_discount": 5}])
		self.lead = make_lead(
			BDE,
			"Asha Menon",
			company_name=f"Malabar Spices {frappe.generate_hash(length=6)}",
			email_id=f"asha.{frappe.generate_hash(length=6)}@malabar.example",
			tbo_segment="Medium",
		)
		frappe.set_user(HUB)

	def tearDown(self):
		frappe.set_user("Administrator")


class TestSwitches(ClientDocumentTestCase):
	def test_each_type_is_off_by_default(self):
		disable_client_documents()
		options = hub.get_proposal_options(acting_user=BDE)
		self.assertEqual([row["name"] for row in options["document_types"]], [kinds.PROPOSAL])
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		self.assertRaises(frappe.ValidationError, make_hub_document, proposal, kinds.QUOTATION, BDE)
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual([step["document_type"] for step in chain["steps"]], [kinds.PROPOSAL])
		self.assertIsNone(chain["next"])
		# the agreement's switch needs the quotation's
		enable_client_documents(quotations=False, work_orders=True)
		self.assertEqual(
			[row["name"] for row in hub.get_proposal_options(acting_user=BDE)["document_types"]],
			[kinds.PROPOSAL],
		)

	def test_the_clause_library_is_seeded_and_grouped(self):
		library = hub.get_proposal_library(acting_user=BDE)
		self.assertIn("Agreement Clause", library["libraries"])
		self.assertEqual(
			library["clause_groups"],
			["Change Requests", "Intellectual Property", "Confidentiality", "Termination", "General"],
		)
		groups = {row["group"] for row in library["items"] if row["library"] == "Agreement Clause"}
		self.assertLessEqual(groups, set(library["clause_groups"]))
		self.assertTrue(groups)

	def test_a_rest_insert_cant_choose_the_type(self):
		proposal = make_hub_proposal(self.lead, BDE, TEMPLATE)["name"]
		frappe.set_user("Administrator")
		doc = frappe.get_doc(
			{
				"doctype": p.DOCTYPE,
				"lead": self.lead,
				"title": "Sneaky",
				"document_type": kinds.WORK_ORDER,
				"source_document": proposal,
				"client_profile": "{}",
			}
		).insert()
		self.assertEqual((doc.document_type, doc.source_document), (kinds.PROPOSAL, None))
		self.assertTrue(doc.name.startswith("PROP-"))


class TestQuotation(ClientDocumentTestCase):
	def test_made_from_the_accepted_proposal(self):
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(chain["next"]["action"], "create_proposal")
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		accepted = frappe.db.get_value(p.DOCTYPE, proposal, "quotation")
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["document_type"], chain["next"]["source"]),
			("create", kinds.QUOTATION, proposal),
		)

		result = make_hub_document(proposal, kinds.QUOTATION, BDE)
		quote = result["proposal"]
		self.assertEqual(result["warnings"], [])
		self.assertTrue(quote["name"].startswith("QUOT-"))
		self.assertEqual((quote["document_type"], quote["source_document"]), (kinds.QUOTATION, proposal))
		self.assertTrue(quote["title"].startswith("Quotation: ERPNext Implementation for Malabar Spices"))
		self.assertEqual(
			[row["section_type"] for row in quote["sections"]],
			[kind for kind, _h in kinds.QUOTATION_SECTIONS],
		)
		self.assertTrue(quote["can_price"])
		# its own ERPNext Quotation: a revision of the accepted one, with the default taxes
		revision = frappe.get_doc("Quotation", quote["quotation"]["name"])
		self.assertNotEqual(revision.name, accepted)
		self.assertEqual(
			revision.tbo_quote_family, frappe.db.get_value("Quotation", accepted, "tbo_quote_family")
		)
		self.assertEqual((revision.docstatus, revision.taxes_and_charges), (0, self.gst))
		self.assertTrue(revision.taxes)
		self.assertEqual(frappe.db.get_value("Quotation", accepted, "tbo_quote_status"), q.ACCEPTED)
		bodies = {row["section_type"]: row["body"] for row in quote["sections"]}
		self.assertIn("valid till", bodies["Terms & Conditions"])
		self.assertIn("Advance on signing", bodies["Payment Terms"])
		# one quotation in play at a time
		self.assertRaises(frappe.DuplicateEntryError, make_hub_document, proposal, kinds.QUOTATION, BDE)
		self.assertEqual(hub.get_document_chain(self.lead, acting_user=BDE)["next"]["name"], quote["name"])

		send_hub_proposal(quote["name"], BDE)
		self.assertEqual(frappe.db.get_value("Quotation", revision.name, "tbo_quote_status"), q.SENT)
		self.assertEqual(
			hub.get_document_chain(self.lead, acting_user=BDE)["steps"][1]["quotation_status"], q.SENT
		)
		accept_as_client(quote["name"])
		self.assertEqual(frappe.db.get_value(p.DOCTYPE, quote["name"], "status"), p.ACCEPTED)
		self.assertEqual(frappe.db.get_value("Quotation", revision.name, "tbo_quote_status"), q.ACCEPTED)
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual([step["done"] for step in chain["steps"]][:3], [True, True, False])
		self.assertEqual(chain["next"]["document_type"], kinds.WORK_ORDER)

	def test_only_from_an_accepted_proposal(self):
		proposal = make_hub_proposal(self.lead, BDE, TEMPLATE)["name"]
		price_hub_proposal(proposal, BDE, SERVICE)
		send_hub_proposal(proposal, BDE)
		self.assertRaises(frappe.ValidationError, make_hub_document, proposal, kinds.QUOTATION, BDE)
		accept_as_client(proposal)
		# past the quotation is out of order: the lead owner's call (TestFlexibleChain), refused for a
		# BD who may write the lead but doesn't own it
		assign_lead_to(self.lead, OTHER_BDE)
		self.assertRaises(frappe.ValidationError, make_hub_document, proposal, kinds.BRD, OTHER_BDE)

	def test_an_unpriced_proposal_is_priced_from_its_modules(self):
		proposal = make_hub_proposal(self.lead, BDE, TEMPLATE)["name"]
		send_hub_proposal(proposal, BDE)
		accept_as_client(proposal)
		result = make_hub_document(proposal, kinds.QUOTATION, BDE)
		quote = result["proposal"]
		self.assertTrue(result["warnings"][0].startswith("Not priced yet"))
		self.assertIsNone(quote["quotation"])
		self.assertIn("Price the quotation first.", quote["send_blockers"])
		set_smart_lead_settings(proposal_service_item=SERVICE)
		quote = hub.price_from_modules(quote["name"], acting_user=BDE)
		self.assertEqual(quote["quotation"]["taxes_and_charges"], self.gst)
		self.assertNotIn("Price the quotation first.", quote["send_blockers"])

	def test_a_discount_above_the_limit_needs_approval(self):
		frappe.set_user("Administrator")
		configure_quotation_approval(enabled=1, limits={"BDM": (20, 0)})
		frappe.set_user(HUB)
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		quote = make_hub_document(proposal, kinds.QUOTATION, BDE)["proposal"]
		values = {
			"valid_till": add_days(nowdate(), 20),
			"items": [{"item_code": SERVICE, "qty": 1, "price_list_rate": 100000, "discount_percentage": 0}],
			"additional_discount_percentage": 12,
			"taxes_and_charges": self.gst,
		}
		quote = hub.save_pricing(quote["name"], json.dumps(values), acting_user=BDE)
		self.assertTrue(any("above your limit" in reason for reason in quote["send_blockers"]))


class TestWorkOrder(ClientDocumentTestCase):
	def test_the_agreement_from_the_accepted_quotation(self):
		quote = make_accepted_quotation_document(self.lead, BDE, TEMPLATE, SERVICE)
		order = make_hub_document(quote["name"], kinds.WORK_ORDER, BDE)["proposal"]
		self.assertTrue(order["name"].startswith("WO-"))
		self.assertEqual(order["document_label"], "Project Agreement")
		self.assertEqual(order["quotation"]["name"], quote["quotation"]["name"])
		self.assertFalse(order["can_price"])
		self.assertTrue(order["signature"])
		self.assertEqual(
			[row["section_type"] for row in order["sections"]],
			[kind for kind, _h in kinds.WORK_ORDER_SECTIONS],
		)
		bodies = {row["section_type"]: row["body"] for row in order["sections"]}
		self.assertIn("Service provider", bodies["Parties"])
		self.assertIn("Malabar Spices", bodies["Parties"])
		self.assertIn("Represented by Asha Menon", bodies["Parties"])
		self.assertIn(quote["name"], bodies["Purpose"])
		self.assertIn("written notice", bodies["Termination"])
		self.assertIn("confidential", bodies["Confidentiality"])
		self.assertNotIn("Source code", bodies["Intellectual Property"])
		self.assertIn("Change Request", order["sections"][9]["heading"])
		# its price is the accepted quotation's: not changed here
		self.assertRaises(frappe.ValidationError, hub.price_from_modules, order["name"], acting_user=BDE)
		self.assertTrue(any("start date" in reason for reason in order["send_blockers"]))

		# a new start date dates the timeline and the purpose, with the hub's copy of the sections
		start = add_days(nowdate(), 7)
		data = {"start_date": start, "sections": order["sections"]}
		order = hub.save_proposal(order["name"], json.dumps(data), acting_user=BDE)
		timeline = order["sections"][6]["body"]
		self.assertIn("From | To", timeline)
		self.assertIn(frappe.utils.formatdate(getdate(start), "d MMM yyyy"), timeline)
		self.assertIn("The project starts on", order["sections"][2]["body"])
		self.assertEqual(order["send_blockers"], [])
		# a purpose edited by hand is kept when the date moves again
		order["sections"][2]["body"] = "Our own purpose."
		order = hub.save_proposal(order["name"], json.dumps({"sections": order["sections"]}), acting_user=BDE)
		later = add_days(nowdate(), 14)
		order = hub.save_proposal(order["name"], json.dumps({"start_date": later}), acting_user=BDE)
		self.assertEqual(order["sections"][2]["body"], "Our own purpose.")
		self.assertIn(frappe.utils.formatdate(getdate(later), "d MMM yyyy"), order["sections"][6]["body"])

		send_hub_proposal(order["name"], BDE)
		doc = frappe.get_doc(p.DOCTYPE, order["name"])
		html = p.render_html(doc)
		self.assertIn("Sign the agreement", html)
		self.assertIn('id="accept-designation"', html)
		with patch("frappe.utils.pdf.get_pdf", return_value=make_pdf_bytes()) as get_pdf:
			self.assertTrue(p.render_pdf(doc).startswith(b"%PDF"))
		self.assertIn("Project Agreement / Work Order", get_pdf.call_args.args[0])
		# signing needs the designation, and changes nothing on the quotation
		self.assertRaises(frappe.ValidationError, accept_as_client, order["name"])
		accept_as_client(order["name"], "Director")
		doc.reload()
		self.assertEqual((doc.status, doc.decided_by_designation), (p.ACCEPTED, "Director"))
		self.assertEqual(frappe.db.get_value("Quotation", doc.quotation, "tbo_quote_status"), q.ACCEPTED)
		self.assertIn("Signed", p.render_html(doc))
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(chain["steps"][2]["status_label"], "Signed")
		self.assertEqual([step["done"] for step in chain["steps"]][:4], [True, True, True, False])
		self.assertEqual((chain["next"]["document_type"], chain["next"]["source"]), (kinds.BRD, doc.name))
		self.assertEqual(hub_leads.get_lead(self.lead, acting_user=BDE)["documents"], chain)

	def test_source_code_clause_follows_the_scoping(self):
		proposal = make_hub_proposal(self.lead, BDE, TEMPLATE, scoping={"source_code": 1})["name"]
		price_hub_proposal(proposal, BDE, SERVICE)
		send_hub_proposal(proposal, BDE)
		accept_as_client(proposal)
		quote = make_hub_document(proposal, kinds.QUOTATION, BDE)["proposal"]
		send_hub_proposal(quote["name"], BDE)
		accept_as_client(quote["name"])
		order = make_hub_document(quote["name"], kinds.WORK_ORDER, BDE)["proposal"]
		bodies = {row["section_type"]: row["body"] for row in order["sections"]}
		self.assertIn("source code of the custom work", bodies["Intellectual Property"])

	def test_a_revision_stays_an_agreement(self):
		quote = make_accepted_quotation_document(self.lead, BDE, TEMPLATE, SERVICE)
		order = make_hub_document(quote["name"], kinds.WORK_ORDER, BDE)["proposal"]
		order = hub.save_proposal(order["name"], json.dumps({"start_date": nowdate()}), acting_user=BDE)
		send_hub_proposal(order["name"], BDE)
		revision = hub.create_revision(order["name"], acting_user=BDE)
		self.assertTrue(revision["name"].startswith("WO-"))
		self.assertEqual(
			(revision["document_type"], revision["source_document"], revision["revision_no"]),
			(kinds.WORK_ORDER, quote["name"], 1),
		)


class TestProposalIsQuotation(ClientDocumentTestCase):
	"""TBO Smart Settings → The proposal is the quotation (docs/client-documents.md §1)."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")
		enable_client_documents(proposal_is_quotation=True)
		set_smart_lead_settings(proposal_service_item=SERVICE, proposal_day_rate=10000)
		frappe.set_user(HUB)

	def test_the_chain_skips_the_quotation(self):
		options = hub.get_proposal_options(acting_user=BDE)
		self.assertTrue(options["proposal_is_quotation"])
		types = {row["name"]: row for row in options["document_types"]}
		self.assertEqual(list(types), [kinds.PROPOSAL, kinds.WORK_ORDER, kinds.BRD, kinds.SRS, kinds.PLAN])
		self.assertEqual(types[kinds.WORK_ORDER]["follows"], kinds.PROPOSAL)
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(
			[step["document_type"] for step in chain["steps"]],
			[kinds.PROPOSAL, kinds.WORK_ORDER, kinds.BRD, kinds.SRS, kinds.PLAN, "Project", "UAT"],
		)

	def test_the_proposal_carries_the_final_price(self):
		proposal = make_customised_proposal(self.lead, BDE, TEMPLATE)
		doc = frappe.get_doc(p.DOCTYPE, proposal["name"])
		quotation = frappe.get_doc("Quotation", doc.quotation)
		# the default GST and the proposal's validity on its own ERPNext Quotation
		self.assertEqual(quotation.taxes_and_charges, self.gst)
		self.assertTrue(quotation.taxes)
		self.assertEqual(getdate(quotation.valid_till), getdate(doc.valid_till))
		self.assertEqual(quotation.tbo_proposal, doc.name)
		# 3.5 days on Nos (whole numbers only): one unit at 3.5 times the day rate
		line = quotation.items[-1]
		self.assertEqual((line.qty, line.rate), (1, 35000))
		self.assertIn("3.5 person-days", line.description)
		self.assertEqual(quotation.grand_total, 41300)

		context = p.page_context(doc)
		self.assertEqual(context["pricing"]["grand_total_value"], 41300)
		self.assertEqual([row["label"] for row in context["pricing"]["taxes"]], ["GST 18%"])
		html = p.render_html(doc, preview=True)
		self.assertIn(context["pricing"]["grand_total"], html)
		self.assertIn("GST 18%", html)

	def test_the_customer_never_sees_the_quotation_number(self):
		proposal = make_customised_proposal(self.lead, BDE, TEMPLATE)["name"]
		quotation = frappe.db.get_value(p.DOCTYPE, proposal, "quotation")
		_result, make = send_hub_proposal(proposal, BDE, attach_pdf=0)
		self.assertNotIn(quotation, make.call_args.kwargs["content"])
		self.assertNotIn(quotation, make.call_args.kwargs["subject"])
		accept_as_client(proposal)
		doc = frappe.get_doc(p.DOCTYPE, proposal)
		html = p.render_html(doc)
		self.assertIn(proposal, html)
		self.assertNotIn(quotation, html)
		self.assertNotIn(quotation, p.render_html(doc, pdf=True))
		with patch("frappe.utils.pdf.get_pdf", return_value=make_pdf_bytes()) as get_pdf:
			p.render_pdf(doc)
		self.assertNotIn(quotation, get_pdf.call_args.args[0])
		# staff see it in the hub, with its desk link
		payload = hub.get_proposal(proposal, acting_user=BDE)
		self.assertEqual(payload["quotation"]["name"], quotation)
		self.assertIn(f"/app/quotation/{quotation}", payload["quotation"]["desk_url"])
		rows = hub_leads.get_lead(self.lead, acting_user=BDE)["quotations"]
		row = next(row for row in rows if row["name"] == quotation)
		self.assertEqual(row["tbo_proposal"], proposal)
		self.assertTrue(row["url"].endswith(f"/app/quotation/{quotation}"))

	def test_the_agreement_from_the_accepted_proposal(self):
		proposal = make_customised_proposal(self.lead, BDE, TEMPLATE)["name"]
		send_hub_proposal(proposal, BDE)
		accept_as_client(proposal)
		quotation = frappe.db.get_value(p.DOCTYPE, proposal, "quotation")
		self.assertEqual(frappe.db.get_value("Quotation", quotation, "tbo_quote_status"), q.ACCEPTED)
		# no quotation document: the agreement is next, made from the proposal
		with self.assertRaisesRegex(frappe.ValidationError, "The proposal is the quotation"):
			make_hub_document(proposal, kinds.QUOTATION, BDE)
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["document_type"], chain["next"]["source"]),
			("create", kinds.WORK_ORDER, proposal),
		)
		order = make_hub_document(proposal, kinds.WORK_ORDER, BDE)["proposal"]
		self.assertEqual((order["source_document"], order["quotation"]["name"]), (proposal, quotation))
		self.assertFalse(order["can_price"])
		bodies = {row["section_type"]: row["body"] for row in order["sections"]}
		self.assertIn(f"the proposal {proposal}", bodies["Investment"])
		self.assertIn(proposal, bodies["Purpose"])
		self.assertNotIn(quotation, bodies["Investment"] + bodies["Purpose"])
		with self.assertRaisesRegex(frappe.ValidationError, "revised proposal"):
			hub.price_from_modules(order["name"], acting_user=BDE)
		order = hub.save_proposal(order["name"], json.dumps({"start_date": nowdate()}), acting_user=BDE)
		self.assertEqual(order["send_blockers"], [])
		send_hub_proposal(order["name"], BDE)
		accept_as_client(order["name"], "Director")
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual([step["done"] for step in chain["steps"]][:3], [True, True, False])
		self.assertEqual(
			(chain["next"]["document_type"], chain["next"]["source"]), (kinds.BRD, order["name"])
		)
		brd_doc = make_hub_document(order["name"], kinds.BRD, BDE)["proposal"]
		self.assertEqual(brd_doc["source_document"], order["name"])

		# the Sales Order made from the accepted quotation carries the proposal
		frappe.set_user("Administrator")
		order_name = lead_quotation.make_sales_order(quotation)["sales_order"]
		self.assertEqual(frappe.db.get_value("Sales Order", order_name, "tbo_proposal"), proposal)
		# and on to the Sales Invoice made from the order
		sales_order = frappe.get_doc("Sales Order", order_name)
		sales_order.submit()
		self.assertEqual(make_sales_invoice(order_name).tbo_proposal, proposal)

	def test_an_unpriced_proposal_is_not_sent(self):
		frappe.set_user("Administrator")
		set_smart_lead_settings(proposal_service_item=None)
		frappe.set_user(HUB)
		proposal = make_hub_proposal(self.lead, BDE, TEMPLATE)
		self.assertIsNone(proposal["quotation"])
		self.assertIn("Price the proposal first.", proposal["send_blockers"])
		# priced by hand, with no tax given: the commercial defaults still apply
		proposal = price_hub_proposal(proposal["name"], BDE, SERVICE)
		self.assertNotIn("Price the proposal first.", proposal["send_blockers"])
		self.assertEqual(proposal["quotation"]["taxes_and_charges"], self.gst)

	def test_off_keeps_the_quotation_step(self):
		frappe.set_user("Administrator")
		enable_client_documents()
		frappe.set_user(HUB)
		options = hub.get_proposal_options(acting_user=BDE)
		self.assertFalse(options["proposal_is_quotation"])
		types = {row["name"]: row for row in options["document_types"]}
		self.assertEqual(list(types)[:3], [kinds.PROPOSAL, kinds.QUOTATION, kinds.WORK_ORDER])
		self.assertEqual(types[kinds.WORK_ORDER]["follows"], kinds.QUOTATION)
		# the proposal's quotation is priced as before: no default taxes added
		proposal = make_customised_proposal(self.lead, BDE, TEMPLATE)["name"]
		quotation = frappe.get_doc("Quotation", frappe.db.get_value(p.DOCTYPE, proposal, "quotation"))
		self.assertFalse(quotation.taxes_and_charges)
		send_hub_proposal(proposal, BDE)
		accept_as_client(proposal)
		# the agreement straight from the proposal skips the quotation: not for a BD who isn't the owner
		assign_lead_to(self.lead, OTHER_BDE)
		self.assertRaises(frappe.ValidationError, make_hub_document, proposal, kinds.WORK_ORDER, OTHER_BDE)
		self.assertEqual(
			hub.get_document_chain(self.lead, acting_user=BDE)["next"]["document_type"], kinds.QUOTATION
		)


class TestFractionalDays(ClientDocumentTestCase):
	"""Customisation days on the service item's UOM (docs/proposals.md §4.1)."""

	def test_create_quotation_with_half_days_on_nos(self):
		# the owner's case: an unpriced accepted proposal, then Create quotation with 3.5 days
		proposal = make_customised_proposal(self.lead, BDE, TEMPLATE)["name"]
		send_hub_proposal(proposal, BDE)
		accept_as_client(proposal)
		frappe.set_user("Administrator")
		set_smart_lead_settings(proposal_service_item=SERVICE, proposal_day_rate=10000)
		frappe.set_user(HUB)
		result = make_hub_document(proposal, kinds.QUOTATION, BDE)
		self.assertEqual(result["warnings"], [])
		line = result["proposal"]["quotation"]["items"][-1]
		self.assertEqual((line["qty"], line["price_list_rate"]), (1, 35000))
		self.assertIn("3.5 person-days at", line["description"])

	def test_a_day_uom_keeps_the_days_as_the_quantity(self):
		frappe.set_user("Administrator")
		set_smart_lead_settings(proposal_service_item=DAY_SERVICE, proposal_day_rate=10000)
		frappe.set_user(HUB)
		proposal = make_customised_proposal(self.lead, BDE, TEMPLATE)
		line = proposal["quotation"]["items"][-1]
		self.assertEqual((line["qty"], line["price_list_rate"]), (3.5, 10000))
		self.assertEqual(line["description"], "Customisation (3.5 person-days)")


class TestBRD(ClientDocumentTestCase):
	def make_brd(self, ai_on: bool = False, *answers) -> dict:
		order = make_signed_agreement(self.lead, BDE, TEMPLATE, SERVICE)
		if not ai_on:
			return make_hub_document(order, kinds.BRD, BDE)
		frappe.set_user("Administrator")
		enable_proposals(ai=True)
		configure_ai_providers()
		frappe.set_user(HUB)
		with mock_ai(*answers) as post:
			result = make_hub_document(order, kinds.BRD, BDE)
		result["post"] = post
		return result

	def test_built_from_the_agreement_without_ai(self):
		result = self.make_brd()
		doc = result["proposal"]
		self.assertTrue(doc["name"].startswith("BRD-"))
		self.assertEqual(
			[row["section_type"] for row in doc["sections"]], [kind for kind, _h in kinds.BRD_SECTIONS]
		)
		bodies = {row["section_type"]: row["body"] for row in doc["sections"]}
		# only what the client told us, the rest to confirm
		self.assertIn("Payroll by hand", bodies["Pain Points"])
		self.assertIn("Tally and Excel", bodies["Current Process"])
		self.assertIn("To confirm with client", bodies["Business Objectives"])
		self.assertIn("## Accounts", bodies["Desired Process"])
		questions = doc["questionnaire"]["questions"]
		self.assertTrue(any("Accounts: how is this done today" in row["question"] for row in questions))
		self.assertEqual({row["asked_by"] for row in questions}, {"Library"})
		self.assertIn("Section | Question | Answer", bodies["Open Questions"])
		token = frappe.db.get_value(p.DOCTYPE, doc["name"], "questions_token")
		self.assertRegex(token, p.TOKEN)
		self.assertNotEqual(token, frappe.db.get_value(p.DOCTYPE, doc["name"], "public_token"))
		self.assertIsNone(doc["questionnaire"]["url"])

	def test_only_from_a_signed_agreement(self):
		quote = make_accepted_quotation_document(self.lead, BDE, TEMPLATE, SERVICE)
		order = make_hub_document(quote["name"], kinds.WORK_ORDER, BDE)["proposal"]["name"]
		self.assertRaises(frappe.ValidationError, make_hub_document, order, kinds.BRD, BDE)

	def test_the_ai_writes_from_the_clients_words_and_asks_for_the_gaps(self):
		sections = {
			# a number nothing else in the test data can contain by chance (ids, dates, phones)
			"Pain Points": "- Salary takes 9173 hours a month",
			"Business Objectives": "- To confirm with client: the objectives",
			"Success Criteria": "- Close the books in 12 days",
		}
		result = self.make_brd(
			True,
			brd_answer(
				sections,
				[{"section": "Success Criteria", "question": "What does a good month-end look like?"}],
			),
		)
		self.assertEqual(result["post"].call_count, 1)
		sent = json.loads(result["post"].call_args.kwargs["json"]["messages"][1]["content"])
		self.assertEqual(set(sent["sections"]), set(brd.AI_SECTIONS))
		self.assertEqual(sent["modules"], [row["module_name"] for row in result["proposal"]["modules"]])
		self.assertIn("never invent", result["post"].call_args.kwargs["json"]["messages"][0]["content"])
		bodies = {row["section_type"]: row["body"] for row in result["proposal"]["sections"]}
		self.assertEqual(bodies["Business Objectives"], sections["Business Objectives"])
		# "12 days" isn't in anything the client said: left as the data built it, with a warning
		self.assertNotIn("12 days", bodies["Success Criteria"])
		self.assertTrue(result["warnings"])
		# "9173 hours" isn't either
		self.assertIn("Payroll by hand", bodies["Pain Points"])
		asked = {row["question"]: row["asked_by"] for row in result["proposal"]["questionnaire"]["questions"]}
		self.assertEqual(asked["What does a good month-end look like?"], "AI")
		self.assertTrue(
			frappe.db.exists(
				"TBO AI Usage Log", {"feature": "BRD draft", "reference_name": result["proposal"]["name"]}
			)
		)

	def test_the_client_answers_and_only_those_sections_change(self):
		doc = self.make_brd()["proposal"]
		url = hub.share_questionnaire(doc["name"], acting_user=BDE)["url"]
		token = url.rsplit("/", 1)[1]
		frappe.set_user("Guest")
		frappe.form_dict.token = token
		from tbo_smart.www import questions as page_view

		context = page_view.get_context(frappe._dict())
		frappe.set_user(HUB)
		self.assertEqual(context.q["total"], len(doc["questionnaire"]["questions"]))
		html = frappe.render_template("tbo_smart/www/questions.html", {**context, "_": frappe._})
		self.assertIn("Accounts: how is this done today", html)
		self.assertNotIn("Payroll by hand", html)

		questions = doc["questionnaire"]["questions"]
		current = next(row for row in questions if row["section_type"] == "Current Process")
		goal = next(row for row in questions if row["section_type"] == "Business Objectives")
		saved = call_as_guest(
			page.save_answers,
			token,
			json.dumps({current["name"]: "Tally, entered by two accountants", goal["name"]: ""}),
		)
		self.assertEqual(saved["saved"], 1)
		self.assertRaises(
			frappe.DoesNotExistError, call_as_guest, page.save_answers, token, json.dumps({"nope": "x"})
		)
		doc = hub.get_proposal(doc["name"], acting_user=BDE)
		self.assertEqual(doc["questionnaire"]["new_answers"], 1)
		self.assertTrue(any("new answers" in reason for reason in doc["send_blockers"]))

		before = {row["section_type"]: row["body"] for row in doc["sections"]}
		frappe.set_user("Administrator")
		enable_proposals(ai=True)
		configure_ai_providers()
		frappe.set_user(HUB)
		with mock_ai(
			brd_answer({"Current Process": "## Accounts\n- Tally, entered by two accountants"})
		) as post:
			result = hub.apply_answers(doc["name"], acting_user=BDE)
		sent = json.loads(post.call_args.kwargs["json"]["messages"][1]["content"])
		self.assertEqual(sent["sections"], ["Current Process"])
		self.assertEqual(sent["client_answers"][0]["answer"], "Tally, entered by two accountants")
		after = {row["section_type"]: row["body"] for row in result["proposal"]["sections"]}
		self.assertEqual(after["Current Process"], "## Accounts\n- Tally, entered by two accountants")
		self.assertIn("Tally, entered by two accountants", after["Open Questions"])
		for kind in ("Pain Points", "Desired Process", "Business Objectives", "Stakeholders"):
			self.assertEqual(after[kind], before[kind])
		self.assertEqual(result["proposal"]["questionnaire"]["new_answers"], 0)
		self.assertRaises(frappe.ValidationError, hub.apply_answers, doc["name"], acting_user=BDE)

	def test_approved_closes_the_questionnaire(self):
		doc = self.make_brd()["proposal"]
		token = hub.share_questionnaire(doc["name"], acting_user=BDE)["url"].rsplit("/", 1)[1]
		send_hub_proposal(doc["name"], BDE)
		html = p.render_html(frappe.get_doc(p.DOCTYPE, doc["name"]))
		self.assertIn("Approve the BRD", html)
		accept_as_client(doc["name"])
		self.assertEqual(
			hub.get_document_chain(self.lead, acting_user=BDE)["steps"][3]["status_label"], "Approved"
		)
		question = doc["questionnaire"]["questions"][0]["name"]
		self.assertRaises(
			frappe.ValidationError, call_as_guest, page.save_answers, token, json.dumps({question: "late"})
		)
		self.assertRaises(frappe.DoesNotExistError, call_as_guest, page.save_answers, "0" * 32, "{}")
		# with BRDs switched off the link shows nothing
		frappe.set_user("Administrator")
		enable_client_documents(brds=False)
		frappe.set_user(HUB)
		self.assertIsNone(brd.by_questions_token(token))

	def test_presales_edits_the_questions(self):
		doc = self.make_brd()["proposal"]
		mine = [{"section_type": "Integrations", "question": "Which bank do you use?"}]
		doc = hub.save_questions(doc["name"], json.dumps(mine), acting_user=BDE)
		self.assertEqual(
			[(row["question"], row["asked_by"]) for row in doc["questionnaire"]["questions"]],
			[("Which bank do you use?", "Presales")],
		)


class TestSRS(ClientDocumentTestCase):
	def test_built_from_the_approved_brd_without_ai(self):
		brd_name = make_approved_brd(self.lead, BDE, TEMPLATE, SERVICE)
		spec = make_hub_document(brd_name, kinds.SRS, BDE)["proposal"]
		self.assertTrue(spec["name"].startswith("SRS-"))
		kinds_shown = [row["section_type"] for row in spec["sections"]]
		modules = [row["module_name"] for row in spec["modules"]]
		self.assertEqual(kinds_shown[:3], ["Cover", "Introduction", "User Roles"])
		self.assertEqual(kinds_shown[-2:], ["Non-functional Requirements", "Acceptance"])
		self.assertEqual(
			[row["heading"] for row in spec["sections"] if row["section_type"] == srs.MODULE_SECTION], modules
		)
		bodies = {row["heading"]: row["body"] for row in spec["sections"]}
		self.assertIn(brd_name, bodies["Introduction"])
		self.assertIn("FR-ACC-01 | Keep the chart of accounts", bodies["Accounts"])
		self.assertIn("## Validations", bodies["Accounts"])
		self.assertIn("Accounts Manager", bodies["User Roles & Permissions"])
		self.assertIn("Daily backups", bodies["Non-functional Requirements"])
		found = srs.functional_requirements(frappe.get_doc(p.DOCTYPE, spec["name"]))
		self.assertEqual(found[0]["id"], "FR-ACC-01")
		self.assertTrue(found[0]["acceptance"])
		self.assertEqual(len({row["id"] for row in found}), len(found))
		# a section a module is rebuilt from the library with no AI
		index = kinds_shown.index(srs.MODULE_SECTION)
		with mock_ai() as post:
			reset = hub.regenerate_section(spec["name"], index, acting_user=BDE)
		post.assert_not_called()
		self.assertEqual(reset["proposal"]["sections"][index]["body"], spec["sections"][index]["body"])

	def test_only_from_an_approved_brd(self):
		order = make_signed_agreement(self.lead, BDE, TEMPLATE, SERVICE)
		brd_name = make_hub_document(order, kinds.BRD, BDE)["proposal"]["name"]
		self.assertRaises(frappe.ValidationError, make_hub_document, brd_name, kinds.SRS, BDE)

	def test_one_ai_call_a_module_the_brd_speaks_of(self):
		brd_name = make_approved_brd(self.lead, BDE, TEMPLATE, SERVICE)
		frappe.set_user("Administrator")
		enable_proposals(ai=True)
		configure_ai_providers()
		frappe.set_user(HUB)
		answers = [
			srs_answer(
				[
					(
						"Post GST credit notes against invoices",
						"A credit note reduces the invoice's GST in GSTR-1",
					)
				]
			),
			*[srs_answer([]) for _i in range(20)],
		]
		with mock_ai(*answers) as post:
			result = make_hub_document(brd_name, kinds.SRS, BDE)
		spec = result["proposal"]
		calls = [json.loads(call.kwargs["json"]["messages"][1]["content"]) for call in post.call_args_list]
		self.assertEqual(len(calls), len({call["module"] for call in calls}), "one call a module")
		self.assertLessEqual(len(calls), len(spec["modules"]))
		first = calls[0]["module"]
		body = next(row["body"] for row in spec["sections"] if row["heading"] == first)
		self.assertIn("Post GST credit notes against invoices", body)
		self.assertTrue(
			frappe.db.exists("TBO AI Usage Log", {"feature": "SRS draft", "reference_name": spec["name"]})
		)

	def test_an_invented_number_is_left_out(self):
		brd_name = make_approved_brd(self.lead, BDE, TEMPLATE, SERVICE)
		spec = make_hub_document(brd_name, kinds.SRS, BDE)["proposal"]
		frappe.set_user("Administrator")
		enable_proposals(ai=True)
		configure_ai_providers()
		frappe.set_user(HUB)
		index = next(i for i, row in enumerate(spec["sections"]) if row["heading"] == "Accounts")
		with mock_ai(srs_answer([("Close payroll in 37 minutes", "Payroll closes in 37 minutes")])) as post:
			result = hub.regenerate_section(spec["name"], index, 1, acting_user=BDE)
		self.assertEqual(post.call_count, 1)
		self.assertNotIn("37 minutes", result["proposal"]["sections"][index]["body"])
		self.assertTrue(result["warnings"])


class TestImplementationPlan(ClientDocumentTestCase):
	def test_dated_phases_deliverables_raci_and_the_clients_part(self):
		plan_doc = make_plan_document(self.lead, BDE, TEMPLATE, SERVICE)
		self.assertTrue(plan_doc["name"].startswith("PIP-"))
		self.assertEqual(plan_doc["start_date"], getdate(nowdate()))
		bodies = {row["section_type"]: row["body"] for row in plan_doc["sections"]}
		start = frappe.utils.formatdate(nowdate(), "d MMM yyyy")
		self.assertIn("Phase | Days | From | To | Milestone", bodies["Project Timeline"])
		self.assertIn("Analysis | ", bodies["Project Timeline"])
		self.assertIn(start, bodies["Project Timeline"])
		self.assertIn("Analysis complete", bodies["Project Timeline"])
		self.assertIn("## Development & Configuration", bodies["Phase Deliverables"])
		self.assertIn(
			"Accounts: GST settings, tax templates, e-invoice and e-way bill", bodies["Phase Deliverables"]
		)
		self.assertIn("Phase | Project Manager", bodies["RACI Matrix"])
		self.assertIn("Testing & UAT | A", bodies["RACI Matrix"])
		self.assertIn(
			f"Name the project owner and the key user of each department | {start}",
			bodies["Client Responsibilities"],
		)
		self.assertIn("goes live by", bodies["Plan Overview"])
		# a draft plan can't make a project yet
		self.assertRaises(frappe.ValidationError, hub.get_project_plan, plan_doc["name"], acting_user=BDE)

	def test_the_hub_makes_the_project_and_records_the_uat(self):
		plan_doc = make_plan_document(self.lead, BDE, TEMPLATE, SERVICE)
		# a draft plan can't be linked to a project
		self.assertRaises(
			frappe.ValidationError,
			hub.link_project,
			self.lead,
			"PROJ-0041",
			plan_doc["name"],
			acting_user=BDE,
		)
		# what the client approves is what the project gets: an edited deliverable stands
		index = next(
			i for i, row in enumerate(plan_doc["sections"]) if row["section_type"] == "Phase Deliverables"
		)
		plan_doc["sections"][index]["body"] = "## Analysis\n- Our own workshop plan"
		hub.save_proposal(plan_doc["name"], json.dumps({"sections": plan_doc["sections"]}), acting_user=BDE)
		send_hub_proposal(plan_doc["name"], BDE)
		accept_as_client(plan_doc["name"])
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(
			[step["document_type"] for step in chain["steps"]][-3:], [kinds.PLAN, "Project", "UAT"]
		)
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["source_type"], chain["next"]["source"]),
			("create_project", kinds.PLAN, plan_doc["name"]),
		)
		project = hub.get_project_plan(plan_doc["name"], acting_user=BDE)
		self.assertEqual(project["start"], str(getdate(nowdate())))
		self.assertEqual(project["phases"][0]["phase"], "Analysis")
		self.assertEqual(
			project["phases"][0]["tasks"][-1],
			{
				"subject": "Analysis complete",
				"start": project["phases"][0]["end"],
				"end": project["phases"][0]["end"],
				"milestone": 1,
			},
		)
		self.assertEqual(
			[task["subject"] for task in project["phases"][0]["tasks"]],
			["Our own workshop plan", "Analysis complete"],
		)
		chain = hub.link_project(
			self.lead,
			"PROJ-0042",
			plan_doc["name"],
			url="https://hub.example/helpdesk/projects/PROJ-0042",
			acting_user=BDE,
		)
		self.assertEqual(chain["steps"][-2]["name"], "PROJ-0042")
		self.assertEqual(chain["next"]["action"], "uat")
		self.assertRaises(
			frappe.ValidationError,
			hub.link_project,
			self.lead,
			"PROJ-0043",
			plan_doc["name"],
			acting_user=BDE,
		)
		chain = hub.record_uat(plan_doc["name"], "Signed", "Asha Menon", acting_user=BDE)
		self.assertTrue(chain["steps"][-1]["done"])
		self.assertIsNone(chain["next"])
		self.assertEqual(
			frappe.db.get_value(p.DOCTYPE, plan_doc["name"], "warranty_starts_on"),
			getdate(add_days(nowdate(), 1)),
		)
		# Signed again (a retried call) keeps the date; Reopened withdraws the signature
		frappe.db.set_value(p.DOCTYPE, plan_doc["name"], "warranty_starts_on", "2026-01-02")
		hub.record_uat(plan_doc["name"], "Signed", "Someone Else", acting_user=BDE)
		self.assertEqual(
			frappe.db.get_value(p.DOCTYPE, plan_doc["name"], ["uat_signed_by", "warranty_starts_on"]),
			("Asha Menon", getdate("2026-01-02")),
		)
		hub.record_uat(plan_doc["name"], "Reopened", acting_user=BDE)
		self.assertEqual(
			frappe.db.get_value(p.DOCTYPE, plan_doc["name"], ["uat_signed_by", "warranty_starts_on"]),
			(None, None),
		)

	def test_a_template_with_its_own_phase_names_keeps_every_modules_work(self):
		from tbo_smart.lead_pipeline import implementation_plan as plan

		names = ["Discovery", "Blueprint", "Build", "Prove", "Launch", "Hypercare"]
		found = plan.phase_of_group(names)
		self.assertEqual(found["Business Analysis"], "Discovery")
		self.assertEqual(found["Development & Configuration"], "Build")
		self.assertEqual(found["Training & Handover"], "Hypercare")
		self.assertLessEqual(set(found.values()), set(names))


class TestUAT(ClientDocumentTestCase):
	def test_each_fr_becomes_a_test_case(self):
		plan_doc = make_plan_document(self.lead, BDE, TEMPLATE, SERVICE)
		# a draft plan has no tests yet
		self.assertRaises(frappe.ValidationError, hub.get_uat_cases, plan_doc["name"], acting_user=BDE)
		send_hub_proposal(plan_doc["name"], BDE)
		accept_as_client(plan_doc["name"])
		plan_name = plan_doc["name"]
		srs_name = frappe.db.get_value(p.DOCTYPE, plan_name, "source_document")
		found = hub.get_uat_cases(plan_name, acting_user=BDE)
		self.assertEqual(found["srs"], srs_name)
		frs = srs.functional_requirements(frappe.get_doc(p.DOCTYPE, srs_name))
		self.assertEqual([case["fr"] for case in found["cases"]], [row["id"] for row in frs])
		first = found["cases"][0]
		self.assertTrue(first["title"].startswith("FR-ACC-01: Keep the chart of accounts"))
		self.assertIn("2. Keep the chart of accounts", first["steps"])
		self.assertEqual(first["expected"], frs[0]["acceptance"])
		self.assertRaises(frappe.ValidationError, hub.get_uat_cases, srs_name, acting_user=BDE)


class TestDepartmentChain(ClientDocumentTestCase):
	"""A lead department's Lead Stages set its leads' documents: which steps, each under the
	department's name, always in the chain's order, the project after the last one; without
	rows the lead's type decides as before."""

	STAGES = "tbo_smart.lead_pipeline.document_types.department_stages"

	def content_lead(self) -> str:
		return make_content_lead(
			BDE,
			"Nila Das",
			company_name=f"Kochi Cafe {frappe.generate_hash(length=6)}",
			email_id=f"nila.{frappe.generate_hash(length=6)}@kochicafe.example",
			tbo_segment="Medium",
		)

	def steps(self, chain: dict) -> list[tuple]:
		return [(step["document_type"], step["label"]) for step in chain["steps"]]

	def test_the_department_sets_the_steps_and_their_names_in_the_chains_order(self):
		lead = self.content_lead()
		# rows out of order: the steps come in the chain's order, under the rows' names
		rows = [(kinds.PLAN, "Go-live Plan"), (kinds.PROPOSAL, "Hotel Proposal"), (kinds.BRD, "Requirements")]
		with patch(self.STAGES, return_value=rows):
			chain = hub.get_document_chain(lead, acting_user=BDE)
		self.assertEqual(
			self.steps(chain),
			[
				(kinds.PROPOSAL, "Hotel Proposal"),
				(kinds.BRD, "Requirements"),
				(kinds.PLAN, "Go-live Plan"),
				("Project", "Project"),
			],
		)

	def test_the_next_document_is_made_from_the_accepted_one_before_it(self):
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		rows = [(kinds.PROPOSAL, "Proposal"), (kinds.BRD, "Requirements")]
		with patch(self.STAGES, return_value=rows):
			chain = hub.get_document_chain(self.lead, acting_user=BDE)
			self.assertEqual(
				(chain["next"]["action"], chain["next"]["document_type"], chain["next"]["source"]),
				("create", kinds.BRD, proposal),
			)
			self.assertEqual(chain["next"]["label"], "Create Requirements")
			# a type the department leaves out can't be made
			self.assertRaises(frappe.ValidationError, make_hub_document, proposal, kinds.WORK_ORDER, BDE)
			brd_name = make_hub_document(proposal, kinds.BRD, BDE)["proposal"]["name"]
			chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(chain["steps"][1]["name"], brd_name)

	def test_a_quotation_shown_as_the_proposal_is_sent_outside_with_its_file(self):
		enable_lead_pipeline()
		self.addCleanup(disable_lead_pipeline)
		rows = [(kinds.QUOTATION, "Proposal"), (kinds.WORK_ORDER, "Project Agreement")]
		with patch(self.STAGES, return_value=rows):
			chain = hub.get_document_chain(self.lead, acting_user=BDE)
			self.assertIn("send_outside", self.quotation(chain)["actions"])
			chain = mark_hub_sent_outside(self.lead, BDE, document_type=kinds.QUOTATION)
			step = self.quotation(chain)
			self.assertEqual(step["status"], "Sent outside")
			self.assertEqual(step["skipped"]["file_name"], "Malabar proposal.pdf")
			self.assertEqual(frappe.db.get_value("Lead", self.lead, "tbo_stage"), "Proposal Sent")
			# it counts as the proposal gone: the lead may be won
			self.assertTrue(document_steps.proposal_sent(self.lead))
			# undone: back to a step to do
			chain = hub.bring_back_step(self.lead, kinds.QUOTATION, acting_user=BDE)
			self.assertIsNone(self.quotation(chain)["skipped"])

	def quotation(self, chain: dict) -> dict:
		return next(step for step in chain["steps"] if step["document_type"] == kinds.QUOTATION)

	def test_without_rows_the_lead_type_decides(self):
		lead = self.content_lead()
		with patch(self.STAGES, return_value=[]):
			chain = hub.get_document_chain(lead, acting_user=BDE)
		self.assertEqual([step["document_type"] for step in chain["steps"]], [kinds.PROPOSAL, "Project"])

	def test_a_department_chain_keeps_the_lead_types_uat_and_template(self):
		stages = [(kinds.SRS, "Spec"), (kinds.PROPOSAL, "Proposal")]
		content = kinds.department_chain(kinds.CHAINS[kinds.CONTENT_LEAD], stages)
		self.assertEqual(content.types, (kinds.PROPOSAL, kinds.SRS))
		self.assertEqual(content.project_after, kinds.SRS)
		self.assertFalse(content.uat)
		self.assertEqual(content.template, kinds.STRATEGY_TEMPLATE)
		self.assertEqual(content.label(kinds.SRS), "Spec")
		erp = kinds.department_chain(kinds.DEFAULT_CHAIN, stages)
		self.assertTrue(erp.uat)
		self.assertIsNone(erp.template)
		self.assertEqual(erp.label(kinds.WORK_ORDER), "Project Agreement")


class TestContentLeadChain(ClientDocumentTestCase):
	def new_lead(self) -> str:
		return make_content_lead(
			BDE,
			"Nila Das",
			company_name=f"Kochi Cafe {frappe.generate_hash(length=6)}",
			email_id=f"nila.{frappe.generate_hash(length=6)}@kochicafe.example",
			tbo_segment="Medium",
		)

	def test_a_content_lead_starts_from_the_strategy_preset(self):
		lead = self.new_lead()
		proposal = make_hub_proposal(lead, BDE)
		self.assertEqual(proposal["template"], kinds.STRATEGY_TEMPLATE)
		self.assertEqual(proposal["solution_type"], kinds.STRATEGY_TEMPLATE)
		sections = {row["section_type"]: row for row in proposal["sections"]}
		self.assertEqual(sections["Business Challenges"]["heading"], "Goals & KPIs")
		self.assertEqual(sections["Implementation Plan"]["heading"], "6-Month Roadmap")
		self.assertFalse(sections["Technical Architecture"]["enabled"])
		roadmap = sections["Implementation Plan"]["body"]
		self.assertIn("Month 6", roadmap)
		self.assertNotIn("Analysis", roadmap)
		self.assertIn("Credentials handover", sections["Terms & Conditions"]["body"])
		self.assertIn("Handback on cancellation", sections["Terms & Conditions"]["body"])
		# a template named by the caller still wins, and an ERP lead is not moved
		erp = make_hub_proposal(self.lead, BDE)
		self.assertIsNone(erp["template"])
		self.assertEqual(make_hub_proposal(lead, BDE, TEMPLATE)["template"], TEMPLATE)

	def test_the_strategy_preset_keeps_the_ai_number_guard(self):
		lead = self.new_lead()
		make_hub_proposal(lead, BDE)
		guidance = frappe.get_all(
			"TBO Proposal Template Section",
			filters={"parent": kinds.STRATEGY_TEMPLATE, "section_type": "Business Challenges"},
			pluck="guidance",
		)[0]
		self.assertIn("Never invent a number", guidance)

	def test_after_the_accepted_proposal_the_next_action_is_the_project(self):
		lead = self.new_lead()
		proposal = make_accepted_proposal(lead, BDE, kinds.STRATEGY_TEMPLATE, SERVICE)
		chain = hub.get_document_chain(lead, acting_user=BDE)
		self.assertEqual([step["document_type"] for step in chain["steps"]], [kinds.PROPOSAL, "Project"])
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["source_type"], chain["next"]["source"]),
			("create_project", kinds.PROPOSAL, proposal),
		)
		self.assertRaises(frappe.ValidationError, make_hub_document, proposal, kinds.QUOTATION, BDE)

	def test_an_erp_lead_keeps_the_full_chain(self):
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		chain = hub.get_document_chain(self.lead, acting_user=BDE)
		self.assertEqual(
			[step["document_type"] for step in chain["steps"]][:3],
			[kinds.PROPOSAL, kinds.QUOTATION, kinds.WORK_ORDER],
		)
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["document_type"], chain["next"]["source"]),
			("create", kinds.QUOTATION, proposal),
		)
		# a proposal is not what an ERP lead's project is made from
		self.assertRaises(
			frappe.ValidationError,
			hub.link_project,
			self.lead,
			"PROJ-0050",
			proposal=proposal,
			acting_user=BDE,
		)

	def test_the_hub_makes_the_project_from_the_accepted_proposal(self):
		lead = self.new_lead()
		name, _token = make_sent_proposal(lead, BDE, kinds.STRATEGY_TEMPLATE, SERVICE)
		# not accepted yet
		self.assertRaises(frappe.ValidationError, hub.get_accepted_proposal, name, acting_user=BDE)
		self.assertRaises(
			frappe.ValidationError, hub.link_project, lead, "PROJ-0051", proposal=name, acting_user=BDE
		)
		accept_as_client(name)
		brief = hub.get_accepted_proposal(name, acting_user=BDE)
		self.assertEqual(brief["proposal"], name)
		self.assertEqual(brief["lead"], lead)
		self.assertEqual(brief["tbo_lead_type"], "Content / Digital Marketing")
		self.assertEqual(brief["start"], str(getdate(nowdate())))
		self.assertEqual(brief["end"], str(add_days(frappe.utils.add_months(getdate(nowdate()), 6), -1)))
		self.assertEqual([month["month"] for month in brief["months"]], [1, 2, 3, 4, 5, 6])
		self.assertEqual(brief["months"][0]["start"], brief["start"])
		self.assertEqual(brief["months"][-1]["end"], brief["end"])
		self.assertIn("Month 1", brief["roadmap"])
		self.assertIn("calendar", brief["deliverables"])
		chain = hub.link_project(
			lead, "PROJ-0052", proposal=name, url="https://hub.example/projects/PROJ-0052", acting_user=BDE
		)
		self.assertEqual(chain["steps"][-1]["name"], "PROJ-0052")
		self.assertIsNone(chain["next"])
		self.assertEqual(hub.get_accepted_proposal(name, acting_user=BDE)["hub_project"], "PROJ-0052")
		self.assertRaises(
			frappe.ValidationError, hub.link_project, lead, "PROJ-0053", proposal=name, acting_user=BDE
		)


class TestFlexibleChain(ClientDocumentTestCase):
	"""Skip a step, start anywhere, make one in between, bring one back; the next document made
	when one is accepted, the revision when changes are asked (docs/client-documents.md §9)."""

	DOCUMENTS = (kinds.PROPOSAL, kinds.WORK_ORDER, kinds.BRD, kinds.SRS, kinds.PLAN)

	def setUp(self):
		super().setUp()
		enable_client_documents(proposal_is_quotation=True)

	def chain(self, user=BDE):
		return hub.get_document_chain(self.lead, acting_user=user)

	def step(self, chain, kind):
		return next(step for step in chain["steps"] if step["document_type"] == kind)

	def said(self, text):
		return frappe.db.exists(
			"Comment", {"reference_doctype": "Lead", "reference_name": self.lead, "content": ("like", text)}
		)

	def test_skip_two_in_a_row_then_continue_and_bring_one_back(self):
		draft = make_hub_proposal(self.lead, BDE, TEMPLATE)
		# the proposal went by email; it is never skipped
		mark_hub_sent_outside(self.lead, BDE)
		chain = skip_hub_steps(self.lead, list(self.DOCUMENTS[1:3]), "Repeat client, scope agreed", BDE)
		for kind in self.DOCUMENTS[1:3]:
			step = self.step(chain, kind)
			self.assertEqual((step["status"], step["done"]), ("Skipped", False))
			self.assertEqual(step["skipped"]["reason"], "Repeat client, scope agreed")
			self.assertEqual(step["skipped"]["by"], BDE)
			self.assertIn("bring_back", step["actions"])
		self.assertTrue(self.said("Skipped %Repeat client, scope agreed%"))
		# kept for the app and the reports
		self.assertEqual(
			frappe.db.count("TBO Lead Document Step", {"lead": self.lead, "status": "Skipped"}), 2
		)
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["document_type"], chain["next"]["source"]),
			("create", kinds.SRS, None),
		)
		# the SRS made after them: filled from the skipped draft, which isn't named as its source
		self.assertEqual(self.step(chain, kinds.SRS)["prefill"], draft["name"])
		srs_doc = hub.create_document(None, kinds.SRS, self.lead, acting_user=BDE)["proposal"]
		self.assertEqual((srs_doc["document_type"], srs_doc["source_document"]), (kinds.SRS, None))
		self.assertEqual(
			[row["module_name"] for row in srs_doc["modules"]],
			[row["module_name"] for row in draft["modules"]],
		)
		self.assertTrue(self.said("%made the SRS%from the lead%"))
		# the BRD back, then made in between: it is next again, before the SRS
		chain = hub.bring_back_step(self.lead, kinds.BRD, acting_user=BDE)
		self.assertIsNone(self.step(chain, kinds.BRD)["skipped"])
		self.assertEqual((chain["next"]["action"], chain["next"]["document_type"]), ("create", kinds.BRD))
		self.assertTrue(self.said("Brought back BRD%"))
		brd_doc = make_hub_document_from_lead(self.lead, kinds.BRD, BDE)
		chain = self.chain()
		self.assertEqual(self.step(chain, kinds.BRD)["name"], brd_doc)
		self.assertEqual((chain["next"]["name"], chain["next"]["label"]), (brd_doc, "Review and send"))
		# the skipped ones stay skipped, the proposal sent outside
		self.assertEqual(self.step(chain, kinds.WORK_ORDER)["status"], "Skipped")
		self.assertEqual(self.step(chain, kinds.PROPOSAL)["status"], "Sent outside")

	def test_start_in_the_middle(self):
		plan_doc = make_hub_document_from_lead(self.lead, kinds.PLAN, BDE)
		chain = self.chain()
		for kind in self.DOCUMENTS[1:4]:
			step = self.step(chain, kind)
			self.assertEqual((step["status"], step.get("implicit")), ("Not used", True))
		# the proposal is never not used: it is still to send (or mark sent outside), and next
		proposal_step = self.step(chain, kinds.PROPOSAL)
		self.assertIsNone(proposal_step["status"])
		self.assertIn("send_outside", proposal_step["actions"])
		self.assertNotIn("skip", proposal_step["actions"])
		self.assertEqual(
			chain["next"],
			{"action": "create_proposal", "document_type": kinds.PROPOSAL, "label": "New proposal"},
		)
		# a step further on is out of order: not for a BD who isn't the lead's owner
		assign_lead_to(self.lead, OTHER_BDE)
		self.assertRaises(
			frappe.ValidationError, hub.create_document, None, kinds.BRD, self.lead, acting_user=OTHER_BDE
		)
		# marked not used in one go, with one reason, so the app and the reports have them
		skip_hub_steps(
			self.lead, list(self.DOCUMENTS[1:4]), "Repeat client: plan only", BDE, status="Not used"
		)
		self.assertEqual(
			frappe.db.count("TBO Lead Document Step", {"lead": self.lead, "status": "Not used"}), 3
		)
		with self.assertRaisesRegex(frappe.ValidationError, "can't be skipped"):
			skip_hub_steps(self.lead, [kinds.PROPOSAL], "Repeat client", BDE, status="Not used")
		mark_hub_sent_outside(self.lead, BDE)
		hub.save_proposal(plan_doc, json.dumps({"start_date": nowdate()}), acting_user=BDE)
		send_hub_proposal(plan_doc, BDE)
		accept_as_client(plan_doc)
		chain = self.chain()
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["source_type"], chain["next"]["source"]),
			("create_project", kinds.PLAN, plan_doc),
		)
		# the approved plan makes the project, not the lead
		with self.assertRaisesRegex(frappe.ValidationError, "made from its implementation plan"):
			hub.link_project(self.lead, "PROJ-0070", acting_user=BDE)
		hub.link_project(self.lead, "PROJ-0071", plan_doc, acting_user=BDE)
		self.assertFalse(
			frappe.db.exists("TBO Lead Document Step", {"lead": self.lead, "document_type": "Project"})
		)

	def test_a_project_straight_from_the_lead_and_its_uat(self):
		mark_hub_sent_outside(self.lead, BDE)
		skip_hub_steps(self.lead, list(self.DOCUMENTS[1:]), "Support renewal: straight to the project", BDE)
		chain = self.chain()
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["source_type"], chain["next"]["source"]),
			("create_project", "Lead", None),
		)
		chain = hub.link_project(
			self.lead, "PROJ-0060", url="https://hub.example/helpdesk/projects/PROJ-0060", acting_user=BDE
		)
		self.assertTrue(self.step(chain, "Project")["done"])
		self.assertEqual(
			self.step(chain, "Project")["url"], "https://hub.example/helpdesk/projects/PROJ-0060"
		)
		# its UAT has no SRS to test: it waits, saying so, and can be skipped
		self.assertIsNone(chain["next"])
		self.assertIn("made straight from the lead", chain["note"])
		self.assertIn("skip", self.step(chain, "UAT")["actions"])
		# the same project again changes nothing; another is refused
		hub.link_project(self.lead, "PROJ-0060", acting_user=BDE)
		self.assertRaises(frappe.ValidationError, hub.link_project, self.lead, "PROJ-0061", acting_user=BDE)
		chain = hub.record_uat(status="Signed", signed_by="Asha Menon", lead=self.lead, acting_user=BDE)
		self.assertTrue(self.step(chain, "UAT")["done"])
		self.assertIsNone(chain["next"])
		self.assertEqual(
			frappe.db.get_value(
				"TBO Lead Document Step",
				{"lead": self.lead, "document_type": "Project"},
				"warranty_starts_on",
			),
			getdate(add_days(nowdate(), 1)),
		)

	def test_no_project(self):
		mark_hub_sent_outside(self.lead, BDE)
		chain = skip_hub_steps(self.lead, [*self.DOCUMENTS[1:], "Project", "UAT"], "Consulting only", BDE)
		self.assertIsNone(chain["next"])
		self.assertIsNone(chain["note"])
		self.assertTrue(all(step["skipped"] for step in chain["steps"]))
		# the UAT without a project, while the project is skipped, waits with a note
		hub.bring_back_step(self.lead, "UAT", acting_user=BDE)
		chain = self.chain()
		self.assertIsNone(chain["next"])
		self.assertIn("needs a project", chain["note"])

	def test_what_cant_be_skipped(self):
		self.assertRaises(frappe.ValidationError, skip_hub_steps, self.lead, [kinds.BRD], "  ", BDE)
		self.assertRaises(frappe.ValidationError, skip_hub_steps, self.lead, ["Invoice"], "Not needed", BDE)
		proposal = make_hub_proposal(self.lead, BDE, TEMPLATE)["name"]
		price_hub_proposal(proposal, BDE, SERVICE)
		# the proposal never: the lead is won only once it has gone; it may be sent outside instead
		with self.assertRaisesRegex(frappe.ValidationError, "can't be skipped"):
			skip_hub_steps(self.lead, [kinds.PROPOSAL], "Price agreed on the call", BDE)
		actions = self.step(self.chain(), kinds.PROPOSAL)["actions"]
		self.assertIn("send_outside", actions)
		self.assertNotIn("skip", actions)
		self.assertIn("skip", self.step(self.chain(), kinds.BRD)["actions"])
		send_hub_proposal(proposal, BDE)
		# with the client: only a revision changes it
		with self.assertRaisesRegex(frappe.ValidationError, "only revised"):
			skip_hub_steps(self.lead, [kinds.PROPOSAL], "Changed our mind", BDE)
		self.assertFalse({"skip", "send_outside"} & set(self.step(self.chain(), kinds.PROPOSAL)["actions"]))
		# made while another is with the client: refused (skip it, or wait for the client)
		self.assertRaises(
			frappe.ValidationError, hub.create_document, None, kinds.BRD, self.lead, acting_user=BDE
		)

	def test_proposal_sent_outside_the_system(self):
		enable_lead_pipeline()
		self.addCleanup(disable_lead_pipeline)
		# the file that went is required, and only a proposal goes this way
		with self.assertRaisesRegex(frappe.ValidationError, "Attach the proposal"):
			mark_hub_sent_outside(self.lead, BDE, content=b"")
		self.assertRaises(
			frappe.ValidationError, mark_hub_sent_outside, self.lead, BDE, document_type=kinds.BRD
		)
		# not the lead's owner, a head or a manager: refused, as a skip is
		assign_lead_to(self.lead, OTHER_BDE)
		self.assertRaises(frappe.PermissionError, mark_hub_sent_outside, self.lead, OTHER_BDE)

		chain = mark_hub_sent_outside(self.lead, BDE, note="Sent from Outlook on 20 Nov")
		step = self.step(chain, kinds.PROPOSAL)
		self.assertEqual((step["status"], step["done"]), ("Sent outside", False))
		sent = step["skipped"]
		self.assertEqual(
			(sent["reason"], sent["by"], sent["file_name"]),
			("Sent from Outlook on 20 Nov", BDE, "Malabar proposal.pdf"),
		)
		self.assertEqual(
			frappe.db.get_value("File", sent["file"], ["attached_to_doctype", "attached_to_name"]),
			("Lead", self.lead),
		)
		self.assertIn("bring_back", step["actions"])
		self.assertNotIn("skip", step["actions"])
		# the chain moves on, the lead is at Proposal Sent and the owner is told
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["document_type"]), ("create", kinds.WORK_ORDER)
		)
		self.assertEqual(frappe.db.get_value("Lead", self.lead, "tbo_stage"), "Proposal Sent")
		self.assertTrue(self.said("Proposal sent outside the system: Malabar proposal.pdf%"))
		with self.assertRaisesRegex(frappe.ValidationError, "already sent outside"):
			mark_hub_sent_outside(self.lead, BDE)
		self.assertRaises(frappe.ValidationError, skip_hub_steps, self.lead, [kinds.PROPOSAL], "No", BDE)
		# undone: a step to do again; the file stays on the lead
		chain = hub.bring_back_step(self.lead, kinds.PROPOSAL, acting_user=BDE)
		self.assertIsNone(self.step(chain, kinds.PROPOSAL)["skipped"])
		self.assertEqual(chain["next"]["action"], "create_proposal")
		self.assertTrue(frappe.db.exists("File", sent["file"]))

	def test_a_proposal_sent_from_here_marked_accepted(self):
		enable_lead_pipeline()
		self.addCleanup(disable_lead_pipeline)
		# not sent yet: nothing to accept
		self.assertNotIn("mark_accepted", self.step(self.chain(BDE), kinds.PROPOSAL)["actions"])
		with self.assertRaisesRegex(frappe.ValidationError, "Send the proposal first"):
			mark_hub_accepted(self.lead, BDE)
		proposal, _token = make_sent_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		self.assertIn("mark_accepted", self.step(self.chain(BDE), kinds.PROPOSAL)["actions"])
		self.assertTrue(hub.get_proposal(proposal, acting_user=BDE)["can_mark_accepted"])
		# how is required; a BD assigned to the lead may not
		with self.assertRaisesRegex(frappe.ValidationError, "Say how the client accepted"):
			mark_hub_accepted(self.lead, BDE, note=" ")
		assign_lead_to(self.lead, OTHER_BDE)
		self.assertRaises(frappe.PermissionError, mark_hub_accepted, self.lead, OTHER_BDE)
		self.assertFalse(hub.get_proposal(proposal, acting_user=OTHER_BDE)["can_mark_accepted"])

		with patch("frappe.enqueue") as enqueue:
			chain = mark_hub_accepted(self.lead, BDE, note="Director said yes on the call")
		step = self.step(chain, kinds.PROPOSAL)
		self.assertEqual((step["status"], step["done"]), (p.ACCEPTED, True))
		self.assertNotIn("mark_accepted", step["actions"])
		row = frappe.db.get_value(
			p.DOCTYPE,
			proposal,
			["decided_by_name", "decided_by_email", "accepted_by_user", "acceptance_note"],
			as_dict=True,
		)
		self.assertEqual(
			(row.decided_by_name, row.decided_by_email, row.accepted_by_user, row.acceptance_note),
			("Asha Menon", None, BDE, "Director said yes on the call"),
		)
		self.assertTrue(hub.get_proposal(proposal, acting_user=BDE)["accepted_by"])
		# as the client's Accept: the quotation accepted, the lead won, the next one prepared
		quotation = frappe.db.get_value(p.DOCTYPE, proposal, "quotation")
		self.assertEqual(frappe.db.get_value("Quotation", quotation, "tbo_quote_status"), q.ACCEPTED)
		self.assertEqual(frappe.db.get_value("Lead", self.lead, "tbo_stage"), CLOSED_WON)
		self.assertIn(
			("tbo_smart.lead_pipeline.client_documents.after_decision", proposal, True),
			[
				(c.args[0] if c.args else None, c.kwargs.get("name"), c.kwargs.get("accepted"))
				for c in enqueue.call_args_list
			],
		)
		self.assertTrue(self.said("%marked the proposal%accepted: Director said yes on the call"))
		with self.assertRaisesRegex(frappe.ValidationError, "already accepted"):
			mark_hub_accepted(self.lead, BDE)

	def test_a_proposal_sent_outside_marked_accepted(self):
		enable_lead_pipeline()
		self.addCleanup(disable_lead_pipeline)
		sent = mark_hub_sent_outside(self.lead, BDE)
		self.assertIn("mark_accepted", self.step(sent, kinds.PROPOSAL)["actions"])
		file = self.step(sent, kinds.PROPOSAL)["skipped"]["file"]

		chain = mark_hub_accepted(self.lead, BDE, note="Signed copy came back by email")
		step = self.step(chain, kinds.PROPOSAL)
		self.assertEqual((step["status"], step["done"]), ("Accepted outside", True))
		self.assertEqual(
			(step["skipped"]["reason"], step["skipped"]["file"]), ("Signed copy came back by email", file)
		)
		# accepted stays: no undo, no second time, no sending outside again
		self.assertFalse({"bring_back", "mark_accepted", "send_outside"} & set(step["actions"]))
		with self.assertRaisesRegex(frappe.ValidationError, "can't be undone"):
			hub.bring_back_step(self.lead, kinds.PROPOSAL, acting_user=BDE)
		with self.assertRaisesRegex(frappe.ValidationError, "already accepted"):
			mark_hub_accepted(self.lead, BDE)
		# the lead is won and the chain carries on to the agreement, made from the lead
		self.assertEqual(frappe.db.get_value("Lead", self.lead, "tbo_stage"), CLOSED_WON)
		self.assertEqual(
			(chain["next"]["action"], chain["next"]["document_type"], chain["next"]["source"]),
			("create", kinds.WORK_ORDER, None),
		)
		self.assertTrue(self.said("%marked the proposal accepted: Signed copy came back by email"))

	def test_who_may_skip_and_work_out_of_order(self):
		make_user(MANAGER, ["Sales User", "Sales Manager"])
		# assigned: they may write the lead, but it isn't theirs
		assign_lead_to(self.lead, OTHER_BDE)
		chain = self.chain(OTHER_BDE)
		self.assertFalse(chain["can_steer"])
		self.assertFalse({"skip", "send_outside"} & set(self.step(chain, kinds.PROPOSAL)["actions"]))
		self.assertRaises(
			frappe.PermissionError, skip_hub_steps, self.lead, [kinds.BRD], "Not needed", OTHER_BDE
		)
		# the next step is theirs to make; a step further on isn't
		self.assertEqual(chain["next"]["action"], "create_proposal")
		self.assertRaises(
			frappe.ValidationError, hub.create_document, None, kinds.BRD, self.lead, acting_user=OTHER_BDE
		)
		# a manager may, and the owner is told
		chain = skip_hub_steps(self.lead, [kinds.BRD], "Price agreed with the director", MANAGER)
		self.assertEqual(self.step(chain, kinds.BRD)["skipped"]["by"], MANAGER)

	def test_a_lost_lead_moves_nothing(self):
		frappe.set_user("Administrator")
		change_lead_stage(self.lead, "Wrong Number")
		frappe.set_user(HUB)
		chain = self.chain()
		self.assertIn("Wrong Number", chain["blocked"])
		self.assertIsNone(chain["next"])
		self.assertFalse(chain["can_steer"])
		self.assertFalse(any({"create", "skip"} & set(step["actions"]) for step in chain["steps"]))
		self.assertRaises(frappe.ValidationError, make_hub_proposal, self.lead, BDE, TEMPLATE)
		self.assertRaises(frappe.ValidationError, skip_hub_steps, self.lead, [kinds.PROPOSAL], "Lost", BDE)

	def test_the_quotation_is_made_when_the_proposal_is_accepted(self):
		enable_client_documents()
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		documents.after_decision(proposal, True)
		made = frappe.get_all(
			p.DOCTYPE,
			filters={"lead": self.lead, "document_type": kinds.QUOTATION},
			fields=["name", "status", "source_document", "quotation", "prepared_by"],
		)
		self.assertEqual(len(made), 1)
		self.assertEqual(
			(made[0].status, made[0].source_document, made[0].prepared_by), (p.DRAFT, proposal, BDE)
		)
		self.assertTrue(made[0].quotation)
		self.assertTrue(self.said(f"Quotation {made[0].quotation} created from the accepted proposal%"))
		self.assertEqual(self.chain()["next"]["label"], "Review and send")
		# once: run again, nothing more is made
		documents.after_decision(proposal, True)
		self.assertEqual(frappe.db.count(p.DOCTYPE, {"lead": self.lead, "document_type": kinds.QUOTATION}), 1)

	def test_the_proposal_is_the_quotation_so_the_agreement_is_prepared(self):
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		documents.after_decision(proposal, True)
		self.assertFalse(frappe.db.exists(p.DOCTYPE, {"lead": self.lead, "document_type": kinds.QUOTATION}))
		order = frappe.db.get_value(p.DOCTYPE, {"lead": self.lead, "document_type": kinds.WORK_ORDER}, "name")
		self.assertTrue(order)
		self.assertTrue(self.said(f"Project Agreement {order} prepared from {proposal}%"))

	def test_changes_asked_make_the_revision(self):
		proposal = make_accepted_proposal(self.lead, BDE, TEMPLATE, SERVICE)
		order = make_hub_document(proposal, kinds.WORK_ORDER, BDE)["proposal"]["name"]
		hub.save_proposal(order, json.dumps({"start_date": nowdate()}), acting_user=BDE)
		send_hub_proposal(order, BDE)
		decline_as_client(order, "Add payroll to the scope")
		self.assertTrue(self.said("Asha Menon asked for changes to the agreement%Add payroll to the scope"))
		documents.after_decision(order, False)
		revision = frappe.db.get_value(
			p.DOCTYPE, {"lead": self.lead, "document_type": kinds.WORK_ORDER, "is_latest": 1}, "name"
		)
		self.assertNotEqual(revision, order)
		changes = hub.get_proposal(revision, acting_user=BDE)["changes_asked"]
		self.assertEqual((changes["name"], changes["reason"]), (order, "Add payroll to the scope"))
		self.assertEqual(
			self.chain()["next"],
			{
				"action": "open",
				"document_type": kinds.WORK_ORDER,
				"name": revision,
				"label": "Review and send",
			},
		)
		# the client's page says what happens next
		self.assertIn("send you the updated agreement with your changes", client_page_html(order))


class TestProposalBeforeWon(ClientDocumentTestCase):
	"""A person marks a lead Closed – Won only once its proposal has reached the client, sent from
	here or sent outside the system (docs/lead-pipeline.md §2.1, *Proposal before Won*)."""

	def win(self, lead=None):
		return hub_leads.set_stage(lead or self.lead, CLOSED_WON, acting_user=BDE)

	def won_refused(self, lead=None):
		return hub_leads.get_lead(lead or self.lead, acting_user=BDE)["lead"]["won_refused"]

	def stage(self, lead=None):
		return frappe.db.get_value("Lead", lead or self.lead, "tbo_stage")

	def test_won_waits_for_the_proposal_to_go(self):
		self.assertIn("Send the proposal", self.won_refused())
		with self.assertRaisesRegex(frappe.ValidationError, "Send the proposal"):
			self.win()
		# a draft hasn't gone
		proposal = make_hub_proposal(self.lead, BDE, TEMPLATE)["name"]
		price_hub_proposal(proposal, BDE, SERVICE)
		self.assertRaises(frappe.ValidationError, self.win)
		send_hub_proposal(proposal, BDE)
		self.assertIsNone(self.won_refused())
		self.win()
		self.assertEqual(self.stage(), CLOSED_WON)
		# a revision made since doesn't take it back
		hub.create_revision(proposal, acting_user=BDE)
		hub_leads.set_stage(self.lead, NEGOTIATION, acting_user=BDE)
		self.win()

	def test_sent_outside_counts_and_undoing_it_takes_it_back(self):
		mark_hub_sent_outside(self.lead, BDE)
		self.assertIsNone(self.won_refused())
		hub.bring_back_step(self.lead, kinds.PROPOSAL, acting_user=BDE)
		self.assertIn("Send the proposal", self.won_refused())
		self.assertRaises(frappe.ValidationError, self.win)
		mark_hub_sent_outside(self.lead, BDE)
		self.win()
		self.assertEqual(self.stage(), CLOSED_WON)
		self.assertIsNone(self.won_refused())

	def test_the_system_and_proposals_off_are_not_asked(self):
		# the client accepting a document wins the lead as the system does
		enable_lead_pipeline()
		self.addCleanup(disable_lead_pipeline)
		frappe.set_user("Administrator")
		self.assertTrue(advance_lead(self.lead, CLOSED_WON, "quotation accepted"))
		self.assertEqual(self.stage(), CLOSED_WON)
		# with the pipeline off Proposals is off too (it needs Quotations, which need the pipeline),
		# so Convert by hand isn't asked: nothing could be sent from here to answer it
		disable_lead_pipeline()
		other = make_lead(BDE, "Ravi Kumar", company_name=f"Kochi Traders {frappe.generate_hash(length=6)}")
		self.assertIsNone(won_refusal(other))
		frappe.set_user(HUB)
		# Proposals off: nothing to send, nothing asked
		disable_proposals()
		self.assertIsNone(self.won_refused(other))
		self.win(other)
		self.assertEqual(self.stage(other), CLOSED_WON)


class TestLeadCustomer(ClientDocumentTestCase):
	"""The Customer made from a lead whose proposal has gone (docs/hub-leads-api.md §2.41)."""

	def setUp(self):
		super().setUp()
		enable_lead_pipeline()
		self.addCleanup(disable_lead_pipeline)

	def create(self, user=BDE, **params):
		return hub_leads.create_lead_customer(self.lead, acting_user=user, **params)

	def shown(self):
		return hub_leads.get_lead(self.lead, acting_user=BDE)["lead"]

	def client(self):
		return frappe.db.get_value("Lead", self.lead, "company_name")

	def test_only_in_proposal_sent_with_the_proposal(self):
		self.assertFalse(self.shown()["can_create_customer"])
		self.assertRaises(frappe.ValidationError, self.create)
		# the stage alone, with no proposal behind it, isn't enough
		change_lead_stage(self.lead, PROPOSAL_SENT)
		self.assertFalse(self.shown()["can_create_customer"])
		self.assertRaises(frappe.ValidationError, self.create)
		mark_hub_sent_outside(self.lead, BDE)
		self.assertTrue(self.shown()["can_create_customer"])
		change_lead_stage(self.lead, NEGOTIATION)
		self.assertFalse(self.shown()["can_create_customer"])
		self.assertRaises(frappe.ValidationError, self.create)

	def test_made_from_the_lead_once(self):
		mark_hub_sent_outside(self.lead, BDE)
		lead = self.create()["lead"]
		customer = lead["customer"]
		self.assertEqual(customer["customer_name"], self.client())
		self.assertEqual(frappe.db.get_value("Customer", customer["name"], "lead_name"), self.lead)
		self.assertEqual(frappe.db.get_value("Lead", self.lead, "customer"), customer["name"])
		self.assertFalse(lead["can_create_customer"])
		self.assertRaisesRegex(frappe.ValidationError, "already has a customer", self.create)
		self.assertEqual(frappe.db.count("Customer", {"lead_name": self.lead}), 1)

	def test_a_repeat_client_is_linked_after_the_person_confirms(self):
		customer = make_customer(self.client())
		mark_hub_sent_outside(self.lead, BDE)
		self.assertEqual(self.create()["existing"]["name"], customer)
		self.assertIsNone(self.shown()["customer"])
		lead = self.create(link_existing=1)["lead"]
		self.assertEqual(lead["customer"]["name"], customer)
		self.assertEqual(frappe.db.count("Customer", {"customer_name": self.client()}), 1)
		# its older invoices don't become this lead's
		self.assertFalse(frappe.db.get_value("Customer", customer, "lead_name"))
		# the deal keeps it, so the order is made out to it
		deal = make_opportunity(frappe.get_doc("Lead", self.lead))
		self.assertEqual(frappe.db.get_value("Opportunity", deal, "tbo_customer"), customer)

	def test_who_may(self):
		make_user(OTHER_BDE, ["Sales User", "Business Development Executive"])
		mark_hub_sent_outside(self.lead, BDE)
		self.assertRaises(frappe.PermissionError, self.create, OTHER_BDE)
		self.assertEqual(
			frappe.allowed_http_methods_for_whitelisted_func[hub_leads.create_lead_customer], ["POST"]
		)
