"""The lead's ERPNext Customer, made by a person from the lead (docs/hub-leads-api.md §2.41).

Once the proposal has gone to the client and the lead is in Proposal Sent, anyone who may write
the lead can make its Customer, before the lead is won. ERPNext's own Lead → Customer mapper makes
it, so it carries the lead (`Customer.lead_name`, From Lead) and the Sales Order later uses it
instead of making another. The lead carries the Customer too (`Lead.customer`, From Customer).

A repeat client already has a Customer. It is linked, never made twice, and only on the lead: its
`lead_name` stays, because the invoices made by hand to a lead's own Customer count as that
lead's (`money.manual_lines`), and this one's are older deals'.
"""

import frappe
from frappe import _
from frappe.utils import get_url_to_form

from tbo_smart.lead_pipeline.document_steps import proposal_sent
from tbo_smart.lead_pipeline.statuses import PROPOSAL_SENT
from tbo_smart.sales import LEAD
from tbo_smart.sales.activities import add_note

CUSTOMER = "Customer"
FIELDS = (
	"name",
	"customer_name",
	"customer_type",
	"customer_group",
	"territory",
	"email_id",
	"mobile_no",
	"creation",
)


def customer_of_lead(lead: str) -> str | None:
	"""The lead's Customer, else the one ERPNext made from it with a Sales Order."""
	return frappe.db.get_value(LEAD, lead, "customer") or frappe.db.get_value(
		CUSTOMER, {"lead_name": lead}, "name"
	)


def details(customer: str | None) -> dict | None:
	"""What the lead page shows of a Customer, with its desk form's `url`."""
	row = frappe.db.get_value(CUSTOMER, customer, FIELDS, as_dict=True) if customer else None
	if row:
		row.url = get_url_to_form(CUSTOMER, row.name)
	return row


def already() -> str:
	return _("This lead already has a customer.")


def refusal(lead: str) -> str | None:
	"""Why the lead's Customer can't be made now, or None."""
	if customer_of_lead(lead):
		return already()
	if frappe.db.get_value(LEAD, lead, "tbo_stage") != PROPOSAL_SENT or not proposal_sent(lead):
		return _("A customer is created once the proposal is attached and the lead is in {0}.").format(
			_(PROPOSAL_SENT)
		)
	return None


def create(name: str, link_existing: bool = False) -> dict | None:
	"""Make the lead's Customer as the session user, who must be able to write the lead. When an
	enabled Customer already has the client's name nothing is written and it is returned, for the
	person to confirm; `link_existing` then links the lead to it. None once the lead has one."""
	lead = frappe.get_doc(LEAD, name)
	lead.check_permission("write")
	# two people pressing at once: the second waits here, and a locking read sees what the first
	# one saved, which this transaction's other reads may not
	linked = frappe.db.get_value(LEAD, name, "customer", for_update=True)
	why = already() if linked else refusal(name)
	if why:
		frappe.throw(why)
	client = lead.company_name or lead.lead_name
	existing = frappe.db.get_value(CUSTOMER, {"customer_name": client, "disabled": 0}, "name")
	if existing and not link_existing:
		return details(existing)
	customer = existing or make_customer(name)
	frappe.db.set_value(LEAD, name, "customer", customer)
	note = _("Linked to customer {0}.") if existing else _("Customer {0} created.")
	add_note(LEAD, name, note.format(customer))
	return None


def make_customer(lead: str) -> str:
	from erpnext.crm.doctype.lead.lead import _make_customer

	customer = _make_customer(lead, ignore_permissions=True)
	# who may was checked on the lead; a sales role needn't hold create on Customer
	customer.insert(ignore_permissions=True)
	return customer.name
