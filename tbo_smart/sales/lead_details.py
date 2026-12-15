"""ERPNext's Lead Details report with the lead's Organization Name after Lead Name."""

import frappe
from erpnext.crm.report.lead_details.lead_details import execute as erpnext_lead_details
from frappe import _


def execute(filters=None):
	columns, data = erpnext_lead_details(filters)
	# an ERPNext update that adds the column itself must not get it twice
	if any(column.get("fieldname") == "company_name" for column in columns):
		return columns, data
	add_organization_column(columns)
	add_organization_names(data)
	return columns, data


def add_organization_column(columns: list[dict]) -> None:
	fieldnames = [column.get("fieldname") for column in columns]
	position = fieldnames.index("lead_name") + 1 if "lead_name" in fieldnames else len(columns)
	columns.insert(
		position,
		{"label": _("Organization Name"), "fieldname": "company_name", "fieldtype": "Data", "width": 160},
	)


def add_organization_names(data: list[dict]) -> None:
	names = list({row["name"] for row in data})
	if not names:
		return
	lead = frappe.qb.DocType("Lead")
	organizations = dict(
		frappe.qb.from_(lead).select(lead.name, lead.company_name).where(lead.name.isin(names)).run()
	)
	for row in data:
		row["company_name"] = organizations.get(row["name"])
