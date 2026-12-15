import frappe
from frappe.core.doctype.report.report import Report

from tbo_smart.sales import lead_details


class TBOReport(Report):
	"""Frappe's Report, except that ERPNext's Lead Details runs TBO Smart's version of it.

	Lead Details is ERPNext core code, so its columns are extended here instead of being edited
	there; every other report runs as Frappe runs it."""

	def execute_module(self, filters):
		if self.name == "Lead Details":
			return lead_details.execute(frappe._dict(filters))
		return super().execute_module(filters)
