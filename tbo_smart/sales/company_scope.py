"""The one company a hub call answers for (docs/hub-leads-api.md §1, "One company").

The hub works in one company at a time and names its ERP Company as `erp_company` on its lead
and report calls. Every company's leads are on this one site, and a lead with no `company`
passes a User Permission on Company, so without this a person sees every company's leads.

`hub_leads.acting_as` reads the argument from the request (the methods don't list it, so it
reaches every one of them), refuses a company the acting user may not read, and keeps it for
the call. While it is kept, the lead and deal permission rules (sales/permissions.py) and the
overview figures (lead_pipeline/dashboard.py) keep to that company, and a new lead gets it.

`lead_company` picks the company of a new lead when no call names one (the hub's "All
companies", the Lead Bank): never a group company. ERPNext refuses a lead in one, and left to
ERPNext a lead gets the site's default company, which on a group of companies is the group.
"""

from contextlib import contextmanager

import frappe
from frappe import _

from tbo_smart.finance import get_default_company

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


def lead_company(owner: str | None = None, country: str | None = None) -> str | None:
	"""The company a new lead is booked to, never a group company: the one this call keeps to;
	else, with `country`, a company in that country (the default sales company when it is one of
	several there); else `owner`'s one company (their User Permissions on Company); else the
	default sales company unless it is a group. None when none of these gives one."""
	if company := current():
		return company
	default = get_default_company()
	if country:
		in_country = frappe.get_all("Company", filters={"country": country, "is_group": 0}, pluck="name")
		if default in in_country:
			return default
		if len(in_country) == 1:
			return in_country[0]
	if owner and (company := owner_company(owner)):
		return company
	if default and not frappe.db.get_value("Company", default, "is_group"):
		return default
	return None


def owner_company(user: str) -> str | None:
	"""The one company `user`'s User Permissions on Company allow (for every doctype, or for
	Lead), or None when they allow none or several. The hub gives each company member one."""
	companies = {
		row.for_value
		for row in frappe.get_all(
			"User Permission",
			filters={"user": user, "allow": "Company"},
			fields=["for_value", "apply_to_all_doctypes", "applicable_for"],
		)
		if row.apply_to_all_doctypes or row.applicable_for == "Lead"
	}
	return next(iter(companies)) if len(companies) == 1 else None
