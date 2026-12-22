# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document


class TBOHRPolicyAcknowledgement(Document):
	def validate(self):
		if frappe.db.exists(
			self.doctype, {"policy": self.policy, "employee": self.employee, "name": ("!=", self.name)}
		):
			frappe.throw(
				_("{0} has already acknowledged this policy.").format(self.employee),
				frappe.DuplicateEntryError,
			)
