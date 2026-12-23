"""Employee documents from the app: Aadhaar, education and experience (v1.14).

Every employee keeps their documents here; Aadhaar and at least one education document
are required, and the app reminds them until both are uploaded. HR and the admin (HR
Manager, HR User, System Manager of the employee's company, as approvals) verify or reject
each file, in the app's Approvals or on the Employee form (public/js/employee_documents.js).
A file is never deleted: a new one replaces it, goes back to Pending, and the old file's
URL stays on the record. Files are private and attached to the Employee as they are
uploaded: the employee who uploaded them and whoever may read the Employee open them.
"""

import base64
import binascii

import frappe
from frappe import _
from frappe.utils import now_datetime

from tbo_smart.api.mobile.capabilities import DOCUMENT_APPROVER_ROLES, get_capabilities, require
from tbo_smart.api.mobile.manager import approver_companies
from tbo_smart.api.mobile.utils import get_session_employee

DOCUMENT = "TBO Employee Document"
TYPES = ("Aadhaar", "Education", "Experience")
REQUIRED = ("Aadhaar", "Education")
# Aadhaar is one document; education and experience can be several, each with a title
SINGLE = ("Aadhaar",)
FILE_TYPES = {"jpg": "jpg", "jpeg": "jpg", "png": "png", "webp": "webp", "heic": "heic", "pdf": "pdf"}
MAX_BYTES = 5 * 1024 * 1024
FIELDS = [
	"name",
	"document_type",
	"title",
	"status",
	"file",
	"uploaded_on",
	"decided_on",
	"reason",
]


def serialize(row) -> dict:
	return {
		"id": row.name,
		"type": row.document_type,
		"title": row.title or None,
		"status": row.status,
		"file": row.file,
		"is_pdf": (row.file or "").lower().endswith(".pdf"),
		"uploaded_on": row.uploaded_on,
		"decided_on": row.decided_on,
		"reason": row.reason if row.status == "Rejected" else None,
	}


def missing_documents(employee: str) -> list[str]:
	"""The required types this employee has no document of (any status: one waiting for HR,
	or rejected and to be replaced, is not missing)."""
	have = set(frappe.get_all(DOCUMENT, filters={"employee": employee}, pluck="document_type"))
	return [kind for kind in REQUIRED if kind not in have]


@frappe.whitelist()
def get_my_documents() -> dict:
	"""My documents, by type, and the required types I haven't uploaded."""
	employee = get_session_employee()
	rows = frappe.get_all(
		DOCUMENT,
		filters={"employee": employee.name},
		fields=FIELDS,
		order_by="creation asc",
	)
	return {
		"documents": [serialize(row) for row in rows],
		"missing": missing_documents(employee.name),
		"required": list(REQUIRED),
	}


def read_content(filename: str, content_base64: str) -> tuple[bytes, str]:
	extension = (filename or "").rsplit(".", 1)[-1].lower()
	if extension not in FILE_TYPES:
		frappe.throw(_("Use a photo (JPG, PNG, WEBP, HEIC) or a PDF."))
	try:
		content = base64.b64decode(content_base64 or "", validate=True)
	except (binascii.Error, ValueError):
		frappe.throw(_("The file couldn't be read. Try again."))
	if not content:
		frappe.throw(_("The file is empty."))
	if len(content) > MAX_BYTES:
		frappe.throw(_("The file is too large (5 MB at most)."))
	return content, FILE_TYPES[extension]


@frappe.whitelist(methods=["POST"])
def upload_document(
	document_type: str,
	filename: str,
	content_base64: str,
	title: str | None = None,
	name: str | None = None,
) -> dict:
	"""Upload a document, or replace one of mine (`name`). Aadhaar is one document: a second
	upload replaces it. Education and experience need a title (the qualification, the
	company). A replaced file stays on the record as `previous_file`; the new one waits
	for HR again. Returns get_my_documents()."""
	employee = get_session_employee()
	if document_type not in TYPES:
		frappe.throw(_("Document type must be Aadhaar, Education or Experience."))
	title = (title or "").strip() or None
	if document_type not in SINGLE and not title and not name:
		frappe.throw(
			_("Name the qualification (for example B.Com).")
			if document_type == "Education"
			else _("Name the company you worked at.")
		)
	content, extension = read_content(filename, content_base64)

	if not name and document_type in SINGLE:
		name = frappe.db.get_value(DOCUMENT, {"employee": employee.name, "document_type": document_type})
	if name:
		row = frappe.db.get_value(DOCUMENT, name, ["employee", "document_type", "file"], as_dict=True)
		if not row or row.employee != employee.name:
			frappe.throw(_("Document {0} not found.").format(name), frappe.DoesNotExistError)
		if row.document_type != document_type:
			frappe.throw(_("Replace a document with one of the same type."))
		doc = frappe.get_doc(DOCUMENT, name)
		previous = row.file
	else:
		doc = frappe.get_doc(
			{
				"doctype": DOCUMENT,
				"employee": employee.name,
				"user": frappe.session.user,
				"company": employee.company,
				"document_type": document_type,
				"title": title,
				"status": "Pending",
			}
		)
		doc.insert(ignore_permissions=True)
		previous = None

	# private, on the Employee (its attachments, the HR desk): the uploader (the File's owner)
	# and whoever may read the Employee open it
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"{document_type.lower()}-{frappe.generate_hash(length=12)}.{extension}",
			"content": content,
			"is_private": 1,
			"attached_to_doctype": "Employee",
			"attached_to_name": employee.name,
		}
	)
	try:
		file.save(ignore_permissions=True)
	except frappe.ValidationError:
		raise
	except Exception:
		# Frappe reads every PDF (to refuse ones with scripts); one it can't read is broken
		frappe.throw(_("The file couldn't be read. Take a photo of the document instead."))
	doc.db_set(
		{
			"file": file.file_url,
			"previous_file": previous,
			"title": title or doc.title,
			"status": "Pending",
			"uploaded_on": now_datetime(),
			"decided_by": None,
			"decided_on": None,
			"reason": None,
		}
	)
	notify_hr(doc)
	return get_my_documents()


