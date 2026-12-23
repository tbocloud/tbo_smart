# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

"""Active employees and their required documents (Aadhaar, education): who hasn't uploaded,
whose file waits for HR, was verified or was rejected. Only the companies the user approves
for, as in the app's approvals."""

import frappe
from frappe import _

from tbo_smart.api.mobile.documents import DOCUMENT, REQUIRED
from tbo_smart.api.mobile.manager import approver_companies


def execute(filters=None):
	filters = frappe._dict(filters or {})
	columns = [
		{
			"fieldname": "employee",
			"label": _("Employee"),
			"fieldtype": "Link",
			"options": "Employee",
			"width": 140,
		},
		{"fieldname": "employee_name", "label": _("Name"), "fieldtype": "Data", "width": 180},
		{
			"fieldname": "company",
			"label": _("Company"),
			"fieldtype": "Link",
			"options": "Company",
			"width": 180,
		},
		*(
			{"fieldname": kind.lower(), "label": _(kind), "fieldtype": "Data", "width": 120}
			for kind in REQUIRED
		),
		{"fieldname": "experience", "label": _("Experience"), "fieldtype": "Data", "width": 120},
	]
	employee_filters = {"status": "Active"}
	companies = approver_companies()
	if companies is not None:
		employee_filters["company"] = ("in", list(companies) or [""])
	if filters.company:
		if companies is not None and filters.company not in companies:
			return columns, []
		employee_filters["company"] = filters.company
	employees = frappe.get_all(
		"Employee",
		filters=employee_filters,
		fields=["name", "employee_name", "company"],
		order_by="employee_name asc",
	)
	documents = frappe.get_all(
		DOCUMENT,
		filters={"employee": ("in", [e.name for e in employees] or [""])},
		fields=["employee", "document_type", "status"],
	)
	by_employee: dict[str, dict[str, list[str]]] = {}
	for row in documents:
		by_employee.setdefault(row.employee, {}).setdefault(row.document_type, []).append(row.status)

	def state(statuses: list[str] | None) -> str:
		if not statuses:
			return _("Missing")
		for status in ("Rejected", "Pending"):
			if status in statuses:
				return _(status)
		return _("Verified")

	show = filters.show or "Missing"
	data = []
	for employee in employees:
		mine = by_employee.get(employee.name, {})
		row = {
			"employee": employee.name,
			"employee_name": employee.employee_name,
			"company": employee.company,
			**{kind.lower(): state(mine.get(kind)) for kind in REQUIRED},
			"experience": state(mine.get("Experience")) if mine.get("Experience") else "",
		}
		required = [row[kind.lower()] for kind in REQUIRED]
		if show == "Missing" and _("Missing") not in required:
			continue
		if show == "Rejected" and _("Rejected") not in required:
			continue
		data.append(row)
	return columns, data
