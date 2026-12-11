"""One lead per company per department; other people there are its contacts
(docs/lead-departments.md §12).

Two leads are the same company when they have the same company name and department and the
same address (city and pincode) or the same website (duplicates.company_leads). However a lead
comes in, a second lead of a company is never made:

- a person creating it (the hub, the app, the desk) is refused with the lead it would repeat;
  the hub offers to add the person to that lead as a contact instead (`add_contact`);
- an enquiry nobody is there to ask about (the website form, Meta lead ads) adds the person to
  that lead as a contact by itself (`absorb`), and a Data Import row does too
  (`refuse_second_company_lead`);
- a lead given a department (or a company name) that another lead of the company already has
  there is refused, whether in the pool, on the desk or handed over.

A lead without a department isn't checked until it gets one. The open lead comes first, then a
Lost or Won one, newest first. A contact is a row of the Lead's `tbo_contacts` table (TBO Lead
Contact); their mobile also becomes one of the lead's numbers, its owner is told, and the
timeline says who added whom.
"""

import frappe
from frappe import _
from frappe.utils import get_fullname, now_datetime, validate_email_address

from tbo_smart.sales import duplicates, numbers
from tbo_smart.sales.activities import add_note
from tbo_smart.smart_leads.notify import notify

CONTACT = "TBO Lead Contact"
FIELD = "tbo_contacts"
MAX_TEXT = 140
# the Lead fields that place a company, by the key the matching takes
COMPANY_FIELDS = {
	"company": "company_name",
	"department": "tbo_department",
	"city": "city",
	"pincode": "tbo_pincode",
	"website": "website",
}


class CompanyLeadExists(frappe.DuplicateEntryError):
	"""A second lead of a company in a department."""


def contacts_of(lead: str) -> list[dict]:
	"""[{name, contact_name, designation, email_id, mobile_no, added_by, added_by_name,
	added_on}] of the lead, oldest first."""
	rows = frappe.get_all(
		CONTACT,
		filters={"parenttype": "Lead", "parentfield": FIELD, "parent": lead},
		fields=["name", "contact_name", "designation", "email_id", "mobile_no", "added_by", "added_on"],
		order_by="idx asc",
	)
	for row in rows:
		row.added_by_name = get_fullname(row.added_by) if row.added_by else None
	return rows


def company_lead(values, exclude: str | None = None) -> dict | None:
	"""The lead of the company `values` (a Lead or a dict of Lead fields) is, in its department."""
	found = duplicates.company_leads(
		*(values.get(field) for field in COMPANY_FIELDS.values()), exclude=exclude
	)
	return found[0] if found else None


def person_of(values) -> frappe._dict:
	"""The person a Lead (or a dict of Lead fields) is about, as a contact."""
	name = values.get("lead_name") or " ".join(
		part for part in (values.get("first_name"), values.get("last_name")) if part
	)
	return frappe._dict(
		contact_name=name or None,
		designation=values.get("job_title") or None,
		email_id=values.get("email_id") or None,
		mobile_no=values.get("mobile_no") or values.get("phone") or None,
	)


def company_lead_message(match: dict, person: str | None = None) -> str:
	owner = match.get("owner_name") or match.get("lead_owner") or _("no owner")
	text = _("{0} already has lead {1} in {2} (owner: {3}).").format(
		match.get("company_name"), match["name"], match.get("tbo_department"), owner
	)
	if person:
		text += " " + _("Add {0} to it as a contact instead.").format(person)
	return text


def clean(value: str | None, label: str) -> str | None:
	text = " ".join((value or "").split())
	if len(text) > MAX_TEXT:
		frappe.throw(_("Keep the {0} under {1} characters.").format(label, MAX_TEXT))
	return text or None


