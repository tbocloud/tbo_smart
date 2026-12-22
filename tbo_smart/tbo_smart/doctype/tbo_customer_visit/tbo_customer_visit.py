# Copyright (c) 2026, sammish and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class TBOCustomerVisit(Document):
	# Created and closed only through tbo_smart.api.mobile.visits; read-only on the desk.
	pass
