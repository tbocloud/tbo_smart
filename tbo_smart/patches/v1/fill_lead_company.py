"""Give every lead without a `company` one (docs/hub-leads-api.md §1, "One company").

From v1.47 a hub call kept to one company shows only that company's leads, so a lead with no
company would show in none. Each such lead gets its owner's company: the one Company their User
Permissions allow (the hub gives each member of a company one). A lead whose owner has no such
permission, or several, gets the default sales company (`finance.get_default_company`), unless
it is a group company: ERPNext refuses a lead in one, so such a lead is left without a company.

The owner is `lead_owner`, else whoever created the lead. Leads are updated in place, their
`modified` left as it was, so lists keep their order and the hub's lead mirror sees no change.
Safe to run again: only leads still without a company are touched.
"""

import frappe
from frappe.query_builder.functions import Coalesce, NullIf

from tbo_smart.finance import get_default_company


def execute():
	Lead = frappe.qb.DocType("Lead")
	owner = Coalesce(NullIf(Lead.lead_owner, ""), Lead.owner)
	without = Coalesce(Lead.company, "") == ""
	owners = (frappe.qb.from_(Lead).select(owner).distinct().where(without)).run(pluck=True)
	for user, company in owner_companies(owners).items():
		frappe.qb.update(Lead).set(Lead.company, company).where(without & (owner == user)).run()
	default = get_default_company()
	if default and not frappe.db.get_value("Company", default, "is_group"):
		frappe.qb.update(Lead).set(Lead.company, default).where(without).run()


def owner_companies(users: list[str]) -> dict[str, str]:
	"""{user: company} for the users whose User Permissions on Company allow exactly one company
	(for every doctype, or for Lead)."""
	if not users:
		return {}
	Permission = frappe.qb.DocType("User Permission")
	rows = (
		frappe.qb.from_(Permission)
		.select(Permission.user, Permission.for_value)
		.distinct()
		.where(
			(Permission.allow == "Company")
			& Permission.user.isin(users)
			& ((Permission.apply_to_all_doctypes == 1) | (Permission.applicable_for == "Lead"))
		)
	).run()
	companies: dict[str, set] = {}
	for user, company in rows:
		companies.setdefault(user, set()).add(company)
	return {user: next(iter(found)) for user, found in companies.items() if len(found) == 1}
