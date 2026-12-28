# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import getdate

# what the person fills in, each named as the Employee's own field
PERSONAL_FIELDS = (
	"first_name",
	"middle_name",
	"last_name",
	"gender",
	"date_of_birth",
	"marital_status",
	"blood_group",
	"cell_number",
	"current_address",
	"permanent_address",
	"person_to_be_contacted",
	"relation",
	"emergency_phone_number",
	"bank_name",
	"bank_ac_no",
	"ifsc_code",
	"pan_number",
)


class TBOJoiningDetails(Document):
	# Filled by the person through the hub (tbo_smart.api.hub_hr.save_joining_details).
	def validate(self):
		self.check_date_of_birth()

	def check_date_of_birth(self):
		if getdate(self.date_of_birth) >= getdate():
			frappe.throw(_("Date of birth must be in the past."))

	def fill_employee(self, employee):
		"""Put what was filled in on a new `employee`. The IFSC code and PAN are fields only
		where HRMS's India setup added them."""
		for fieldname in PERSONAL_FIELDS:
			if self.get(fieldname) and employee.meta.has_field(fieldname):
				employee.set(fieldname, self.get(fieldname))
		if self.bank_ac_no:
			employee.salary_mode = "Bank"


def delete_with_offer(offer, method=None):
	"""Job Offer on_trash: HRMS may give the number to the next offer, someone else's.
	Whoever may delete the offer may: on HRMS 15 that is HR User, who can't delete these alone."""
	frappe.delete_doc("TBO Joining Details", offer.name, ignore_permissions=True)
