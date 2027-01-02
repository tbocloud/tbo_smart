"""Proposals and the money after them, for the hub's Leads overview (docs/hub-leads-api.md §2.8).

For the overview's lead owners and period: the proposals sent and their value, the value won,
the advances received, and every payment split still to come in, by month.

Where the money is read from (ERPNext v15):

- **A lead's Sales Orders:** submitted orders whose deal (`opportunity`) was made from the lead,
  or whose items come from one of the lead's quotations (`Sales Order Item.prevdoc_docname`).
- **Collected** in the period (`advances`): customer receipts (Payment Entry, Receive, submitted),
  by the receipt's posting date, allocated to those orders or naming the scope's invoices (on
  the orders and made by hand), and advances pulled into those invoices; an invoice's receipts
  at the scope's share of it, as `invoiced`. ERPNext moves an advance's allocation from the
  order to the invoice that pulls it in, so each receipt counts once.
- **Received on an order:** the larger of its `advance_paid` and what its invoices have been
  paid (each invoice's paid share, split over the orders its items come from). Payment Schedule
  `paid_amount` is left aside: ERPNext fills it only when a receipt names the payment term.
  The received amount settles the order's splits in due order.
- **Received on a quotation** (a lead without an order): what the lead's invoices made by hand
  (`manual_lines`) have been paid, settling its splits the same way. With an order they are left
  aside: nothing says the invoice bills the order. With several quotations the oldest is
  settled first.
- **Splits:** an order's payment schedule; ERPNext doesn't carry a quotation's payment terms
  to its order (`field_no_map`), so an order with only ERPNext's filler row takes its
  quotation's schedule as shares of the order's total. A quotation not ordered yet has its own
  (the latest version, with the client or accepted; a lead may have several proposals). A schedule ERPNext made up itself (one 100% row with no
  payment term) says nothing about the splits, so the proposal's Payment Terms milestones
  ("Advance on signing | 30%") are used, as the share of the total with no date; without them
  the whole amount is one split (dated on an order, undated on a quotation).
- **Status:** Received (nothing left), Overdue (an order's split past its date), Due (on or
  before a week from today; a quotation's split past its date is expected now, never overdue:
  the client hasn't committed yet) or Upcoming (later, or no date).
"""

import frappe
from frappe.query_builder.functions import IfNull
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, today

from tbo_smart.api.mobile.utils import get_full_names
from tbo_smart.lead_pipeline import document_types as kinds
from tbo_smart.lead_pipeline.dashboard import company_currency
from tbo_smart.lead_pipeline.overview import LeadOverview
from tbo_smart.lead_pipeline.proposals import DOCTYPE as PROPOSAL
from tbo_smart.lead_pipeline.proposals import payment_milestones
from tbo_smart.lead_pipeline.quotations import ACCEPTED, WITH_CLIENT
from tbo_smart.sales import DEAL, LEAD_LINK

RECEIVED, DUE, OVERDUE, UPCOMING = "Received", "Due", "Overdue", "Upcoming"
SALES_ORDER, QUOTATION, SALES_INVOICE = "Sales Order", "Quotation", "Sales Invoice"
EXPECTED_QUOTES = (*WITH_CLIENT, ACCEPTED)
DUE_SOON_DAYS = 7
MONTHS_AHEAD = 6
MAX_SPLITS = 300
# invoices, and receipts, listed behind their totals
MAX_ROWS = 300
TOLERANCE = 0.005