def label(doc) -> str:
	return f"{_(doc.document_type)}: {doc.title}" if doc.title else _(doc.document_type)


def notify_hr(doc) -> None:
	"""An alert to HR users of the employee's company (their approvals list has it too)."""
	users = set(
		frappe.get_all(
			"Has Role",
			filters={"role": ("in", list(DOCUMENT_APPROVER_ROLES)), "parenttype": "User"},
			pluck="parent",
			distinct=True,
		)
	)
	users.discard(frappe.session.user)
	for user in users:
		companies = approver_companies(user)
		if companies is not None and doc.company not in companies:
			continue
		if not frappe.db.get_value("User", user, "enabled"):
			continue
		try:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": user,
					"from_user": frappe.session.user,
					"type": "Alert",
					"document_type": DOCUMENT,
					"document_name": doc.name,
					"subject": _("{0} uploaded {1} to verify.").format(doc.employee_name, label(doc)),
				}
			).insert(ignore_permissions=True)
		except Exception:
			frappe.log_error(title="TBO Smart: document upload alert failed")


def document_approvals() -> list[dict]:
	"""Documents waiting for HR in the companies I approve for, as approval rows."""
	filters = {"status": "Pending", "file": ("is", "set")}
	companies = approver_companies()
	if companies is not None:
		filters["company"] = ("in", list(companies) or [""])
	me = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
	rows = frappe.get_all(
		DOCUMENT,
		filters=filters,
		fields=["name", "employee", "employee_name", "document_type", "title", "file", "uploaded_on"],
		order_by="uploaded_on desc",
	)
	return [
		{
			"id": row.name,
			"kind": "document",
			"ref": row.name,
			"who": row.employee_name,
			"employee": row.employee,
			"title": label(row),
			"detail": "",
			"from_date": None,
			"to_date": None,
			"half_day": False,
			"half_day_date": None,
			"days": None,
			"amount": None,
			"submitted": row.uploaded_on,
			"can_reject": True,
			"file": row.file,
			"is_pdf": (row.file or "").lower().endswith(".pdf"),
			"document_type": row.document_type,
		}
		for row in rows
		if row.employee != me
	]


def decide_document(name: str, approve: bool, reason: str | None = None) -> dict:
	"""Verify, or reject with a reason; the employee gets an alert either way."""
	require("approve_documents", _("Only HR or an administrator verifies employee documents."))
	if not frappe.db.exists(DOCUMENT, name):
		frappe.throw(_("Document {0} not found.").format(name), frappe.DoesNotExistError)
	doc = frappe.get_doc(DOCUMENT, name)
	companies = approver_companies()
	if companies is not None and doc.company not in companies:
		frappe.throw(_("Document {0} not found.").format(name), frappe.DoesNotExistError)
	if doc.status != "Pending":
		frappe.throw(_("This document has already been decided."))
	if doc.employee == frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name"):
		frappe.throw(_("You can't verify your own document."), frappe.PermissionError)

	doc.db_set(
		{
			"status": "Verified" if approve else "Rejected",
			"decided_by": frappe.session.user,
			"decided_on": now_datetime(),
			"reason": (reason or "").strip() or None,
		}
	)
	if doc.user:
		try:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"for_user": doc.user,
					"from_user": frappe.session.user,
					"type": "Alert",
					"document_type": DOCUMENT,
					"document_name": doc.name,
					"subject": _("Your {0} was verified.").format(label(doc))
					if approve
					else _("Your {0} was not accepted: {1}. Upload it again.").format(
						label(doc), reason or ""
					),
				}
			).insert(ignore_permissions=True)
		except Exception:
			frappe.log_error(title="TBO Smart: document decision alert failed")
	return {"kind": "document", "name": doc.name, "status": doc.status, "docstatus": 0}


@frappe.whitelist()
def get_employee_documents(employee: str) -> dict | None:
	"""The Employee form's Documents section (desk): the employee's documents, the required
	types still missing, and a profile photo waiting for approval. HR and the admin of the
	employee's company only; anyone else gets None (no section, and no error on a form they
	may open). Deciding goes through manager.decide_approval, as in the app."""
	capabilities = get_capabilities()
	if not (capabilities.approve_documents or capabilities.approve_photo):
		return None
	company = frappe.db.get_value("Employee", employee, "company")
	companies = approver_companies()
	if not company or (companies is not None and company not in companies):
		return None
	from tbo_smart.api.mobile.people import PHOTO_REQUEST

	me = frappe.db.get_value("Employee", {"user_id": frappe.session.user}, "name")
	rows = frappe.get_all(DOCUMENT, filters={"employee": employee}, fields=FIELDS, order_by="creation asc")
	photo = None
	if capabilities.approve_photo:
		photo = frappe.db.get_value(
			PHOTO_REQUEST,
			{"employee": employee, "status": "Pending"},
			["name", "new_photo", "creation"],
			as_dict=True,
			order_by="creation desc",
		)
	return {
		"documents": [serialize(row) for row in rows] if capabilities.approve_documents else [],
		"missing": missing_documents(employee),
		"required": list(REQUIRED),
		"photo": {"id": photo.name, "image": photo.new_photo, "requested_on": photo.creation}
		if photo
		else None,
		# nobody verifies their own
		"can_decide": employee != me,
	}
