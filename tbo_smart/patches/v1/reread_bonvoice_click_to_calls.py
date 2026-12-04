"""Click-to-calls Bonvoice reported before `bonvoice.parse_report` read its numbers and the
telecaller's status the way Bonvoice sends them (docs/telephony-bonvoice.md §1.1): the lead's
number, the result and the call Event's subject again from the stored report."""

import json

import frappe

from tbo_smart.telephony import OUTGOING, bonvoice
from tbo_smart.telephony.calls import DOCTYPE, agent_number_tails, call_subject


def execute():
	agents = agent_number_tails()
	names = frappe.get_all(
		DOCTYPE,
		filters={"direction": OUTGOING, "payload": ("like", '%"DataSource": "Bonvoice"%')},
		pluck="name",
	)
	for name in names:
		doc = frappe.get_doc(DOCTYPE, name)
		try:
			call = bonvoice.parse_report(json.loads(doc.payload or "{}"), agents)
		except ValueError:
			continue
		if not call:
			continue
		values = {
			"customer_number": call["customer_number"] or doc.customer_number,
			"provider_status": call["provider_status"],
			"status": call["status"],
		}
		frappe.db.set_value(DOCTYPE, name, values, update_modified=False)
		if doc.event:
			doc.update(values)
			frappe.db.set_value("Event", doc.event, "subject", call_subject(doc), update_modified=False)