class ProposalMoney(LeadOverview):
	"""The money figures for `owners` (None: everyone) from `from_date` to `to_date`."""

	def build_money(self) -> dict:
		self.today = getdate(today())
		orders = self.lead_orders()
		by_hand = manual_lines(self.lead_criterion(), self.Lead)
		lines = [*invoice_lines(list(orders)), *by_hand]
		splits = self.splits(orders, received_by_hand(by_hand))
		invoices = self.invoiced(lines, orders)
		receipts = self.collected(orders, lines)
		sent = self.sent_proposals()
		won = [row.name for row in self.closed_rows("Won")]
		return {
			"from_date": self.from_date,
			"to_date": self.to_date,
			"currency": company_currency(),
			"totals": {
				"proposals_sent": sent["count"],
				"proposals_value": sent["value"],
				"unpriced_sent": sent["unpriced"],
				"won": len(won),
				"won_value": self.won_value(won),
				"advances": flt(sum(row["amount"] for row in receipts), 2),
				"invoiced": flt(sum(row["amount"] for row in invoices), 2),
				"to_collect": flt(sum(row["outstanding"] for row in splits), 2),
				"overdue": flt(sum(row["outstanding"] for row in splits if row["status"] == OVERDUE), 2),
			},
			"by_month": self.by_month(splits),
			"splits": splits[:MAX_SPLITS],
			"splits_total": len(splits),
			"invoices": self.listed(invoices),
			"invoices_total": len(invoices),
			"receipts": self.listed(receipts),
			"receipts_total": len(receipts),
		}

	# ---------- proposals ----------

	def sent_proposals(self) -> dict:
		"""Leads a proposal went to in the period (`sent_leads`), each once, and the value of
		the quotations sent in it: each of a lead's (it may have several proposals) at the last
		version sent."""
		Quotation = self.Quotation
		rows = (
			self.quotation_query()
			.select(
				Quotation.name,
				Quotation.tbo_quote_family,
				Quotation.tbo_lead,
				Quotation.base_grand_total,
			)
			.where((Quotation.docstatus != 2) & self.in_range(Quotation.tbo_sent_on) & self.lead_criterion())
			.orderby(Quotation.tbo_sent_on)
		).run(as_dict=True)
		last = {row.tbo_quote_family or row.name: flt(row.base_grand_total) for row in rows}
		sent = self.sent_leads()
		return {
			"count": len(sent),
			"value": flt(sum(last.values()), 2),
			"unpriced": len(sent - {row.tbo_lead for row in rows}),
		}

	# ---------- orders and receipts ----------

	def lead_orders(self) -> dict:
		"""{sales order: its row and lead} for the leads in scope."""
		return orders_of(self.lead_criterion(), self.Lead)

	def listed(self, rows: list[dict]) -> list[dict]:
		"""The newest `MAX_ROWS` of a total's rows, with their leads' names and owners."""
		rows = sorted(rows, key=lambda row: getdate(row["date"]), reverse=True)[:MAX_ROWS]
		for row in rows:
			row["amount"] = flt(row["amount"], 2)
		self.add_leads(rows)
		return rows

	def collected(self, orders: dict, lines: list) -> list[dict]:
		"""Receipts posted in the period, in the company currency: allocated to these orders, and
		naming or pulled into the invoices of these `lines`, each at the lines' share of it; a row
		per receipt, document and lead."""
		rows = self.order_receipts(orders)
		on_orders = {row["receipt"] for row in rows}
		shares, rates = {}, {}
		for line in lines:
			by_lead = shares.setdefault(line.invoice, {})
			lead = line_lead(line, orders)
			by_lead[lead] = by_lead.get(lead, 0.0) + line.share
			rates[line.invoice] = flt(line.conversion_rate) or 1
		for invoice, payments in invoice_payments(list(shares)).items():
			for payment in payments:
				# an advance still allocated to its order is counted there
				if payment["advance"] and payment["entry"] in on_orders:
					continue
				if self.from_date <= getdate(payment["posting_date"]) < self.end:
					rows += [
						{
							"receipt": payment["entry"],
							"date": payment["posting_date"],
							"mode": payment["mode"],
							"document_type": SALES_INVOICE,
							"document": invoice,
							"lead": lead,
							"amount": payment["amount"] * rates[invoice] * share,
						}
						for lead, share in shares[invoice].items()
					]
		return rows

	def order_receipts(self, orders: dict) -> list[dict]:
		"""The receipts allocated to these orders, company currency, posted in the period: a row
		per receipt and order."""
		if not orders:
			return []
		Entry = frappe.qb.DocType("Payment Entry")
		Reference = frappe.qb.DocType("Payment Entry Reference")
		rows = (
			frappe.qb.from_(Reference)
			.join(Entry)
			.on(Entry.name == Reference.parent)
			.select(
				Entry.name,
				Entry.posting_date,
				Entry.mode_of_payment,
				Entry.source_exchange_rate,
				Reference.reference_name,
				Reference.allocated_amount,
			)
			.where(
				(Reference.parenttype == "Payment Entry")
				& (Reference.reference_doctype == SALES_ORDER)
				& Reference.reference_name.isin(list(orders))
				& (Entry.docstatus == 1)
				& (Entry.payment_type == "Receive")
				& self.in_range(Entry.posting_date)
			)
		).run(as_dict=True)
		found = {}
		for row in rows:
			entry = found.setdefault(
				(row.name, row.reference_name),
				{
					"receipt": row.name,
					"date": row.posting_date,
					"mode": row.mode_of_payment,
					"document_type": SALES_ORDER,
					"document": row.reference_name,
					"lead": orders[row.reference_name].lead,
					"amount": 0.0,
				},
			)
			entry["amount"] += flt(row.allocated_amount) * (flt(row.source_exchange_rate) or 1)
		return list(found.values())

	def invoiced(self, lines: list, orders: dict) -> list[dict]:
		"""What was invoiced in the period, in the company currency: the invoices of these `lines`
		(on the scope's orders, and by hand for its leads: `manual_lines`), each at the lines'
		share of its total; a row per invoice and lead."""
		found = {}
		for line in lines:
			if not self.from_date <= getdate(line.posting_date) < self.end:
				continue
			lead = line_lead(line, orders)
			row = found.setdefault(
				(line.invoice, lead),
				{
					"invoice": line.invoice,
					"date": line.posting_date,
					"due_date": line.due_date,
					"status": line.status,
					"lead": lead,
					"amount": 0.0,
				},
			)
			row["amount"] += line.share * invoice_total(line)
		return list(found.values())

	# ---------- the splits ----------

	def splits(self, orders: dict, by_hand: dict) -> list[dict]:
		"""Every payment split still being paid of the scope's orders, and of the quotations not
		ordered yet (`expected_quotations`; on a lead without an order settled by `by_hand`,
		`received_by_hand`, the oldest first), by due date (undated last)."""
		quotes = expected_quotations(self.lead_criterion(), self.Lead, orders)
		with_order = {row.lead for row in orders.values()}
		by_hand = {lead: amount for lead, amount in by_hand.items() if lead not in with_order}
		sources = self.order_quotations(list(orders))
		schedules = self.schedules(list(orders) + list(quotes) + list(sources.values()))
		milestones = self.milestones(list(quotes) + list(sources.values()))
		received = received_on(orders)
		rows = []
		for name, order in orders.items():
			splits = self.document_splits(
				SALES_ORDER,
				name,
				order.base_grand_total,
				schedules.get(name, []),
				milestones.get(sources.get(name), []),
				schedules.get(sources.get(name), []),
			)
			settle(splits, received.get(name, 0.0))
			if any(row["outstanding"] > TOLERANCE for row in splits):
				rows += [{**row, "lead": order.lead} for row in splits]
		for name, quote in quotes.items():
			splits = self.document_splits(
				QUOTATION, name, quote.base_grand_total, schedules.get(name, []), milestones.get(name, [])
			)
			settle(splits, by_hand.get(quote.lead, 0.0))
			# what is left settles the lead's next quotation
			by_hand[quote.lead] = by_hand.get(quote.lead, 0.0) - sum(row["received"] for row in splits)
			if any(row["outstanding"] > TOLERANCE for row in splits):
				rows += [
					{**row, "lead": quote.lead, "quote_status": quote.tbo_quote_status} for row in splits
				]
		for row in rows:
			row["status"] = self.split_status(row)
		self.add_leads(rows)
		return sorted(
			rows, key=lambda row: (row["due_date"] or getdate("2999-12-31"), row["lead"], row["idx"])
		)

	def schedules(self, parents: list[str]) -> dict:
		"""{order or quotation: its payment schedule rows, in order}."""
		if not parents:
			return {}
		Term = frappe.qb.DocType("Payment Schedule")
		found = {}
		for row in (
			frappe.qb.from_(Term)
			.select(
				Term.parent,
				Term.idx,
				Term.payment_term,
				Term.description,
				Term.due_date,
				Term.invoice_portion,
				Term.base_payment_amount,
			)
			.where(Term.parenttype.isin((SALES_ORDER, QUOTATION)) & Term.parent.isin(parents))
			.orderby(Term.idx)
		).run(as_dict=True):
			found.setdefault(row.parent, []).append(row)
		return found

	def order_quotations(self, orders: list[str]) -> dict:
		"""{order: the quotation its first line comes from}."""
		if not orders:
			return {}
		Item = frappe.qb.DocType("Sales Order Item")
		found = {}
		for order, quotation in (
			frappe.qb.from_(Item)
			.select(Item.parent, Item.prevdoc_docname)
			.where(Item.parent.isin(orders) & (IfNull(Item.prevdoc_docname, "") != ""))
			.orderby(Item.idx)
		).run():
			found.setdefault(order, quotation)
		return found

	def milestones(self, quotations: list[str]) -> dict:
		"""{quotation: the (milestone, share %) rows of the Payment Terms of the newest proposal or
		quotation document it prices}."""
		quotations = [name for name in set(quotations) if name]
		if not quotations:
			return {}
		Proposal = frappe.qb.DocType(PROPOSAL)
		Section = frappe.qb.DocType("TBO Proposal Section")
		found = {}
		for quotation, body in (
			frappe.qb.from_(Proposal)
			.join(Section)
			.on((Section.parent == Proposal.name) & (Section.parenttype == PROPOSAL))
			.select(Proposal.quotation, Section.body)
			.where(
				Proposal.quotation.isin(quotations)
				& Proposal.document_type.isin((kinds.PROPOSAL, kinds.QUOTATION))
				& (Section.section_type == "Payment Terms")
				& (Section.enabled == 1)
			)
			.orderby(Proposal.creation, order=frappe.qb.desc)
		).run():
			rows = payment_milestones(body)
			if rows and quotation not in found:
				found[quotation] = rows
		return found

	@staticmethod
	def document_splits(
		doctype: str, name: str, total, schedule: list, milestones: list, quoted: list = ()
	) -> list[dict]:
		"""The document's splits: its own schedule when a person set one (a payment term, or more
		than one row); for an order, else its quotation's (ERPNext doesn't carry the quotation's
		payment terms to the order), as shares of the order's total; else the proposal's
		milestones, undated; else the whole amount."""

		def split(idx, label, share, amount, due, source):
			return {
				"document_type": doctype,
				"document": name,
				"idx": idx,
				"label": label,
				"percent": flt(share, 2),
				"amount": flt(amount, 2),
				"due_date": getdate(due) if due else None,
				"source": source,
			}

		if not set_by_person(schedule) and set_by_person(quoted):
			return [
				split(
					row.idx,
					row.payment_term or (row.description or "").strip() or None,
					row.invoice_portion,
					flt(total) * flt(row.invoice_portion) / 100,
					row.due_date,
					"quotation",
				)
				for row in quoted
			]
		if set_by_person(schedule):
			return [
				split(
					row.idx,
					row.payment_term or (row.description or "").strip() or None,
					row.invoice_portion,
					row.base_payment_amount,
					row.due_date,
					"schedule",
				)
				for row in schedule
			]
		if milestones:
			return [
				split(idx, label, share, flt(total) * share / 100, None, "proposal")
				for idx, (label, share) in enumerate(milestones, 1)
			]
		due = schedule[0].due_date if (schedule and doctype == SALES_ORDER) else None
		return [split(1, None, 100, total, due, "whole")]

	def split_status(self, row: dict) -> str:
		if row["outstanding"] <= TOLERANCE:
			return RECEIVED
		due = row["due_date"]
		if not due:
			return UPCOMING
		if due < self.today and row["document_type"] == SALES_ORDER:
			return OVERDUE
		return DUE if due <= add_days(self.today, DUE_SOON_DAYS) else UPCOMING

	def add_leads(self, rows: list[dict]) -> None:
		leads = {row["lead"] for row in rows}
		if not leads:
			return
		info = {
			row.name: row
			for row in frappe.get_all(
				"Lead",
				filters={"name": ("in", list(leads))},
				fields=["name", "lead_name", "company_name", "lead_owner"],
				limit_page_length=0,
			)
		}
		names = get_full_names({row.lead_owner for row in info.values() if row.lead_owner})
		for row in rows:
			lead = info.get(row["lead"]) or frappe._dict()
			row.update(
				{
					"lead_name": lead.lead_name,
					"company_name": lead.company_name,
					"lead_owner": lead.lead_owner,
					"owner_name": names.get(lead.lead_owner),
				}
			)

	def by_month(self, splits: list[dict]) -> dict:
		"""What is still to come in: overdue, each of the next six months (this one first; a
		quotation's split past its date is expected this month), later, and undated."""
		first = getdate(get_first_day(self.today))
		months = [getdate(add_months(first, step)) for step in range(MONTHS_AHEAD)]
		amounts = dict.fromkeys(months, 0.0)
		result = {"overdue": 0.0, "later": 0.0, "undated": 0.0}
		for row in splits:
			left = row["outstanding"]
			if left <= TOLERANCE:
				continue
			if row["status"] == OVERDUE:
				result["overdue"] += left
			elif not row["due_date"]:
				result["undated"] += left
			else:
				month = max(getdate(get_first_day(row["due_date"])), first)
				if month in amounts:
					amounts[month] += left
				else:
					result["later"] += left
		return {
			**{key: flt(value, 2) for key, value in result.items()},
			"months": [{"month": month, "amount": flt(amounts[month], 2)} for month in months],
		}


