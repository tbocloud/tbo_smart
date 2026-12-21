"""The steps of a lead's document chain that no client document carries (docs/client-documents.md
§9): a step skipped for this client, earlier steps not used when the chain starts in the middle,
a proposal sent outside the system (with the file that went) and then accepted, as a person
recorded, and the project made straight from the lead with its UAT sign-off.

Each is a TBO Lead Document Step (one per lead and step), so the mobile app and the reports read
the same state the hub shows. A blank status is a step that is wanted again (brought back) or that
carries the lead's own project.
"""

import frappe
from frappe import _
from frappe.utils import now_datetime

from tbo_smart.lead_pipeline import document_types as kinds
from tbo_smart.lead_pipeline import proposals as p
from tbo_smart.lead_pipeline.statuses import status_type

STEP = "TBO Lead Document Step"
SKIPPED, NOT_USED, SENT_OUTSIDE = "Skipped", "Not used", "Sent outside"
ACCEPTED_OUTSIDE = "Accepted outside"
SKIP_STATUSES = (SKIPPED, NOT_USED)
# bring_back undoes these
UNDOABLE = (*SKIP_STATUSES, SENT_OUTSIDE)
# the chain moves on past these; accepted stays, as a client's acceptance does
SETTLED = (*UNDOABLE, ACCEPTED_OUTSIDE)
# the proposal reached the client outside the system
WENT_OUTSIDE = (SENT_OUTSIDE, ACCEPTED_OUTSIDE)
# made and sent by hand (Word, email): the proposal, and the quotation a department shows as
# its proposal (a Lead Stage of type Quotation named "Proposal")
SENDS_OUTSIDE = (kinds.PROPOSAL, kinds.QUOTATION)
# a lead is won only once its proposal has gone (sales.stages.won_refusal), so it is never skipped
NEVER_SKIPPED = (kinds.PROPOSAL,)
PROJECT, UAT = "Project", "UAT"
STEP_TYPES = (*kinds.TYPES, PROJECT, UAT)
# with the client or decided: only a revision changes it, it can't be skipped
DECIDED = (*p.WITH_CLIENT, p.ACCEPTED)
MAX_REASON = 500
FIELDS = (
	"name",
	"document_type",
	"status",
	"reason",
	"file",
	"set_by",
	"set_on",
	"hub_project",
	"hub_project_url",
	"uat_status",
	"uat_signed_on",
	"uat_signed_by",
	"warranty_starts_on",
)


# ---------- who may steer the chain ----------


def can_steer(lead: str) -> bool:
	"""Skip a step, bring one back, or start out of order: the lead's owner, a head of its
	department, or a manager (Sales Manager, System Manager). A BD only on their own leads."""
	from tbo_smart.sales.departments import can_manage, is_head

	if not frappe.has_permission("Lead", "write", lead):
		return False
	row = frappe.db.get_value("Lead", lead, ["lead_owner", "tbo_department"], as_dict=True) or {}
	return bool(
		can_manage() or row.get("lead_owner") == frappe.session.user or is_head(row.get("tbo_department"))
	)


def require_steer(lead: str) -> None:
	if not can_steer(lead):
		frappe.throw(
			_(
				"Only the lead's owner, a head of its department or a manager can skip steps or work out of order."
			),
			frappe.PermissionError,
		)


def closed_reason(lead: str) -> str | None:
	"""Why the lead's documents can't move: it is lost (Closed – Lost, Not Interested, Wrong
	Number, Small Business). A won lead carries on: accepting the proposal is what wins it."""
	stage = frappe.db.get_value("Lead", lead, "tbo_stage") if lead else None
	if status_type(stage) == "Lost":
		return _("This lead is {0}. Move it back to an open stage to work on its documents.").format(_(stage))
	return None


def require_open(lead: str) -> None:
	reason = closed_reason(lead)
	if reason:
		frappe.throw(reason)