def add_contact(
	lead: str,
	contact_name: str | None,
	designation: str | None = None,
	email_id: str | None = None,
	mobile_no: str | None = None,
	check_permission: bool = True,
) -> dict:
	"""Add a person to `lead` as a contact. {lead, contacts, can_read}: `can_read` says whether
	the session user may open the lead (a lead of another department they may not). Anyone who
	may create leads may add one, to a lead of any owner; `check_permission` False for an
	enquiry that comes in by itself."""
	if check_permission and not frappe.has_permission("Lead", "create"):
		frappe.throw(_("You may not add leads or contacts."), frappe.PermissionError)
	contact_name = clean(contact_name, _("name"))
	designation = clean(designation, _("designation"))
	email_id = clean(email_id, _("email"))
	mobile_no = clean(mobile_no, _("mobile"))
	if not contact_name:
		frappe.throw(_("Give the contact's name."))
	if not (email_id or mobile_no):
		frappe.throw(_("Give the contact's email or mobile."))
	if email_id:
		validate_email_address(email_id, throw=True)

	doc = frappe.get_doc("Lead", lead)
	email_key = (email_id or "").lower()
	phone_key = duplicates.phone_key(mobile_no)
	own_phones = {duplicates.phone_key(doc.get(field)) for field, _label in numbers.LEGACY_FIELDS}
	own_phones |= {duplicates.phone_key(row.digits) for row in numbers.table(doc)}
	if (email_key and email_key == (doc.email_id or "").lower()) or (phone_key and phone_key in own_phones):
		frappe.throw(_("{0} is already on this lead.").format(contact_name))
	for row in doc.get(FIELD) or []:
		if (email_key and (row.email_id or "").lower() == email_key) or (
			phone_key and duplicates.phone_key(row.mobile_no) == phone_key
		):
			frappe.throw(_("{0} is already a contact of this lead.").format(row.contact_name))
	# their email or number on another lead: that is where they are already
	match = duplicates.blocking(duplicates.find_duplicates(email_id, mobile_no, None, exclude=lead))
	if match:
		frappe.throw(duplicates.duplicate_message(match), frappe.DuplicateEntryError)

	doc.append(
		FIELD,
		{
			"contact_name": contact_name,
			"designation": designation,
			"email_id": email_id,
			"mobile_no": mobile_no,
			"added_by": frappe.session.user,
			"added_on": now_datetime(),
		},
	)
	if mobile_no:
		# the lead's own numbers become rows first, so its main number stays the main one
		for field, label in numbers.LEGACY_FIELDS:
			own = numbers.normalise_phone(doc.get(field))
			if own and not numbers.row_with(doc, own):
				numbers.add_row(doc, doc.get(field), label=label, quiet=True)
		numbers.add_row(doc, mobile_no, "Mobile", contact_name, designation, source="Manual")
	# anyone who may add leads may add a contact to the company's lead, whoever owns it
	doc.flags.ignore_permissions = True
	doc.save()

	who = contact_name + (f" ({designation})" if designation else "")
	add_note("Lead", lead, _("{0} added {1} as a contact.").format(get_fullname(frappe.session.user), who))
	if doc.lead_owner and doc.lead_owner != frappe.session.user:
		notify(
			[doc.lead_owner],
			_("{0} added {1} as a contact to your lead {2}").format(
				get_fullname(frappe.session.user), who, doc.company_name or doc.lead_name or lead
			),
			"Lead",
			lead,
		)
	return {
		"lead": lead,
		"contacts": contacts_of(lead),
		"can_read": bool(frappe.has_permission("Lead", "read", lead)),
	}


def absorb(values, note: str | None = None) -> str | None:
	"""For an enquiry nobody is there to ask about: when the company of `values` (Lead fields)
	has a lead in its department, add the person to it as a contact (or, when they can't be, keep
	`note` only) and return that lead; else None, and the caller makes the lead."""
	match = company_lead(values)
	if not match:
		return None
	person = person_of(values)
	try:
		add_contact(match["name"], **person, check_permission=False)
	except (frappe.ValidationError, frappe.DuplicateEntryError):
		# already on it, or no way to reach them: the enquiry is still noted and the owner told
		notify(
			[match["lead_owner"]],
			_("{0} enquired again about {1}").format(
				person.contact_name or _("Someone"), match["company_name"] or match["name"]
			),
			"Lead",
			match["name"],
		)
	if note:
		add_note("Lead", match["name"], note)
	return match["name"]


def skip_check(doc) -> bool:
	return bool(
		frappe.flags.get("tbo_cutover")
		or frappe.flags.in_install
		or frappe.flags.in_migrate
		or frappe.flags.in_patch
		or doc.flags.get("merging")
		or doc.flags.get("skip_company_check")
	)


def refuse_second_company_lead(doc, method=None) -> None:
	"""doc_events: Lead validate. A new lead of a company that already has a lead in its
	department is refused (CompanyLeadExists, naming that lead); so is giving a lead a department
	or company name another lead of the company has there. A Data Import row adds its person to
	the company's lead as a contact instead, and the row is reported as not imported, with that
	lead's name."""
	if skip_check(doc) or not (doc.get("tbo_department") and doc.get("company_name")):
		return
	if not doc.is_new():
		before = doc.get_doc_before_save()
		if before and all(
			before.get(field) == doc.get(field) for field in ("tbo_department", "company_name")
		):
			return
	match = company_lead(doc, exclude=None if doc.is_new() else doc.name)
	if not match:
		return
	person = person_of(doc)
	if doc.is_new() and frappe.flags.in_import:
		# the import rolls the row back: the contact is added after that, and saved with the log
		frappe.db.after_rollback.add(lambda: add_after_import(match["name"], person))
		frappe.throw(
			_("Not imported as a new lead: {0} is added as a contact to {1}.").format(
				person.contact_name or _("the person"), match["name"]
			),
			CompanyLeadExists,
		)
	frappe.response["company_lead"] = match
	frappe.throw(
		company_lead_message(match, person.contact_name if doc.is_new() else None), CompanyLeadExists
	)


def add_after_import(lead: str, person: frappe._dict) -> None:
	try:
		add_contact(lead, **person, check_permission=False)
	except Exception:
		frappe.log_error(title=f"TBO lead contacts: import row not added to {lead}")