def orders_of(criterion, Lead) -> dict:
	"""{sales order: its row and lead} for the leads `criterion` (over `Lead`) picks: submitted
	orders through the deal made from the lead, or through the lead's quotation on their items."""
	Order = frappe.qb.DocType(SALES_ORDER)
	Item = frappe.qb.DocType("Sales Order Item")
	Deal = frappe.qb.DocType(DEAL)
	Quotation = frappe.qb.DocType(QUOTATION)
	fields = (
		Order.name,
		Order.transaction_date,
		Order.base_grand_total,
		Order.advance_paid,
		Order.conversion_rate,
		Lead.name.as_("lead"),
	)
	by_deal = (
		frappe.qb.from_(Order)
		.join(Deal)
		.on(Deal.name == Order.opportunity)
		.join(Lead)
		.on(Lead.name == Deal[LEAD_LINK])
		.select(*fields)
		.where((Order.docstatus == 1) & criterion)
	).run(as_dict=True)
	by_quote = (
		frappe.qb.from_(Order)
		.join(Item)
		.on(Item.parent == Order.name)
		.join(Quotation)
		.on(Quotation.name == Item.prevdoc_docname)
		.join(Lead)
		.on(Lead.name == Quotation[LEAD_LINK])
		.select(*fields)
		.distinct()
		.where((Order.docstatus == 1) & criterion)
	).run(as_dict=True)
	return {row.name: row for row in (*by_quote, *by_deal)}