def get_permission_query_conditions(user=None) -> str:
	"""List queries and reports: only the steps of the leads the user may read (the row itself
	follows proposals.has_permission: its lead decides)."""
	user = user or frappe.session.user
	if "System Manager" in frappe.get_roles(user):
		return ""
	leads = frappe.get_list("Lead", fields=["name"], user=user, limit_page_length=0, run=0)
	return f"`tab{STEP}`.`lead` in ({leads})"


# ---------- reading ----------


def proposal_sent(lead: str) -> bool:
	"""The lead's proposal reached the client: a revision went out from here (sent, viewed or
	decided since), or it was sent outside the system with its file (accepted since or not). A
	quotation counts as well: some departments' proposal is a quotation (SENDS_OUTSIDE)."""
	return bool(
		frappe.db.exists(
			p.DOCTYPE, {"lead": lead, "document_type": ("in", SENDS_OUTSIDE), "sent_on": ("is", "set")}
		)
		or frappe.db.exists(
			STEP, {"lead": lead, "document_type": ("in", SENDS_OUTSIDE), "status": ("in", WENT_OUTSIDE)}
		)
	)


def rows(lead: str) -> dict[str, frappe._dict]:
	"""{step: its row} for the lead."""
	found = frappe.get_all(STEP, filters={"lead": lead}, fields=list(FIELDS))
	return {row.document_type: row for row in found}


def payload(row) -> dict | None:
	"""A skipped, not-used, sent-outside or accepted-outside step's who, when and why, for the
	chain; sent and accepted outside also its file, while that is still on the lead."""
	if not row or row.status not in SETTLED:
		return None
	file_name = frappe.db.get_value("File", row.file, "file_name") if row.get("file") else None
	return {
		"status": row.status,
		"reason": row.reason,
		"by": row.set_by,
		"by_name": frappe.utils.get_fullname(row.set_by) if row.set_by else None,
		"on": row.set_on,
		"file": row.file if file_name else None,
		"file_name": file_name,
	}


def project_row(lead: str, create: bool = False):
	"""The lead's own Project step (a project made straight from the lead), locked; made when
	`create` and missing."""
	name = frappe.db.get_value(STEP, {"lead": lead, "document_type": PROJECT}, "name", for_update=True)
	if name:
		return frappe.get_doc(STEP, name)
	if not create:
		return None
	return new_row(lead, PROJECT)


def new_row(lead: str, document_type: str):
	doc = frappe.get_doc({"doctype": STEP, "lead": lead, "document_type": document_type})
	doc.insert(ignore_permissions=True)  # written only here, after the checks - nosemgrep
	return doc


# ---------- skipping and bringing back ----------


def skip(lead: str, document_types: list, reason: str, status: str = SKIPPED) -> list[str]:
	"""Mark steps Skipped (this client doesn't need them) or Not used (the chain started after
	them), with the reason, as the session user. Refused for a step already with the client or
	decided (revise it instead), a done project or a signed UAT. Returns the steps marked."""
	from tbo_smart.lead_pipeline import client_documents as documents

	require_open(lead)
	require_steer(lead)
	if status not in SKIP_STATUSES:
		frappe.throw(_("A step is skipped or not used."))
	reason = p.clean(reason, MAX_REASON)
	if not reason:
		frappe.throw(_("Say why in a few words."))
	wanted = list(dict.fromkeys(document_types or []))
	if not wanted:
		frappe.throw(_("Pick a step to skip."))
	frappe.db.get_value("Lead", lead, "name", for_update=True)
	steps = {step["document_type"]: step for step in documents.chain(lead)["steps"]}
	for name in wanted:
		step = steps.get(name)
		if not step:
			frappe.throw(_("{0} isn't a step of this lead's documents.").format(_(name)))
		why = skip_refused(step) or never_skipped(name)
		if why:
			frappe.throw(why)
	now = now_datetime()
	for name in wanted:
		set_status(lead, name, status, reason, now)
	labels = ", ".join(steps[name]["label"] for name in wanted)
	p.tell_lead_owner(
		lead,
		(_("Skipped {0}: {1}") if status == SKIPPED else _("Marked not used: {0}. {1}")).format(
			labels, reason
		),
	)
	return wanted


