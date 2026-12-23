"""Employee documents: Aadhaar, education and experience, verified by HR
(contract docs/tbo-smart-api-ess-crm.md §12, v1.14)."""

import base64
from io import BytesIO

import frappe
from frappe.tests.utils import FrappeTestCase
from pypdf import PdfWriter

from tbo_smart.api.mobile import documents, ess, manager
from tbo_smart.push import route_for
from tbo_smart.test_utils import make_staff
from tbo_smart.tests.test_mobile_hr_people import PIXEL

STAFF = "doc.staff@tbosmart.test"
OTHER = "doc.other@tbosmart.test"
HR = "doc.hr@tbosmart.test"
ADMIN = "doc.admin@tbosmart.test"


def blank_pdf() -> str:
	"""A real one-page PDF (Frappe reads every PDF to refuse ones with scripts)."""
	writer = PdfWriter()
	writer.add_blank_page(width=200, height=200)
	out = BytesIO()
	writer.write(out)
	return base64.b64encode(out.getvalue()).decode()


PDF = blank_pdf()
REPORT = "tbo_smart.tbo_smart.report.employees_missing_documents.employees_missing_documents"


class TestEmployeeDocuments(FrappeTestCase):
	def setUp(self):
		self.staff = make_staff(STAFF)
		self.other = make_staff(OTHER)
		self.hr = make_staff(HR, ["HR Manager"])
		self.admin = make_staff(ADMIN, ["System Manager"])
		frappe.db.delete(documents.DOCUMENT)

	def tearDown(self):
		frappe.set_user("Administrator")

	def test_aadhaar_and_education_are_required_until_uploaded(self):
		frappe.set_user(STAFF)
		self.assertEqual(ess.get_me()["documents_missing"], ["Aadhaar", "Education"])
		mine = documents.upload_document("Aadhaar", "aadhaar.png", PIXEL)
		self.assertEqual(mine["missing"], ["Education"])
		self.assertEqual(mine["documents"][0]["status"], "Pending")
		with self.assertRaises(frappe.ValidationError):
			# education needs the qualification's name
			documents.upload_document("Education", "degree.pdf", PDF)
		mine = documents.upload_document("Education", "degree.pdf", PDF, title="B.Com")
		self.assertEqual(mine["missing"], [])
		self.assertEqual(ess.get_me()["documents_missing"], [])
		degree = next(d for d in mine["documents"] if d["type"] == "Education")
		self.assertTrue(degree["is_pdf"])
		self.assertEqual(degree["title"], "B.Com")
		# private, and on the Employee record (its attachments) as soon as it's uploaded
		self.assertEqual(
			frappe.db.get_value(
				"File",
				{"file_url": degree["file"]},
				["is_private", "attached_to_doctype", "attached_to_name"],
			),
			(1, "Employee", self.staff),
		)

	def test_a_second_aadhaar_replaces_the_first_and_waits_again(self):
		frappe.set_user(STAFF)
		first = documents.upload_document("Aadhaar", "a.png", PIXEL)["documents"][0]
		frappe.set_user(HR)
		manager.decide_approval("document", first["id"], approve=1)
		self.assertEqual(frappe.db.get_value(documents.DOCUMENT, first["id"], "status"), "Verified")

		frappe.set_user(STAFF)
		again = documents.upload_document("Aadhaar", "b.png", PIXEL)["documents"]
		self.assertEqual([d["id"] for d in again], [first["id"]])
		self.assertEqual(again[0]["status"], "Pending")
		self.assertEqual(frappe.db.get_value(documents.DOCUMENT, first["id"], "previous_file"), first["file"])
		# several education documents are fine
		documents.upload_document("Education", "x.png", PIXEL, title="12th")
		documents.upload_document("Education", "y.png", PIXEL, title="B.Com")
		self.assertEqual(len(documents.get_my_documents()["documents"]), 3)

	def test_hr_verifies_or_rejects_with_a_reason(self):
		frappe.set_user(STAFF)
		doc = documents.upload_document("Experience", "exp.pdf", PDF, title="Acme Ltd")["documents"][0]

		frappe.set_user(HR)
		# an older app doesn't ask for documents, and can't show them
		self.assertNotIn("document", [r["kind"] for r in manager.get_approvals()])
		rows = [r for r in manager.get_approvals(include_documents=1) if r["kind"] == "document"]
		self.assertEqual([r["ref"] for r in rows], [doc["id"]])
		self.assertEqual(rows[0]["title"], "Experience: Acme Ltd")
		with self.assertRaises(frappe.ValidationError):
			manager.decide_approval("document", doc["id"], approve=0)
		manager.decide_approval("document", doc["id"], approve=0, reason="Blurred, upload a clear copy")
		self.assertEqual(route_for(HR, documents.DOCUMENT, doc["id"]), "/team/approvals?kind=document")

		frappe.set_user(STAFF)
		rejected = documents.get_my_documents()["documents"][0]
		self.assertEqual(rejected["status"], "Rejected")
		self.assertEqual(rejected["reason"], "Blurred, upload a clear copy")
		self.assertEqual(route_for(STAFF, documents.DOCUMENT, doc["id"]), "/hr/documents")
		self.assertTrue(frappe.db.exists("Notification Log", {"for_user": STAFF, "document_name": doc["id"]}))

	def test_no_one_else_replaces_or_decides_my_document(self):
		frappe.set_user(STAFF)
		doc = documents.upload_document("Aadhaar", "a.png", PIXEL)["documents"][0]
		frappe.set_user(OTHER)
		with self.assertRaises(frappe.DoesNotExistError):
			documents.upload_document("Aadhaar", "b.png", PIXEL, name=doc["id"])
		with self.assertRaises(frappe.PermissionError):
			manager.decide_approval("document", doc["id"], approve=1)
		# a file must be a photo or a PDF
		with self.assertRaises(frappe.ValidationError):
			documents.upload_document("Aadhaar", "a.exe", PIXEL)
		with self.assertRaises(frappe.ValidationError):
			documents.upload_document("Aadhaar", "a.png", "not base64!")
		# a broken PDF gets a message, not a server error
		with self.assertRaises(frappe.ValidationError):
			documents.upload_document("Aadhaar", "a.pdf", base64.b64encode(b"%PDF-1.4 broken").decode())

	def test_the_desk_report_lists_who_is_missing(self):
		frappe.set_user(STAFF)
		documents.upload_document("Aadhaar", "a.png", PIXEL)
		documents.upload_document("Education", "e.png", PIXEL, title="B.Com")
		frappe.set_user(HR)
		execute = frappe.get_attr(f"{REPORT}.execute")
		_columns, rows = execute({"show": "Missing"})
		missing = {row["employee"] for row in rows}
		self.assertIn(self.other, missing)
		self.assertNotIn(self.staff, missing)
		_columns, rows = execute({"show": "All"})
		mine = next(row for row in rows if row["employee"] == self.staff)
		self.assertEqual((mine["aadhaar"], mine["education"]), ("Pending", "Pending"))

	def test_the_admin_verifies_on_the_employee_form(self):
		frappe.set_user(STAFF)
		doc = documents.upload_document("Aadhaar", "a.png", PIXEL)["documents"][0]
		# the employee's own form shows no section
		self.assertIsNone(documents.get_employee_documents(self.staff))

		frappe.set_user(ADMIN)
		section = documents.get_employee_documents(self.staff)
		self.assertEqual([d["id"] for d in section["documents"]], [doc["id"]])
		self.assertEqual(section["missing"], ["Education"])
		self.assertTrue(section["can_decide"])
		manager.decide_approval("document", doc["id"], approve=1)
		self.assertEqual(frappe.db.get_value(documents.DOCUMENT, doc["id"], "status"), "Verified")
		# nobody verifies their own
		self.assertFalse(documents.get_employee_documents(self.admin)["can_decide"])