def expected_quotations(criterion, Lead, orders: dict) -> dict:
	"""{quotation: its row and lead}, oldest first: the latest version of every quotation with the
	client or accepted that has no order yet, for the leads `criterion` (over `Lead`) picks.
	`orders`: theirs (`orders_of`). An order typed by hand names no quotation, so nothing says which
	it covers: none of that lead's is expected."""
	Quotation = frappe.qb.DocType(QUOTATION)
	rows = (
		frappe.qb.from_(Quotation)
		.join(Lead)
		.on(Lead.name == Quotation[LEAD_LINK])
		.select(
			Quotation.name,
			Quotation.tbo_quote_family,
			Quotation[LEAD_LINK].as_("lead"),
			Quotation.base_grand_total,
			Quotation.tbo_quote_status,
		)
		.where(
			(Quotation.docstatus == 1)
			& (Quotation.tbo_is_latest == 1)
			& Quotation.tbo_quote_status.isin(EXPECTED_QUOTES)
			& criterion
		)
		.orderby(Quotation.creation)
	).run(as_dict=True)
	families, unnamed = ordered_families(orders)
	return {
		row.name: row
		for row in rows
		if row.lead not in unnamed and (row.tbo_quote_family or row.name) not in families
	}


def ordered_families(orders: dict) -> tuple[set, set]:
	"""(the quotations these orders were made from, as their family: any version of it; the leads
	with an order that names no quotation)."""
	if not orders:
		return set(), set()
	Item = frappe.qb.DocType("Sales Order Item")
	Quotation = frappe.qb.DocType(QUOTATION)
	rows = (
		frappe.qb.from_(Item)
		.join(Quotation)
		.on(Quotation.name == Item.prevdoc_docname)
		.select(Item.parent, Quotation.name, Quotation.tbo_quote_family)
		.distinct()
		.where(Item.parent.isin(list(orders)))
	).run(as_dict=True)
	named = {row.parent for row in rows}
	return (
		{row.tbo_quote_family or row.name for row in rows},
		{order.lead for name, order in orders.items() if name not in named},
	)