def skip_refused(step: dict) -> str | None:
	"""Why this step can't be skipped, or None."""
	if step.get("skipped"):
		return _("{0} is already {1}.").format(step["label"], _(step["skipped"]["status"]).lower())
	if step["document_type"] == PROJECT and step.get("name"):
		return _("The project is made. It can't be skipped.")
	if step["document_type"] == UAT and step.get("done"):
		return _("The UAT is signed off. It can't be skipped.")
	if step["document_type"] in kinds.TYPES and step.get("document_status") in DECIDED:
		return _("{0} is {1}. It can't be skipped, only revised.").format(
			step["label"], (step.get("status_label") or "").lower()
		)
	return None


def never_skipped(document_type: str) -> str | None:
	"""Why this step is never skipped or marked not used, or None: the proposal, since a lead is
	won only once it has gone (it can still be sent outside the system)."""
	if document_type in NEVER_SKIPPED:
		return _(
			"The proposal can't be skipped: a lead is won only after its proposal is sent. Send it, or mark it sent outside the system."
		)
	return None


def mark_sent_outside(
	lead: str, document_type: str, filename: str | None, content: bytes, note: str | None = None
) -> None:
	"""The document went to the client outside the system (made in Word, sent by email): the file
	that went is attached to the lead, the step shows Sent outside with it, and the chain moves on.
	The lead moves to Proposal Sent, as a send from here does. Who may, and when, as for a skip;
	the file is required. bring_back undoes it (the file stays on the lead)."""
	from tbo_smart.lead_pipeline import client_documents as documents
	from tbo_smart.lead_pipeline import lead_files
	from tbo_smart.lead_pipeline.statuses import PROPOSAL_SENT
	from tbo_smart.lead_pipeline.transitions import advance_lead

	require_open(lead)
	require_steer(lead)
	if document_type not in SENDS_OUTSIDE:
		frappe.throw(_("Only a proposal can be marked as sent outside the system."))
	if not content:
		frappe.throw(_("Attach the proposal that was sent."))
	note = p.clean(note, MAX_REASON)
	frappe.db.get_value("Lead", lead, "name", for_update=True)
	step = next((s for s in documents.chain(lead)["steps"] if s["document_type"] == document_type), None)
	if not step:
		frappe.throw(_("{0} isn't a step of this lead's documents.").format(_(document_type)))
	why = skip_refused(step)
	if why:
		frappe.throw(why)
	file = lead_files.add_file(lead, filename, content)
	set_status(lead, document_type, SENT_OUTSIDE, note or _("Sent outside the system"), file=file["name"])
	advance_lead(lead, PROPOSAL_SENT, _("proposal sent outside the system"))
	p.tell_lead_owner(
		lead,
		_("{0} sent outside the system: {1}").format(step["label"], file["file_name"])
		+ (f". {note}" if note else ""),
	)


def accept_refused(step: dict) -> str | None:
	"""Why the proposal step can't be marked accepted by a person, or None: it has to have gone
	to the client (sent from here and still with them, or sent outside) and not be decided."""
	if step["document_type"] not in SENDS_OUTSIDE:
		return _("Only a proposal can be marked accepted here.")
	skipped = step.get("skipped") or {}
	if skipped.get("status") == SENT_OUTSIDE:
		return None
	if skipped.get("status") == ACCEPTED_OUTSIDE or step.get("document_status") == p.ACCEPTED:
		return _("The proposal is already accepted.")
	if step.get("document_status") in p.WITH_CLIENT:
		return None
	return _("Send the proposal first, or mark it sent outside the system, then mark it accepted.")


