"""One lead per company per department; other people there are its contacts
(tbo_smart/sales/contacts.py): how the company's lead is found, the second lead refused, and the
person added to the lead as a contact instead."""

import frappe
from frappe.tests.utils import FrappeTestCase

from tbo_smart.api import hub_leads as hub
from tbo_smart.lead_pipeline.statuses import CLOSED_WON
from tbo_smart.sales import contacts, duplicates
from tbo_smart.test_utils import (
	delete_lead_departments,
	delete_sales_records,
	disable_sales_hierarchy,
	make_lead,
	make_lead_department,
	make_user,
)

OWNER = "contacts.owner@tbosmart.test"
OTHER = "contacts.other@tbosmart.test"
PEOPLE = (OWNER, OTHER)
SALES = "TBO Test Contacts Sales"
DIGITAL = "TBO Test Contacts Digital"
COMPANY = "Acme Contacts Traders"
SITE = "https://www.acme-contacts.in/about"


class TestLeadContacts(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		for user in PEOPLE:
			make_user(user, ["Sales User"])

	def setUp(self):
		frappe.set_user("Administrator")
		delete_sales_records(PEOPLE)
		delete_lead_departments((SALES, DIGITAL))
		disable_sales_hierarchy(PEOPLE)
		make_lead_department(SALES, members=[OWNER, OTHER])
		make_lead_department(DIGITAL, "Content / Digital Marketing", members=[OTHER])
		self.lead = self.company_lead(OWNER, "Asha", email_id="asha@acme-contacts.in", mobile_no="9447000101")

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.delete("Notification Log", {"subject": ("like", "%as a contact%")})
		delete_sales_records(PEOPLE)
		delete_lead_departments((SALES, DIGITAL))

	def company_lead(self, owner, name, department=SALES, **fields):
		return make_lead(
			owner,
			name,
			company_name=COMPANY,
			website=SITE,
			city="Kochi",
			tbo_pincode="682 016",
			tbo_department=department,
			**fields,
		)

	def find(self, department=SALES, **params):
		return hub.find_company_leads(COMPANY.upper(), department, acting_user=OTHER, **params)

	def told(self, user):
		return frappe.db.exists(
			"Notification Log",
			{"for_user": user, "document_name": self.lead, "subject": ("like", "%as a contact%")},
		)

	def add(self, **values):
		return hub.add_lead_contact(
			self.lead, **{"contact_name": "Ravi", "designation": "Accounts head", **values}, acting_user=OTHER
		)

	# ---------- the same company ----------

	def test_the_same_name_department_and_address_or_website(self):
		by_address = self.find(city=" kochi ", pincode="682016")
		self.assertEqual([row["name"] for row in by_address], [self.lead])
		self.assertEqual(by_address[0]["matched_on"], ["company", "address"])
		by_site = self.find(website="acme-contacts.in")
		self.assertEqual(by_site[0]["matched_on"], ["company", "website"])
		both = self.find(city="Kochi", pincode="682016", website="http://ACME-contacts.in/")
		self.assertEqual(both[0]["matched_on"], ["company", "address", "website"])

	def test_a_name_alone_half_an_address_or_another_department_is_not(self):
		self.assertEqual(self.find(), [])
		self.assertEqual(self.find(city="Kochi"), [])
		self.assertEqual(self.find(city="Kochi", pincode="682017", website="acme-other.in"), [])
		self.assertEqual(self.find(DIGITAL, website="acme-contacts.in"), [])
		self.assertEqual(self.find(website="acme-contacts.in", exclude=self.lead), [])
		self.assertEqual(hub.find_company_leads(COMPANY, None, website=SITE, acting_user=OTHER), [])

	def test_the_open_lead_comes_before_a_newer_won_one(self):
		won = self.company_lead(OWNER, "Won Again", tbo_stage=CLOSED_WON, tbo_won_amount=1000)
		self.assertEqual([row["name"] for row in self.find(website=SITE)], [self.lead, won])
		self.assertEqual(self.find(website=SITE, exclude=self.lead)[0]["name"], won)

	def test_the_website_key(self):
		self.assertEqual(duplicates.website_key("HTTPS://www.Acme.in:443/x?y=1"), "acme.in")
		self.assertEqual(duplicates.website_key(" acme.in/ "), "acme.in")
		self.assertIsNone(duplicates.website_key("  "))

	# ---------- no second lead ----------

	def test_a_second_lead_of_the_company_is_refused(self):
		with self.assertRaises(contacts.CompanyLeadExists) as caught:
			hub.create_lead(
				{
					"first_name": "Ravi",
					"company_name": COMPANY,
					"department": SALES,
					"website": "acme-contacts.in",
				},
				acting_user=OWNER,
			)
		self.assertIn(self.lead, str(caught.exception))

	def test_another_department_has_its_own_lead(self):
		created = hub.create_lead(
			{"first_name": "Ravi", "company_name": COMPANY, "department": DIGITAL, "website": SITE},
			acting_user=OTHER,
		)
		self.assertNotEqual(created["lead"]["name"], self.lead)

	def test_no_department_no_check_until_one_is_given(self):
		frappe.set_user("Administrator")
		pool = frappe.get_doc(
			{"doctype": "Lead", "first_name": "Pool", "company_name": COMPANY, "website": SITE}
		)
		pool.insert(ignore_permissions=True)
		pool.tbo_department = SALES
		pool.lead_owner = OWNER
		with self.assertRaises(contacts.CompanyLeadExists):
			pool.save(ignore_permissions=True)
		frappe.delete_doc("Lead", pool.name, force=True, ignore_permissions=True)

	# ---------- a contact ----------

	def test_another_person_adds_a_contact_and_the_owner_is_told(self):
		answer = self.add(email_id="ravi@acme-contacts.in", mobile_no="9447000102")
		self.assertEqual(answer["lead"], self.lead)
		[contact] = answer["contacts"]
		self.assertEqual(contact["contact_name"], "Ravi")
		self.assertEqual(contact["designation"], "Accounts head")
		self.assertEqual(contact["added_by"], OTHER)

		frappe.set_user("Administrator")
		lead = frappe.get_doc("Lead", self.lead)
		self.assertEqual(lead.lead_owner, OWNER)
		person = next(row for row in lead.tbo_numbers if row.digits.endswith("9447000102"))
		self.assertEqual(person.person, "Ravi")
		# the lead's own number stays its main number
		self.assertTrue(lead.mobile_no.replace(" ", "").endswith("9447000101"))
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{
					"reference_name": self.lead,
					"content": ("like", "%added Ravi (Accounts head) as a contact%"),
				},
			)
		)
		self.assertTrue(self.told(OWNER))
		self.assertEqual(len(hub.lead_payload(self.lead)["lead"]["contacts"]), 1)

	def test_the_owner_adding_a_contact_is_not_told(self):
		hub.add_lead_contact(self.lead, "Meera", email_id="meera@acme-contacts.in", acting_user=OWNER)
		frappe.set_user("Administrator")
		self.assertFalse(self.told(OWNER))

	def test_a_contact_needs_a_name_and_an_email_or_mobile(self):
		with self.assertRaises(frappe.ValidationError):
			self.add(contact_name=" ", email_id="x@acme-contacts.in")
		with self.assertRaises(frappe.ValidationError):
			self.add()
		with self.assertRaises(frappe.ValidationError):
			self.add(email_id="not an email")

	def test_the_same_person_twice_the_leads_own_or_another_leads_is_refused(self):
		self.add(email_id="ravi@acme-contacts.in")
		with self.assertRaises(frappe.ValidationError):
			self.add(contact_name="Ravi K", email_id="RAVI@acme-contacts.in")
		with self.assertRaises(frappe.ValidationError):
			self.add(contact_name="Asha again", email_id="asha@acme-contacts.in")
		frappe.set_user("Administrator")
		make_lead(OWNER, "Elsewhere", email_id="taken@acme-contacts.in", tbo_department=SALES)
		with self.assertRaises(frappe.DuplicateEntryError):
			self.add(contact_name="Taken", email_id="taken@acme-contacts.in")

	def test_an_enquiry_nobody_is_asked_about_becomes_a_contact(self):
		frappe.set_user("Administrator")
		values = {
			"first_name": "Nisha",
			"email_id": "nisha@acme-contacts.in",
			"company_name": COMPANY,
			"tbo_department": SALES,
			"city": "KOCHI",
			"tbo_pincode": "682016",
		}
		self.assertEqual(contacts.absorb(values, "Website enquiry: a demo please"), self.lead)
		self.assertEqual([row.contact_name for row in contacts.contacts_of(self.lead)], ["Nisha"])
		self.assertIsNone(contacts.absorb({**values, "tbo_department": DIGITAL}))

	def test_add_lead_contact_is_post_only(self):
		self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[hub.add_lead_contact], ["POST"])