def invoice_lines(orders: list[str]) -> list:
	"""Each order's part of each submitted Sales Invoice made from it (returns left out): one row
	per invoice line, with its invoice's figures and `share`, the line's part of the invoice's net
	total."""
	if not orders:
		return []
	query, _invoice, Item = line_query()
	return with_shares(query.where(Item.sales_order.isin(list(orders))).run(as_dict=True))


def manual_lines(criterion, Lead) -> list:
	"""The lines with no Sales Order of the invoices made by hand for the leads `criterion` (over
	`Lead`) picks, as `invoice_lines`, each with its `lead`: an invoice to the lead's deal (`Sales
	Invoice.opportunity`) or to the customer made from the lead (`Customer.lead_name`, From Lead).
	A line made from an order is counted through its order, never here."""
	Deal = frappe.qb.DocType(DEAL)
	Customer = frappe.qb.DocType("Customer")
	found = {}
	for link in ("deal", "customer"):
		query, Invoice, Item = line_query()
		if link == "deal":
			query = (
				query.join(Deal)
				.on(Deal.name == Invoice.opportunity)
				.join(Lead)
				.on(Lead.name == Deal[LEAD_LINK])
			)
		else:
			query = (
				query.join(Customer)
				.on(Customer.name == Invoice.customer)
				.join(Lead)
				.on(Lead.name == Customer.lead_name)
			)
		for row in (
			query.select(Lead.name.as_("lead"))
			.where((IfNull(Item.sales_order, "") == "") & criterion)
			.run(as_dict=True)
		):
			found.setdefault(row.line, row)
	return with_shares(sorted(found.values(), key=lambda row: (getdate(row.posting_date), row.invoice)))


