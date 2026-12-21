"""One lead's billing for the hub's lead page (docs/hub-leads-api.md §2.8.1): what was quoted,
ordered, invoiced and received, what is still owed, and the invoices.

An invoice belongs to the lead through its Sales Order (`Sales Invoice Item.sales_order`), the
order through the lead's deal or quotation, as the money figures (`money.orders_of`). An invoice
made by hand (its lines name no order) belongs to the lead when it is to the lead's deal (`Sales
Invoice.opportunity`) or to the customer made from the lead (`Customer.lead_name`, From Lead):
`money.manual_lines`. ERPNext keeps no link from an invoice to a quotation, so an invoice found
neither way isn't the lead's. Amounts are in the company currency; an invoice with lines of other
orders counts only the lead's lines. Each invoice carries its details for the hub's
invoice dialog: the lead's lines on it, its totals and the payments received against it.
"""

import frappe
from frappe.utils import flt, getdate, today

from tbo_smart.lead_pipeline.dashboard import company_currency
from tbo_smart.lead_pipeline.money import (
	invoice_lines,
	invoice_outstanding,
	invoice_total,
	manual_lines,
	orders_of,
	received_on,
)
from tbo_smart.sales.stages import quoted_amount


def lead_billing(lead: str) -> dict | None:
	"""{currency, quoted, ordered, invoiced, received, outstanding, overdue, to_invoice, orders,
	invoices}; None while the lead has no quotation, order or invoice."""
	Lead = frappe.qb.DocType("Lead")
	orders = orders_of(Lead.name == lead, Lead)
	quoted = quoted_amount(lead)
	by_hand = manual_lines(Lead.name == lead, Lead)
	lines = [*invoice_lines(list(orders)), *by_hand]
	if not (orders or quoted or lines):
		return None
	invoices = lead_invoices(lines)
	add_details(invoices, lines)
	ordered = flt(sum(flt(row.base_grand_total) for row in orders.values()), 2)
	invoiced = flt(sum(row["amount"] for row in invoices), 2)
	return {
		"currency": company_currency(),
		"quoted": quoted,
		"ordered": ordered,
		"invoiced": invoiced,
		# on the orders as the money figures; on a hand-made invoice, what it has been paid
		"received": flt(
			sum(received_on(orders).values())
			+ sum(line.share * (invoice_total(line) - invoice_outstanding(line)) for line in by_hand),
			2,
		),
		"outstanding": flt(sum(row["outstanding"] for row in invoices), 2),
		"overdue": flt(sum(row["outstanding"] for row in invoices if row["overdue"]), 2),
		# the order's value once there is one, else the quotation's
		"to_invoice": flt(max((ordered or quoted) - invoiced, 0), 2),
		"orders": sorted(orders),
		"invoices": invoices,
	}


def lead_invoices(lines: list) -> list[dict]:
	"""The invoices of these lines (`money.invoice_lines`, `money.manual_lines`), oldest first, each
	at its lines' part of it."""
	found = {}
	for line in lines:
		row = found.setdefault(
			line.invoice,
			{
				"name": line.invoice,
				"posting_date": line.posting_date,
				"due_date": line.due_date,
				"status": line.status,
				"amount": 0.0,
				"outstanding": 0.0,
				"url": frappe.utils.get_url_to_form("Sales Invoice", line.invoice),
			},
		)
		row["amount"] += line.share * invoice_total(line)
		row["outstanding"] += line.share * invoice_outstanding(line)
	now = getdate(today())
	for row in found.values():
		row["amount"] = flt(row["amount"], 2)
		row["outstanding"] = flt(row["outstanding"], 2)
		row["overdue"] = bool(row["outstanding"] > 0 and row["due_date"] and getdate(row["due_date"]) < now)
	return sorted(found.values(), key=lambda row: (getdate(row["posting_date"]), row["name"]))


def add_details(invoices: list[dict], lines: list) -> None:
	"""Each invoice's `customer`, `net_total`, `taxes` and `grand_total` (the whole invoice, company
	currency), `items` (the lead's lines on it) and `payments` (receipts against it, an advance
	pulled into it included, each once), in place."""
	names = [row["name"] for row in invoices]
	if not names:
		return
	heads = {
		row.name: row
		for row in frappe.get_all(
			"Sales Invoice",
			filters={"name": ("in", names)},
			fields=[
				"name",
				"customer_name",
				"base_net_total",
				"base_total_taxes_and_charges",
				"base_grand_total",
				"base_rounded_total",
				"conversion_rate",
			],
			limit_page_length=0,
		)
	}
	items = invoice_items([line.line for line in lines])
	payments = invoice_payments(names)
	for row in invoices:
		head = heads.get(row["name"]) or frappe._dict()
		rate = flt(head.conversion_rate) or 1
		row.update(
			{
				"customer": head.customer_name,
				"net_total": flt(head.base_net_total, 2),
				"taxes": flt(head.base_total_taxes_and_charges, 2),
				"grand_total": flt(flt(head.base_rounded_total) or head.base_grand_total, 2),
				"items": items.get(row["name"], []),
				# receipts are allocated in the invoice's currency
				"payments": [
					{**payment, "amount": flt(payment["amount"] * rate, 2)}
					for payment in payments.get(row["name"], [])
				],
			}
		)


def invoice_items(lines: list[str]) -> dict:
	"""{invoice: these lines of it (Sales Invoice Item names), in order}, net amounts in the
	company currency."""
	if not lines:
		return {}
	found = {}
	for row in frappe.get_all(
		"Sales Invoice Item",
		filters={"name": ("in", lines), "parenttype": "Sales Invoice"},
		fields=["parent", "item_code", "item_name", "qty", "uom", "base_net_rate", "base_net_amount"],
		order_by="idx asc",
		limit_page_length=0,
	):
		found.setdefault(row.parent, []).append(
			{
				"item_code": row.item_code,
				"item_name": row.item_name,
				"qty": flt(row.qty),
				"uom": row.uom,
				"rate": flt(row.base_net_rate, 2),
				"amount": flt(row.base_net_amount, 2),
			}
		)
	return found


def invoice_payments(invoices: list[str]) -> dict:
	"""{invoice: [{entry, posting_date, mode, reference_no, amount (the invoice's currency),
	advance}]}, oldest first: submitted receipts naming the invoice, and advances pulled into it.
	ERPNext may move an advance's allocation onto the invoice, so each receipt counts once."""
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
