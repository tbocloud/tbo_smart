"""One lead's billing for the hub's lead page (docs/hub-leads-api.md §2.8.1): what was quoted,
ordered, invoiced and received, what is still owed, and the invoices.

An invoice belongs to the lead through its Sales Order (`Sales Invoice Item.sales_order`), the
order through the lead's deal or quotation, as the money figures (`money.orders_of`). ERPNext
keeps no link from an invoice to a quotation, so an invoice not made from one of the lead's
orders isn't the lead's. Amounts are in the company currency; an invoice made from several
orders counts only the lines of the lead's.
"""

import frappe
from frappe.utils import flt, getdate, today

from tbo_smart.lead_pipeline.dashboard import company_currency
from tbo_smart.lead_pipeline.money import (
	invoice_lines,
	invoice_outstanding,
	invoice_total,
	orders_of,
	received_on,
)
from tbo_smart.sales.stages import quoted_amount


def lead_billing(lead: str) -> dict | None:
	"""{currency, quoted, ordered, invoiced, received, outstanding, overdue, to_invoice, orders,
	invoices}; None while the lead has neither a quotation nor an order."""
	Lead = frappe.qb.DocType("Lead")
	orders = orders_of(Lead.name == lead, Lead)
	quoted = quoted_amount(lead)
	if not (orders or quoted):
		return None
	invoices = lead_invoices(list(orders))
	ordered = flt(sum(flt(row.base_grand_total) for row in orders.values()), 2)
	invoiced = flt(sum(row["amount"] for row in invoices), 2)
	return {
		"currency": company_currency(),
		"quoted": quoted,
		"ordered": ordered,
		"invoiced": invoiced,
		"received": flt(sum(received_on(orders).values()), 2),
		"outstanding": flt(sum(row["outstanding"] for row in invoices), 2),
		"overdue": flt(sum(row["outstanding"] for row in invoices if row["overdue"]), 2),
		# the order's value once there is one, else the quotation's
		"to_invoice": flt(max((ordered or quoted) - invoiced, 0), 2),
		"orders": sorted(orders),
		"invoices": invoices,
	}


def lead_invoices(orders: list[str]) -> list[dict]:
	"""The invoices made from these orders, oldest first, each at the orders' part of it."""
	found = {}
	for line in invoice_lines(orders):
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
	return list(found.values())