def line_lead(line, orders: dict) -> str:
	"""The lead an invoice line counts for: its own (`manual_lines`), else its order's."""
	return line.get("lead") or orders[line.sales_order].lead


def line_query():
	"""(query, Invoice, Item): the lines of submitted Sales Invoices, returns left out, with their
	invoice's figures, oldest invoice first."""
	Invoice = frappe.qb.DocType("Sales Invoice")
	Item = frappe.qb.DocType("Sales Invoice Item")
	query = (
		frappe.qb.from_(Item)
		.join(Invoice)
		.on(Invoice.name == Item.parent)
		.select(
			Item.name.as_("line"),
			Item.sales_order,
			Item.base_net_amount,
			Invoice.name.as_("invoice"),
			Invoice.posting_date,
			Invoice.due_date,
			Invoice.status,
			Invoice.base_net_total,
			Invoice.grand_total,
			Invoice.rounded_total,
			Invoice.outstanding_amount,
			Invoice.conversion_rate,
		)
		.where((Invoice.docstatus == 1) & (Invoice.is_return == 0))
		.orderby(Invoice.posting_date)
		.orderby(Invoice.name)
	)
	return query, Invoice, Item


def with_shares(rows: list) -> list:
	"""The rows with a total to share, each with `share`, its part of its invoice's net total."""
	lines = []
	for row in rows:
		if not (invoice_total(row) and flt(row.base_net_total)):
			continue
		row.share = flt(row.base_net_amount) / flt(row.base_net_total)
		lines.append(row)
	return lines


def invoice_total(row) -> float:
	"""The invoice's total to be paid, in the company currency."""
	return (flt(row.rounded_total) or flt(row.grand_total)) * (flt(row.conversion_rate) or 1)


