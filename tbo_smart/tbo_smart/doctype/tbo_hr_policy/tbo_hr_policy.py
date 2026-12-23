# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, getdate, nowdate, strip_html

from tbo_smart.hr_policy import queue_notify, refresh_counts


class TBOHRPolicy(Document):
	def validate(self):
		if self.amended_from:
			# a new version: everyone acknowledges it again
			self.version = cint(frappe.db.get_value(self.doctype, self.amended_from, "version")) + 1
		elif not cint(self.version):
			self.version = 1
		if cint(self.reminder_after_days) < 0:
			frappe.throw(_("Reminder days can't be negative."))
		if not strip_html(self.policy or "").strip() and not self.attachment:
			frappe.throw(_("Write the policy text or attach the policy."))

	def on_submit(self):
		refresh_counts(self.name)
		if getdate(self.posting_date) <= getdate(nowdate()):
			queue_notify(self.name)
		# a later posting date: tbo_smart.hr_policy.run_policy_notifications sends it that day
