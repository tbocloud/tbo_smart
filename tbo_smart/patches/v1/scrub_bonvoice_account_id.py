"""Bonvoice sends our API token as AccountID in every call log: drop it from the calls stored
before the webhook started leaving it out (docs/telephony-bonvoice.md §3)."""

import json

import frappe

from tbo_smart.telephony.bonvoice import DATA_SOURCE, without_secrets


def execute():
	Call = frappe.qb.DocType("TBO Call")
	rows = (
		frappe.qb.from_(Call).select(Call.name, Call.payload).where(Call.payload.like('%"AccountID"%'))
	).run(as_dict=True)
	for row in rows:
		try:
			payload = json.loads(row.payload)
		except ValueError:
			continue
		if not isinstance(payload, dict) or str(payload.get("DataSource") or "").lower() != DATA_SOURCE:
			continue
		frappe.db.set_value(
			"TBO Call", row.name, "payload", json.dumps(without_secrets(payload)), update_modified=False
		)