def invoice_outstanding(row) -> float:
	"""What is still owed on the invoice, in the company currency."""
	return flt(row.outstanding_amount) * (flt(row.conversion_rate) or 1)


def invoice_payments(invoices: list[str]) -> dict:
	"""{invoice: [{entry, posting_date, mode, reference_no, amount (the invoice's currency),
	advance}]}, oldest first: submitted receipts naming the invoice, and advances pulled into it.
	ERPNext may move an advance's allocation onto the invoice, so each receipt counts once."""
	if not invoices:
		return {}
	Entry = frappe.qb.DocType("Payment Entry")
	Reference = frappe.qb.DocType("Payment Entry Reference")
	Advance = frappe.qb.DocType("Sales Invoice Advance")
	fields = (Entry.name.as_("entry"), Entry.posting_date, Entry.mode_of_payment, Entry.reference_no)
	direct = (
		frappe.qb.from_(Reference)
		.join(Entry)
		.on(Entry.name == Reference.parent)
		.select(*fields, Reference.reference_name.as_("invoice"), Reference.allocated_amount.as_("amount"))
		.where(
			(Reference.parenttype == "Payment Entry")
			& (Reference.reference_doctype == "Sales Invoice")
			& Reference.reference_name.isin(invoices)
			& (Entry.docstatus == 1)
			& (Entry.payment_type == "Receive")
		)
	).run(as_dict=True)
	advances = (
		frappe.qb.from_(Advance)
		.join(Entry)
		.on(Entry.name == Advance.reference_name)
		.select(*fields, Advance.parent.as_("invoice"), Advance.allocated_amount.as_("amount"))
		.where(
			(Advance.parenttype == "Sales Invoice")
			& Advance.parent.isin(invoices)
			& (Advance.reference_type == "Payment Entry")
			& (Advance.allocated_amount > 0)
			& (Entry.docstatus == 1)
		)
	).run(as_dict=True)
	found, seen = {}, set()
	for row, advance in [*((row, False) for row in direct), *((row, True) for row in advances)]:
		if (row.invoice, row.entry) in seen:
			continue
		seen.add((row.invoice, row.entry))
		found.setdefault(row.invoice, []).append(
			{
				"entry": row.entry,
				"posting_date": row.posting_date,
				"mode": row.mode_of_payment,
				"reference_no": row.reference_no,
				"amount": flt(row.amount),
				"advance": advance,
			}
		)
	for rows in found.values():
		rows.sort(key=lambda payment: getdate(payment["posting_date"]))
	return found


def received_on(orders: dict) -> dict:
	"""{order: received so far, company currency}: the larger of its advances and what its
	invoices have been paid (an invoice's paid share split over its orders by their lines)."""
	received = {name: flt(row.advance_paid) * (flt(row.conversion_rate) or 1) for name, row in orders.items()}
	billed = dict.fromkeys(orders, 0.0)
	for line in invoice_lines(list(orders)):
		billed[line.sales_order] += line.share * (invoice_total(line) - invoice_outstanding(line))
	return {name: max(received[name], billed[name]) for name in orders}


def received_by_hand(lines: list) -> dict:
	"""{lead: what its invoices made by hand (`manual_lines`) have been paid, company currency}."""
	received = {}
	for line in lines:
		paid = line.share * (invoice_total(line) - invoice_outstanding(line))
		received[line.lead] = received.get(line.lead, 0.0) + paid
	return received


def set_by_person(schedule) -> bool:
	"""A payment schedule someone set: a payment term on a row, or more than one row. ERPNext's
	own filler is one 100% row with no term."""
	return len(schedule) > 1 or any(row.payment_term for row in schedule)


def settle(splits: list[dict], received: float) -> None:
	"""Spread what was received over the splits in due order (undated last)."""
	left = flt(received)
	for row in sorted(splits, key=lambda row: (row["due_date"] or getdate("2999-12-31"), row["idx"])):
		paid = min(max(left, 0.0), row["amount"])
		row["received"] = flt(paid, 2)
		row["outstanding"] = flt(row["amount"] - paid, 2)
		left -= paid
