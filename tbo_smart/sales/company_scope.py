"""The one company a hub call answers for (docs/hub-leads-api.md §1, "One company").

The hub works in one company at a time and names its ERP Company as `erp_company` on its lead
and report calls. Every company's leads are on this one site, and a lead with no `company`
passes a User Permission on Company, so without this a person sees every company's leads.

`hub_leads.acting_as` reads the argument from the request (the methods don't list it, so it
reaches every one of them), refuses a company the acting user may not read, and keeps it for
the call. While it is kept, the lead and deal permission rules (sales/permissions.py) and the
overview figures (lead_pipeline/dashboard.py) keep to that company, and a new lead gets it.
"""

from contextlib import contextmanager

import frappe
from frappe import _

ARGUMENT = "erp_company"
LOCAL_KEY = "tbo_hub_company"


def requested() -> str | None:
	"""The company the request names, or None (the hub's "All companies")."""
	return (frappe.form_dict.get(ARGUMENT) or "").strip() or None


def current() -> str | None:
	"""The company this call keeps to, or None for every company the user may see."""
	return getattr(frappe.local, LOCAL_KEY, None)


@contextmanager
def keep_to(company: str | None, user: str):
	"""Keep the block to `company`, which `user` must be allowed to read (403 otherwise)."""
	if not company:
		yield None
		return
	if not frappe.db.exists("Company", company):
		frappe.throw(_("{0} is not a company here.").format(company), frappe.DoesNotExistError)
	if not frappe.has_permission("Company", "read", doc=company, user=user):
		frappe.throw(_("{0} may not work in {1}.").format(user, company), frappe.PermissionError)
	before = current()
	setattr(frappe.local, LOCAL_KEY, company)
	try:
		yield company
	finally:
		# a nested acting_as leaves the outer call kept to its company
		setattr(frappe.local, LOCAL_KEY, before)