def mark_accepted(lead: str, document_type: str, note: str) -> None:
	"""The client accepted the proposal outside its page (by email, on a call, a signed copy) and
	a person records it, saying how (required). Sent from here: the proposal is Accepted as if the
	client had pressed Accept (proposals.accept_for_client). Sent outside: the step shows Accepted
	outside, keeping the file, and the lead moves to Closed – Won, as accepting a priced proposal
	does. Who may as for a skip. Accepted stays: bring_back doesn't undo it."""
	from tbo_smart.lead_pipeline import client_documents as documents
	from tbo_smart.lead_pipeline.statuses import CLOSED_WON
	from tbo_smart.lead_pipeline.transitions import advance_lead

	require_open(lead)
	require_steer(lead)
	note = p.clean(note, MAX_REASON)
	if not note:
		frappe.throw(_("Say how the client accepted, in a few words."))
	frappe.db.get_value("Lead", lead, "name", for_update=True)
	step = next((s for s in documents.chain(lead)["steps"] if s["document_type"] == document_type), None)
	if not step:
		frappe.throw(_("{0} isn't a step of this lead's documents.").format(_(document_type)))
	why = accept_refused(step)
	if why:
		frappe.throw(why)
	if step["skipped"]:
		file = frappe.db.get_value(STEP, {"lead": lead, "document_type": document_type}, "file")
		set_status(lead, document_type, ACCEPTED_OUTSIDE, note, file=file)
		advance_lead(lead, CLOSED_WON, _("proposal accepted outside the system"))
		p.tell_lead_owner(
			lead,
			_("{0} marked the {1} accepted: {2}").format(
				frappe.utils.get_fullname(frappe.session.user), step["label"].lower(), note
			),
		)
		return
	p.accept_for_client(frappe.get_doc(p.DOCTYPE, step["name"]), note)


def set_status(
	lead: str, document_type: str, status: str, reason: str | None, on=None, file: str | None = None
) -> None:
	name = frappe.db.get_value(STEP, {"lead": lead, "document_type": document_type}, "name")
	doc = frappe.get_doc(STEP, name) if name else new_row(lead, document_type)
	doc.update(
		{
			"status": status,
			"reason": reason,
			"file": file,
			"set_by": frappe.session.user,
			"set_on": on or now_datetime(),
		}
	)
	doc.save(ignore_permissions=True)  # written only here, after the checks - nosemgrep


def bring_back(lead: str, document_type: str) -> None:
	"""A skipped, not-used or sent-outside step wanted again: it shows as a step to do (its draft,
	if it had one, comes back with it). Accepted outside stays, as a client's acceptance does."""
	require_open(lead)
	require_steer(lead)
	row = frappe.db.get_value(
		STEP,
		{"lead": lead, "document_type": document_type},
		["name", "status"],
		as_dict=True,
		for_update=True,
	)
	if row and row.status == ACCEPTED_OUTSIDE:
		frappe.throw(_("{0} is accepted. That can't be undone.").format(label(document_type)))
	if not row or row.status not in UNDOABLE:
		frappe.throw(_("{0} isn't skipped.").format(_(document_type)))
	set_status(lead, document_type, "", None)
	p.tell_lead_owner(lead, _("Brought back {0}").format(label(document_type)))


def clear(lead: str, document_type: str) -> None:
	"""The step is being done after all (its document made or sent, the project made): it is no
	longer skipped or not used. Nothing to do when it never was, or when it is accepted."""
	row = frappe.db.get_value(
		STEP, {"lead": lead, "document_type": document_type}, ["name", "status"], as_dict=True
	)
	if row and row.status in UNDOABLE:
		set_status(lead, document_type, "", None)


def label(document_type: str) -> str:
	if document_type == PROJECT:
		return _("Project")
	if document_type == UAT:
		return _("UAT sign-off")
	return kinds.label(document_type)
