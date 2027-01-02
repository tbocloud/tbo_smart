"""Proposals to a lead (docs/proposals.md) and the client documents after them
(docs/client-documents.md).

A proposal (TBO Proposal) is a lead's document in ordered blocks (cover, about us, challenge,
solution, scope, timeline, pricing, terms, custom), started from a template (TBO Proposal
Template) and optionally drafted by the AI from the lead, its notes and its meetings' minutes.
The quotation and the project agreement after it are TBO Proposals of their own type
(document_types.py): the same blocks, page, PDF, sending, views, accept / sign and revisions.
Its pricing is the lead's own ERPNext Quotation (lead_quotation.save_quotation), so the price
lives in one place and the segment band and discount approval apply. The client reads it at
`/proposal/<token>` (www/proposal.py) and accepts or declines there; acceptance moves the
lead along the pipeline's won path (quotations.set_status, transitions.advance_lead).

Nothing goes to the client until the salesperson presses Send, and Send is refused while the
pricing waits for approval. Everything is behind TBO Smart Settings → Proposals (off by
default; needs Quotations on the lead); the AI draft has its own switch, also off.
"""

import re
import unicodedata
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_days, cint, escape_html, flt, get_url, getdate, now_datetime, today

from tbo_smart import ai
from tbo_smart.lead_pipeline import document_types as kinds
from tbo_smart.lead_pipeline import proposal_builder as builder
from tbo_smart.lead_pipeline import proposal_media as media
from tbo_smart.lead_pipeline import quotations as q
from tbo_smart.lead_pipeline import quotations_enabled, setting
from tbo_smart.lead_pipeline.statuses import CLOSED_WON, PROPOSAL_SENT
from tbo_smart.lead_pipeline.transitions import advance_lead
from tbo_smart.sales.activities import plain_text

DOCTYPE = "TBO Proposal"
TEMPLATE = "TBO Proposal Template"
DRAFT, SENT, VIEWED, ACCEPTED, DECLINED, EXPIRED = (
	"Draft",
	"Sent",
	"Viewed",
	"Accepted",
	"Declined",
	"Expired",
)
WITH_CLIENT = (SENT, VIEWED)
# the Universal IT Proposal's 23 sections in three parts (docs/proposals.md §2)
MASTER_SECTIONS = kinds.MASTER_SECTIONS
PART_STARTS = kinds.PART_STARTS
SECTION_TYPES = kinds.PROPOSAL_TYPE.section_types
DEFAULT_HEADINGS = kinds.PROPOSAL_TYPE.headings
# the v1.0 block types, and what each became (patches.v1.proposal_master_sections)
OLD_TYPES = {
	"About us": "Company Overview",
	"Challenge": "Business Challenges",
	"Solution": "Proposed Solution",
	"Scope": "Scope of Work",
	"Timeline": "Project Timeline",
	"Pricing": "Investment",
	"Terms": "Terms & Conditions",
}
PRICING = "Investment"
ACCEPTANCE = "Acceptance"
THEMES = ("Ivory",)
PRICING_MODES = ("Itemised", "Consolidated")
DEFAULT_VALIDITY = 30
MAX_SECTIONS = 30
MAX_HEADING = 140
MAX_FILE_TITLE = 120  # a File's name holds 140
MAX_BODY = 8000
MAX_REASON = 1000
MAX_SUBJECT = 140
MAX_EMAIL_MESSAGE = 2000
TOKEN = re.compile(r"^[0-9a-f]{32}$")

TRACKING_FIELDS = (
	"public_token",
	"sent_on",
	"sent_to",
	"first_viewed_on",
	"last_viewed_on",
	"decided_on",
	"decided_by_name",
	"decided_by_email",
	"decided_by_designation",
	"decline_reason",
	"accepted_by_user",
	"acceptance_note",
	"ready_on",
	"questions_token",
	"questions_sent_on",
	"questions_answered_on",
)
# a new proposal's workflow fields, whatever a caller sent (Proposal.check_locked_fields)
NEW_PROPOSAL = {
	"document_type": kinds.PROPOSAL,
	"source_document": None,
	"status": DRAFT,
	"quotation": None,
	"proposal_family": None,
	"revision_no": 0,
	"is_latest": 1,
	"view_count": 0,
	**{field: None for field in TRACKING_FIELDS if field != "public_token"},
}
# set only by this module's workflow (Proposal.check_locked_fields)
LOCKED_FIELDS = (
	"document_type",
	"source_document",
	"status",
	"quotation",
	"proposal_family",
	"revision_no",
	"is_latest",
	"view_count",
	*TRACKING_FIELDS,
)


def proposals_enabled() -> bool:
	"""TBO Smart Settings → Proposals (needs Quotations on the lead)."""
	return quotations_enabled() and bool(cint(setting("enable_proposals")))


def ai_enabled() -> bool:
	"""TBO Smart Settings → AI proposal drafts, with a provider set up."""
	return proposals_enabled() and bool(cint(setting("enable_proposal_ai"))) and ai.ai_ready()


def require_proposals() -> None:
	if not proposals_enabled():
		frappe.throw(_("Proposals are not switched on."), frappe.ValidationError)


def validity_days() -> int:
	return cint(setting("proposal_validity_days")) or DEFAULT_VALIDITY


def clean(value, limit: int) -> str:
	return str(value or "").strip()[:limit]


# ---------- the documents ----------


class Proposal:
	"""TBO Proposal's controller (tbo_smart.tbo_smart.doctype.tbo_proposal)."""

	def validate(self):
		self.check_sections()
		self.check_payment_terms()
		self.check_images()
		self.check_letter_head()
		self.check_quotation()
		self.check_locked_fields()

	def before_insert(self):
		# before naming, so a caller can't name it as another type of document
		self.check_locked_fields()
		self.set_token()

	def autoname(self):
		self.name_by_type()

	def after_insert(self):
		self.start_family()

	def on_trash(self):
		self.release_quotations()

	def release_quotations(self):
		"""Each Quotation that names this proposal as the document it prices (`tbo_proposal`) now
		names the latest other version pricing from it, or none: a back-reference that would
		otherwise block deleting the proposal from the desk. The quotation itself stays."""
		for quotation in frappe.get_all("Quotation", filters={"tbo_proposal": self.name}, pluck="name"):
			others = frappe.get_all(
				DOCTYPE,
				filters={"quotation": quotation, "name": ["!=", self.name]},
				order_by="revision_no desc",
				pluck="name",
				limit=1,
			)
			frappe.db.set_value(
				"Quotation", quotation, "tbo_proposal", others[0] if others else None, update_modified=False
			)

	def check_sections(self):
		if len(self.sections) > MAX_SECTIONS:
			frappe.throw(_("A proposal has at most {0} blocks.").format(MAX_SECTIONS))
		for row in self.sections:
			row.heading = clean(row.heading, MAX_HEADING) or None
			row.body = clean(row.body, MAX_BODY) or None

	def check_payment_terms(self):
		"""The payment milestones ("milestone | 30%") add up to 100%."""
		for row in self.sections:
			if row.section_type != "Payment Terms" or not cint(row.enabled):
				continue
			found = first_table(text_parts(row.body))
			if not found:
				continue
			total = sum(share for _milestone, share in milestones_of(found))
			if round(total, 2) != 100:
				frappe.throw(_("The payment milestones add up to {0}%, not 100%.").format(f"{total:g}"))

	def check_images(self):
		media.check_images(self)

	def check_letter_head(self):
		media.check_letter_head(self)

	def check_quotation(self):
		"""The pricing is the lead's own quotation, never another lead's (the client's page shows it)."""
		if not self.quotation:
			return
		row = frappe.db.get_value(
			"Quotation",
			self.quotation,
			["quotation_to", "party_name", "tbo_lead", "opportunity"],
			as_dict=True,
		)
		if not row or q.lead_of(row) != self.lead:
			frappe.throw(_("The pricing must be a quotation of this lead."), frappe.PermissionError)

	def check_locked_fields(self):
		"""Status, link, revision and tracking fields change only through this module
		(`flags.proposal_workflow`), and a sent proposal's content only through a revision."""
		if self.flags.proposal_workflow:
			return
		if self.is_new():
			# a new proposal starts as a fresh draft whatever was sent (its link is set by before_insert)
			self.update(NEW_PROPOSAL)
			return
		before = self.get_doc_before_save()
		if not before:
			return
		if any(self.get(field) != before.get(field) for field in LOCKED_FIELDS):
			frappe.throw(_("Those fields are set by the proposal's workflow."), frappe.PermissionError)
		if before.status != DRAFT:
			frappe.throw(
				_("A proposal that is {0} can't be changed. Create a revision instead.").format(
					_(before.status)
				)
			)

	def name_by_type(self):
		"""PROP-2026-00001 for a proposal (the doctype's own rule), WO-2026-00001 for a work order…"""
		prefix = kinds.of(self).prefix
		if prefix != kinds.PROPOSAL_TYPE.prefix:
			from frappe.model.naming import make_autoname

			self.name = make_autoname(f"{prefix}-.YYYY.-.#####", self.doctype)

	def set_token(self):
		"""The client's link: unguessable, and new for every revision (and the questionnaire's,
		for a document that has one)."""
		self.public_token = frappe.generate_hash(length=32)
		if kinds.of(self).questionnaire:
			self.questions_token = frappe.generate_hash(length=32)

	def start_family(self):
		"""A new proposal starts its own family, revision 0, the latest."""
		if not self.proposal_family:
			self.db_set({"proposal_family": self.name, "revision_no": 0, "is_latest": 1})


class ProposalTemplate:
	"""TBO Proposal Template's controller."""

	def validate(self):
		self.check_sections()
		self.check_packages()

	def check_sections(self):
		if not self.sections or len(self.sections) > MAX_SECTIONS:
			frappe.throw(_("A template has 1 to {0} blocks.").format(MAX_SECTIONS))

	def check_packages(self):
		seen = set()
		for row in self.packages:
			if row.package in seen:
				frappe.throw(_("{0} is in the template twice.").format(row.package))
			seen.add(row.package)


def has_permission(doc, ptype=None, user=None) -> bool:
	"""A proposal is open to whoever may read its lead (tbo_smart.sales.permissions); changing it
	needs write on the lead. Deleting stays with System Manager."""
	user = user or frappe.session.user
	if ptype == "delete":
		return "System Manager" in frappe.get_roles(user)
	lead_ptype = (
		"read" if ptype in ("read", "select", "print", "export", "report", "email", "share") else "write"
	)
	return bool(frappe.has_permission("Lead", lead_ptype, doc=doc.lead, user=user))


def get_permission_query_conditions(user=None) -> str:
	"""List queries: only proposals of the leads the user may read."""
	user = user or frappe.session.user
	if "System Manager" in frappe.get_roles(user):
		return ""
	leads = frappe.get_list("Lead", fields=["name"], user=user, limit_page_length=0, run=0)
	return f"`tab{DOCTYPE}`.`lead` in ({leads})"


# ---------- making one ----------


def template_payload(name: str) -> dict:
	return templates(include_disabled=True, names=[name])[0]


def templates(include_disabled: bool = False, names: list[str] | None = None) -> list[dict]:
	"""Templates with their blocks and packages, by name, in three queries however many."""
	filters = {} if include_disabled else {"enabled": 1}
	if names is not None:
		filters["name"] = ("in", names or [""])
	parents = frappe.get_all(
		TEMPLATE,
		filters=filters,
		fields=[
			"name",
			"template_name",
			"solution_type",
			"description",
			"enabled",
			"page_guide",
			"questions",
			"default_modules",
		],
		order_by="template_name asc",
	)
	payloads = {
		row.name: {
			**row,
			"enabled": cint(row.enabled),
			"questions": lines(row.questions),
			"default_modules": lines(row.default_modules),
			"sections": [],
			"packages": [],
		}
		for row in parents
	}
	children = {"parent": ("in", list(payloads) or [""]), "parenttype": TEMPLATE}
	for row in frappe.get_all(
		"TBO Proposal Template Section",
		filters={**children, "parentfield": "sections"},
		fields=["parent", "section_type", "enabled", "heading", "guidance", "body"],
		order_by="idx asc",
	):
		payloads[row.pop("parent")]["sections"].append({**row, "enabled": cint(row.enabled)})
	for row in frappe.get_all(
		"TBO Proposal Template Package",
		filters={**children, "parentfield": "packages"},
		fields=["parent", "package"],
		order_by="idx asc",
	):
		payloads[row.parent]["packages"].append(row.package)
	return list(payloads.values())


def save_template(values: dict) -> str:
	"""Create or update a template (preset editors only): name, solution type, description,
	enabled, length guide, scoping questions, default modules, sections (on or off) and default
	packages."""
	from tbo_smart.lead_pipeline.presets import require_preset_editor

	require_preset_editor()
	name = (values.get("name") or "").strip()
	doc = (
		frappe.get_doc(TEMPLATE, name)
		if name and frappe.db.exists(TEMPLATE, name)
		else frappe.new_doc(TEMPLATE)
	)
	template_name = clean(values.get("template_name") or name, MAX_HEADING)
	if not template_name:
		frappe.throw(_("Give the template a name."))
	if frappe.db.exists(TEMPLATE, {"template_name": template_name, "name": ("!=", doc.name or "")}):
		frappe.throw(
			_("A template called {0} already exists.").format(template_name), frappe.DuplicateEntryError
		)
	sections = values.get("sections")
	if not isinstance(sections, list):
		frappe.throw(_("A template needs its blocks."))
	doc.update(
		{
			"template_name": template_name,
			"solution_type": clean(values.get("solution_type"), MAX_HEADING) or None,
			"description": clean(values.get("description"), MAX_BODY) or None,
			"enabled": cint(values.get("enabled", 1)),
			"questions": "\n".join(key for key in (values.get("questions") or []) if key in QUESTIONS)
			or None,
			"default_modules": "\n".join(
				clean(name, MAX_HEADING) for name in (values.get("default_modules") or []) if name
			)
			or None,
		}
	)
	if values.get("page_guide"):
		doc.page_guide = values["page_guide"]
	doc.set("sections", [])
	for row in sections:
		doc.append("sections", section_row(row, with_guidance=True))
	doc.set("packages", [])
	for package in values.get("packages") or []:
		doc.append("packages", {"package": package})
	if doc.is_new():
		doc.insert(ignore_permissions=True)
	else:
		doc.save(ignore_permissions=True)
	return doc.name


def section_row(row, with_guidance: bool = False, allowed: tuple = SECTION_TYPES) -> dict:
	"""A block from the hub or a template, checked against the section types `allowed` (a
	proposal's by default)."""
	if not isinstance(row, dict) or row.get("section_type") not in allowed:
		frappe.throw(_("Each block is one of: {0}.").format(", ".join(allowed)))
	values = {
		"section_type": row["section_type"],
		"enabled": cint(row.get("enabled", 1)),
		"heading": clean(row.get("heading"), MAX_HEADING) or None,
		"body": clean(row.get("body"), MAX_BODY) or None,
	}
	if with_guidance:
		values["guidance"] = clean(row.get("guidance"), MAX_BODY) or None
	else:
		# a proposal's block may carry an image (proposal_media.check_images keeps it honest)
		values.update(
			{
				"image": row.get("image") or None,
				"image_alt": row.get("image_alt"),
				"image_caption": row.get("image_caption"),
				"image_size": row.get("image_size") or media.IMAGE_SIZES[0],
			}
		)
	return values


def create_proposal(
	lead: str,
	template: str | None = None,
	ai_draft: bool = False,
	scoping: dict | None = None,
	requirements: str | None = None,
	client_profile: dict | None = None,
	chat: list | None = None,
	tax: str | None = None,
) -> tuple:
	"""A complete draft for the lead, as the session user: the template's sections (on or off),
	the scoping answers, its modules priced for the lead's segment, every data section built from
	the libraries, fitting library images, the pricing from the modules (`tax` as in
	price_from_modules), and with `ai_draft` the narrative sections written by the AI in one call.
	Returns (proposal, warnings)."""
	from tbo_smart.lead_pipeline.proposal_profile import clean_profile, require_profile

	template = template or default_template(lead)
	if template and not frappe.db.exists(TEMPLATE, {"name": template, "enabled": 1}):
		frappe.throw(_("Template {0} not found.").format(template), frappe.DoesNotExistError)
	if ai_draft and not ai_enabled():
		frappe.throw(_("AI proposal drafts are not switched on."))
	profile = clean_profile(client_profile)
	require_profile(profile)
	tpl = template_payload(template) if template else None
	solution = (tpl and (tpl["solution_type"] or tpl["template_name"])) or None
	answers = builder.scoping_answers(scoping, solution)
	if not answers["modules"] and tpl:
		answers["modules"] = tpl["default_modules"]
	for key, name in builder.IMPLIED_MODULES.items():
		if answers.get(key) and name not in answers["modules"]:
			answers["modules"].append(name)
	builder.settle_currency(answers)
	client = client_label(lead)
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"lead": lead,
			"template": template,
			"solution_type": solution,
			"prepared_by": frappe.session.user,
			"title": clean(_("{0} for {1}").format(solution or _("Proposal"), client), MAX_HEADING),
			"status": DRAFT,
			"theme": THEMES[0],
			"pricing_mode": PRICING_MODES[0],
			"valid_till": add_days(today(), validity_days()),
			"scoping": frappe.as_json(answers),
			"requirements": clean(requirements, MAX_BODY) or None,
			"client_profile": frappe.as_json(profile),
			"chat": frappe.as_json(builder.chat_log(chat)),
			"sections": [section_row(row) for row in (tpl["sections"] if tpl else default_sections())],
		}
	)
	doc.set("modules", builder.module_rows(doc, answers["modules"]))
	pick_templates(doc, answers)
	builder.build_all(doc)
	doc.insert()
	# after the insert: the images are attached to it and the AI usage log names it
	builder.pick_images(doc)
	doc.save()
	warnings = price_new_proposal(doc, tax)
	if ai_draft:
		try:
			warnings += builder.write_sections(doc)
			doc.save()
		except ai.AIProviderError as e:
			# the proposal is still made, with the data sections, and the person told why
			warnings.append(
				_("The AI couldn't write the narrative ({0}). Write it, or try Regenerate.").format(e.summary)
			)
	return doc, warnings


def change_template(doc, template: str, scoping=None) -> dict:
	"""A draft proposal moved to another template, keeping its number, client, requirements and
	quotation: the template's sections in its order, a section edited by hand (or the AI's
	narrative, so no AI call is spent) kept by type and occurrence, every other section built
	again; `scoping` (the modules the new template brings) replaces the answers, with the module
	lines already on the proposal kept as they are (a price set by hand stays); the timeline and
	payment terms go back to the new template's defaults; repriced. A title that was the automatic
	one follows the new solution. Returns {warnings, kept: [the headings kept from before]}."""
	require_draft(doc)
	if kinds.of(doc).name != kinds.PROPOSAL:
		frappe.throw(_("Only a proposal's template can be changed."))
	if not frappe.db.exists(TEMPLATE, {"name": template, "enabled": 1}):
		frappe.throw(_("Template {0} not found.").format(template), frappe.DoesNotExistError)
	tpl = template_payload(template)
	solution = tpl["solution_type"] or tpl["template_name"]
	client = client_label(doc.lead)
	if doc.title == clean(_("{0} for {1}").format(doc.solution_type or _("Proposal"), client), MAX_HEADING):
		doc.title = clean(_("{0} for {1}").format(solution, client), MAX_HEADING)
	answers = builder.scoping_answers(doc.scoping if scoping is None else scoping, solution)
	if scoping is not None and not answers["modules"]:
		answers["modules"] = list(tpl["default_modules"])
	for key, name in builder.IMPLIED_MODULES.items():
		if answers.get(key) and name not in answers["modules"]:
			answers["modules"].append(name)
	answers["timeline_template"] = answers["payment_terms"] = None
	answers["timeline_days"], answers["payment_milestones"] = 0, []
	before = builder.scoping_answers(doc.scoping, doc.solution_type)
	factor = builder.settle_currency(answers, before)
	builder.convert_modules(doc, factor)
	doc.template = template
	doc.solution_type = solution
	doc.scoping = frappe.as_json(answers)
	doc.set(
		"modules",
		builder.module_rows(
			doc, answers["modules"], keep=[builder.module_line(row.as_dict()) for row in doc.modules]
		),
	)
	kept = carry_sections(doc, tpl["sections"])
	pick_templates(doc, answers)
	for row in doc.sections:
		if cint(row.edited) or row.section_type in kinds.of(doc).ai_sections:
			continue
		text = builder.rebuilt_body(doc, row)
		if text is not None:
			row.body = text or None
	warnings = convert_written(doc, before, factor)
	doc.save()
	return {"warnings": warnings + price_new_proposal(doc), "kept": kept}


def convert_written(doc, before: dict, factor: float) -> list[str]:
	"""After the currency changed: the amounts in the sections that aren't built from the data (those
	edited by hand and the AI's) in the new one. Returns a warning naming the changed sections."""
	after = builder.currency_of(builder.scoping_answers(doc.scoping, doc.solution_type))
	if builder.currency_of(before) == after:
		return []
	changed = []
	for row in doc.sections:
		if not cint(row.edited) and row.section_type not in kinds.of(doc).ai_sections:
			continue
		body = builder.convert_text(row.body, builder.currency_of(before), after, factor)
		if body != (row.body or None):
			row.body = body
			changed.append(row.heading or _(row.section_type))
	if not changed:
		return []
	return [_("Amounts converted to {0} in: {1}. Check them.").format(after, ", ".join(changed))]


CARRIED = ("body", "edited", "image", "image_alt", "image_caption", "image_size")


def carry_sections(doc, template_sections: list) -> list[str]:
	"""The new template's sections, each taking the proposal's section of the same type and
	occurrence when that was edited by hand or written by the AI. Returns the kept headings."""
	before: dict[tuple, object] = {}
	seen: dict[str, int] = {}
	for row in doc.sections:
		seen[row.section_type] = seen.get(row.section_type, 0) + 1
		before[(row.section_type, seen[row.section_type])] = row
	rows, kept, seen = [], [], {}
	for template_row in template_sections:
		values = section_row(template_row)
		kind = values["section_type"]
		seen[kind] = seen.get(kind, 0) + 1
		old = before.get((kind, seen[kind]))
		if old is not None and (cint(old.edited) or kind in kinds.of(doc).ai_sections):
			values.update({field: old.get(field) for field in CARRIED})
			if cint(old.edited):
				kept.append(old.heading or _(kind))
		rows.append(values)
	doc.set("sections", rows)
	return kept


def default_template(lead: str) -> str | None:
	"""The template a lead's type starts a proposal from when none is chosen (its enabled one, if
	the editors haven't switched it off)."""
	name = kinds.chain_for(lead).template
	return name if name and frappe.db.exists(TEMPLATE, {"name": name, "enabled": 1}) else None


def pick_templates(doc, answers: dict) -> None:
	"""The timeline (suggested from the effort) and the payment terms (the first) when presales
	didn't pick them, kept on the scoping answers so the builder shows the pick."""
	if not answers.get("timeline_template"):
		answers["timeline_template"] = builder.suggest_timeline(doc)
	if not answers.get("payment_terms"):
		presets = builder.library("Payment Terms", doc)
		answers["payment_terms"] = presets[0].title if presets else None
	doc.scoping = frappe.as_json(answers)


def client_label(lead: str) -> str:
	label = frappe.db.get_value("Lead", lead, ["company_name", "lead_name"], as_dict=True)
	return label.company_name or label.lead_name


def price_new_proposal(doc, tax: str | None = None) -> list[str]:
	"""The modules priced into the lead's quotation, when there are any; what stops it is a
	warning, not an error (the proposal is made either way)."""
	if not doc.modules and not builder.scoping_answers(doc.scoping, doc.solution_type)["customisations"]:
		return []
	try:
		price_from_modules(doc, tax)
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		return [_("Not priced yet: {0}").format(str(e))]
	return []


def default_sections() -> list[dict]:
	"""Without a template: the master structure, every section on."""
	return [{"section_type": kind, "heading": heading} for kind, heading in MASTER_SECTIONS]


QUESTIONS = (
	"modules",
	"customisation",
	"mobile_app",
	"web_app",
	"integrations",
	"data_migration",
	"users",
	"companies",
	"branches",
	"hosting",
	"amc",
	"timeline_weeks",
	"source_code",
	"architecture",
)


def lines(value: str | None) -> list[str]:
	return [line.strip() for line in (value or "").splitlines() if line.strip()]


def meeting_minutes(lead: str) -> list[dict]:
	"""The submitted minutes of the lead's meetings, oldest first."""
	from tbo_smart.lead_pipeline.meetings import DOCTYPE as MEETING
	from tbo_smart.lead_pipeline.meetings import MOM_SUBMITTED

	rows = frappe.get_all(
		MEETING,
		filters={"lead": lead, "status": MOM_SUBMITTED},
		fields=[
			"stage_label",
			"scheduled_at",
			"discussion_points",
			"client_requirements",
			"decisions",
			"objections",
			"quotation_feedback",
		],
		order_by="scheduled_at asc",
	)
	return [
		{
			"meeting": row.stage_label,
			"on": str(getdate(row.scheduled_at)) if row.scheduled_at else None,
			**{key: row[key] for key in row if key not in ("stage_label", "scheduled_at") and row[key]},
		}
		for row in rows
	]


# ---------- editing ----------


def require_draft(doc) -> None:
	"""A draft that isn't marked ready: marking it ready fixes its content and numbers until it
	is reopened (finalise / reopen)."""
	if doc.status != DRAFT:
		frappe.throw(
			_("A proposal that is {0} can't be changed. Create a revision instead.").format(_(doc.status))
		)
	if doc.get("ready_on"):
		frappe.throw(_("It is marked ready to send. Reopen it to change it."))


def finalise(doc) -> None:
	"""Mark the draft ready: refused while anything stops it going out (send_blockers, without the
	email account), and then its content and numbers stay as they are until it is reopened or
	sent. Share and Send mark it ready themselves when presales didn't."""
	require_draft(doc)
	refuse_while_blocked(doc, by_email=False)
	doc.ready_on = now_datetime()
	doc.flags.proposal_workflow = True
	doc.save()


def reopen(doc) -> None:
	"""A draft marked ready, editable again."""
	if doc.status != DRAFT:
		frappe.throw(
			_("A proposal that is {0} can't be changed. Create a revision instead.").format(_(doc.status))
		)
	doc.ready_on = None
	doc.flags.proposal_workflow = True
	doc.save()


def save_content(doc, data: dict) -> list[str]:
	"""A draft's title, letter head, price shown, validity, scoping answers, modules and
	sections. There is one theme, so a `theme` sent is ignored. When the modules or the scoping
	change, the data sections follow (those edited by hand are kept), the suggested timeline is
	suggested again, and the quotation is priced again when its lines changed. `taxes_and_charges`
	is the quotation's tax template ("": no tax). Returns warnings."""
	require_draft(doc)
	before = follow_state(doc)
	answers_before = builder.scoping_answers(doc.scoping, doc.solution_type)
	factor = 1.0
	if "title" in data:
		doc.title = clean(data.get("title"), MAX_HEADING)
		if not doc.title:
			frappe.throw(_("Give the proposal a title."))
	if "pricing_mode" in data:
		if data.get("pricing_mode") not in PRICING_MODES:
			frappe.throw(_("The price shown is one of: {0}.").format(", ".join(PRICING_MODES)))
		doc.pricing_mode = data["pricing_mode"]
	if "client_profile" in data:
		from tbo_smart.lead_pipeline.proposal_profile import clean_profile

		doc.client_profile = frappe.as_json(clean_profile(data.get("client_profile")))
	if "requirements" in data:
		doc.requirements = clean(data.get("requirements"), MAX_BODY) or None
	if "scoping" in data:
		answers = builder.scoping_answers(data.get("scoping"), doc.solution_type)
		factor = builder.settle_currency(answers, answers_before)
		doc.scoping = frappe.as_json(answers)
		if "modules" not in data:
			builder.convert_modules(doc, factor)
	if "modules" in data:
		if not isinstance(data["modules"], list) or len(data["modules"]) > builder.MAX_MODULES:
			frappe.throw(_("modules must be a list of at most {0}.").format(builder.MAX_MODULES))
		doc.set("modules", builder.list_prices(doc, [builder.module_line(row) for row in data["modules"]]))
	if "letter_head" in data:
		doc.letter_head_override = data.get("letter_head") or None
	if "valid_till" in data:
		valid_till = data.get("valid_till") or None
		if valid_till and getdate(valid_till) < getdate(today()):
			frappe.throw(_("Valid till can't be in the past."))
		doc.valid_till = valid_till
	redated = "start_date" in data and str(data.get("start_date") or "") != str(doc.start_date or "")
	if redated:
		doc.start_date = data.get("start_date") or None
	if "sections" in data:
		if not isinstance(data["sections"], list):
			frappe.throw(_("sections must be a list of blocks."))
		allowed = kinds.of(doc).section_types
		rows = [section_row(row, allowed=allowed) for row in data["sections"]]
		mark_edits(doc.sections, rows)
		doc.set("sections", rows)
	if redated:
		# after the sections, so the hub's copy of them doesn't undo the new dates
		redate(doc)
	if "modules" in data or "scoping" in data:
		# after the sections too: the hub sends its copy of them with the modules
		follow_data(doc, before)
	warnings = convert_written(doc, answers_before, factor)
	doc.save()
	if kinds.of(doc).priced:
		tax = data.get("taxes_and_charges")
		if doc.modules and before["pricing"] != pricing_signature(doc):
			warnings += price_new_proposal(doc, tax)
		elif doc.quotation and (factor != 1 or tax is not None):
			convert_quotation(doc, factor, tax)
	return warnings


def follow_state(doc) -> dict:
	"""What a save compares against: the timeline suggested for the saved effort, the one picked,
	and the quotation's lines."""
	return {
		"suggested": builder.suggest_timeline(doc),
		"timeline": builder.scoping_answers(doc.scoping, doc.solution_type)["timeline_template"],
		"pricing": pricing_signature(doc),
	}


def pricing_signature(doc) -> tuple:
	"""The module lines, the price basis and its prices, customisation prices and days, the
	branches and the currency the quotation is priced from."""
	answers = builder.scoping_answers(doc.scoping, doc.solution_type)
	return (
		tuple((row.module_name, row.item, flt(row.rate)) for row in doc.modules),
		tuple((row["item"], flt(row["price"])) for row in answers["customisations"] if row["price"]),
		sum(flt(row["days"]) for row in answers["customisations"] if not row["price"]),
		(answers["branches"], flt(answers["branch_rate"])),
		(answers["price_basis"], tuple(sorted(answers["app_prices"].items())), answers["custom_price"]),
		(builder.currency_of(answers), answers["exchange_rate"] or 1.0),
	)


def follow_data(doc, before: dict) -> None:
	"""Edited modules or scoping flow into the proposal: a timeline that was the suggestion follows
	the new effort, and every data section not edited by hand is built again (Modules & Features,
	Scope, Timeline, Investment, Payment Terms…)."""
	answers = builder.scoping_answers(doc.scoping, doc.solution_type)
	if before["timeline"] == before["suggested"] and answers["timeline_template"] in (
		None,
		before["suggested"],
	):
		answers["timeline_template"] = builder.suggest_timeline(doc)
		doc.scoping = frappe.as_json(answers)
	for row in doc.sections:
		if cint(row.edited):
			continue
		text = builder.rebuilt_body(doc, row)
		if text is not None:
			row.body = text or None


DATED_SECTIONS = ("Purpose", "Project Timeline", "Plan Overview", "Client Responsibilities")


def redate(doc) -> None:
	"""A new start date flows into the sections that show it (the agreement's purpose and dated
	timeline, the plan's overview, phases and the client's dates), unless edited by hand."""
	for row in doc.sections:
		if row.section_type in DATED_SECTIONS and not cint(row.edited):
			text = kinds.build_section(doc, row.section_type, row)
			if text is not None:
				row.body = text or None


def mark_edits(before, rows: list[dict]) -> None:
	"""A section whose text someone changed is marked edited, so regenerating asks first. Rows
	are matched by type and occurrence (the third Custom block to the third), so moving blocks
	doesn't count as an edit."""
	saved: dict[tuple, object] = {}
	seen: dict[str, int] = {}
	for row in before:
		seen[row.section_type] = seen.get(row.section_type, 0) + 1
		saved[(row.section_type, seen[row.section_type])] = row
	seen = {}
	for row in rows:
		seen[row["section_type"]] = seen.get(row["section_type"], 0) + 1
		old = saved.get((row["section_type"], seen[row["section_type"]]))
		changed = old is None or (old.body or None) != (row["body"] or None)
		row["edited"] = 1 if changed else cint(old.edited)


def rebuild_section(doc, index: int, force: bool = False) -> dict:
	"""One section written again: an AI section by the AI (one small call), any other from the
	libraries and the scoping answers (no AI). A section edited by hand is left as it is unless
	`force`. Returns {warnings, confirm}: `confirm` asks before writing over an edit."""
	require_draft(doc)
	if not 0 <= cint(index) < len(doc.sections):
		frappe.throw(_("That section isn't in the proposal."))
	row = doc.sections[cint(index)]
	if cint(row.edited) and not force:
		return {
			"warnings": [],
			"confirm": _("{0} was edited by hand. Write over your edits?").format(
				row.heading or _(row.section_type)
			),
		}
	warnings = []
	spec = kinds.of(doc)
	if row.section_type in spec.row_builders and spec.row_writer and ai_enabled():
		warnings = spec.row_writer(doc, row, spec.section_feature)
	elif row.section_type in spec.ai_sections and ai_enabled():
		warnings = spec.writer(doc, [row.section_type], spec.section_feature)
	elif row.section_type in spec.ai_sections and spec.name == kinds.PROPOSAL:
		frappe.throw(_("AI proposal drafts are not switched on."))
	else:
		text = kinds.build_section(doc, row.section_type, row)
		if text is None:
			frappe.throw(
				_("{0} isn't built from the libraries; edit it by hand.").format(_(row.section_type))
			)
		row.body = text or None
	row.edited = 0
	doc.save()
	return {"warnings": warnings, "confirm": None}


def regenerate_all(doc, force: bool = False) -> dict:
	"""Every section again after the scoping changed: the data sections from the libraries (no AI)
	and, with the AI on, the narrative and the customisations in one call. Sections edited by hand
	are kept unless `force`. Returns {warnings, kept: [their headings]}."""
	require_draft(doc)
	kept = [row.heading or _(row.section_type) for row in doc.sections if cint(row.edited) and not force]
	for row in doc.sections:
		if cint(row.edited) and not force:
			continue
		text = builder.rebuilt_body(doc, row)
		if text is not None:
			row.body = text or None
			row.edited = 0
	warnings = []
	ai_sections = kinds.of(doc).ai_sections
	if ai_sections and ai_enabled():
		written = [
			row.section_type
			for row in doc.sections
			if row.section_type in ai_sections and (force or not cint(row.edited))
		]
		try:
			warnings = kinds.of(doc).writer(doc, written, kinds.of(doc).draft_feature, whole=True)
		except ai.AIProviderError as e:
			warnings = [_("The AI couldn't write the narrative ({0}).").format(e.summary)]
		for row in doc.sections:
			# a kept hand edit stays marked (a section a module shares its type with others)
			if row.section_type in written and (force or not cint(row.edited)):
				row.edited = 0
	doc.save()
	return {"warnings": warnings, "kept": kept}


def edit_by_chat(doc, message: str) -> dict:
	"""The assistant: a request in words ("add Payroll", "make it 90 days", "remove AMC") read by
	one small call into structured changes, applied (never a rewrite of the proposal) and kept in
	the transcript. Returns {reply, changes, warnings}."""
	require_draft(doc)
	if kinds.of(doc).name != kinds.PROPOSAL:
		frappe.throw(_("Edit this document's sections directly."))
	if not ai_enabled():
		frappe.throw(_("AI proposal drafts are not switched on. Edit the form instead."))
	changes = builder.apply_edit(doc, builder.parse_edit(doc, message))
	warnings = []
	if doc.flags.price_changed:
		warnings = price_new_proposal(doc)
	reply = (
		_("Done: {0}.").format("; ".join(changes))
		if changes
		else _("I couldn't match that to a change. Say it another way, or edit the form.")
	)
	log = builder.chat_log(doc.chat)
	now = str(now_datetime())
	log += [{"role": "presales", "text": message, "at": now}, {"role": "assistant", "text": reply, "at": now}]
	doc.chat = frappe.as_json(builder.chat_log(log))
	doc.save()
	return {"reply": reply, "changes": changes, "warnings": warnings}


def price_from_modules(doc, tax: str | None = None) -> None:
	"""The quotation's lines from the modules and the customisation days (builder.pricing_values),
	through the quotation builder, so the band and the approvals apply. `tax`: a tax template, ""
	for no tax, None for the one it has (a new quotation's default)."""
	values = builder.pricing_values(doc)
	if tax is not None:
		values["taxes_and_charges"] = tax
	save_pricing(doc, values)


def convert_quotation(doc, factor: float, tax: str | None = None) -> None:
	"""The quotation's own lines kept, in the proposal's new currency (`factor`) or with another
	`tax` (price_from_modules)."""
	from tbo_smart.api.finance.quotation import serialize_quotation

	current = serialize_quotation(frappe.get_doc("Quotation", doc.quotation))
	if tax is not None:
		if factor == 1 and tax == current["taxes_and_charges"]:
			return
		current["taxes_and_charges"] = tax
	kept = ("taxes_and_charges", "additional_discount_percentage", "commission", "terms")
	save_pricing(
		doc,
		{
			**{field: current[field] for field in kept},
			"items": [
				{**row, "price_list_rate": flt(row["price_list_rate"] * factor, 2)}
				for row in current["items"]
			],
		},
	)


def commercial_defaults(doc) -> dict:
	"""The company's default taxes (GST), the terms, the payment terms template and the validity
	set in TBO Smart Settings; a proposal's quotation is valid as long as the proposal is."""
	from tbo_smart.api.lead_quotation import new_quotation_defaults
	from tbo_smart.finance import get_default_company

	defaults = new_quotation_defaults(get_default_company())
	if kinds.of(doc).name == kinds.PROPOSAL and doc.valid_till:
		defaults["valid_till"] = doc.valid_till
	return defaults


def save_pricing(doc, values: dict) -> None:
	"""The pricing block: the lead's quotation, made or updated through the quotation builder
	(segment rates, band and approval apply). A quotation already sent is revised first, so the
	one the client had stays as it was."""
	from tbo_smart.api import lead_quotation

	require_draft(doc)
	require_priced(doc)
	quotation = doc.quotation if doc.quotation and frappe.db.exists("Quotation", doc.quotation) else None
	if not quotation and kinds.final_price(doc):
		# a final price's new ERPNext Quotation (a quotation document's, or a proposal's while the
		# proposal is the quotation) starts with the commercial defaults; given values win
		values = {**commercial_defaults(doc), **values}
	values = {
		**values,
		**builder.currency_values(doc),
		# None isn't a choice: ERPNext may still find a tax for the lead or the items
		"no_tax": values.get("taxes_and_charges") == "",
	}
	if quotation and frappe.db.get_value("Quotation", quotation, "docstatus") != 0:
		quotation = q.create_revision(frappe.get_doc("Quotation", quotation)).name
	saved = lead_quotation.save_quotation(doc.lead, values, quotation)
	if doc.quotation != saved["name"]:
		doc.quotation = saved["name"]
		doc.flags.proposal_workflow = True
		doc.save()
	tag_quotation(doc)


def tag_quotation(doc) -> None:
	"""The ERPNext Quotation names the client document it prices (`tbo_proposal`); ERPNext's
	mapper carries the field to the Sales Order and the Sales Invoice made from it, so accounts
	trace them back to the proposal the client accepted."""
	if doc.quotation and frappe.db.get_value("Quotation", doc.quotation, "tbo_proposal") != doc.name:
		frappe.db.set_value("Quotation", doc.quotation, "tbo_proposal", doc.name, update_modified=False)


def require_priced(doc) -> None:
	"""Only a proposal or a quotation is priced here; the documents after them show the price the
	client accepted."""
	if not kinds.of(doc).priced:
		frappe.throw(
			_("This document shows the price the client accepted. Change it through a revised proposal.")
			if kinds.proposal_is_quotation()
			else _("This document shows the price the client accepted. Change it through a new quotation.")
		)


def create_revision(doc):
	"""A new draft copied from this proposal with the next revision number in its family; it
	becomes the latest and gets its own link. The earlier ones stay as they were."""
	family = doc.proposal_family or doc.name
	# the family's first proposal's row lock: two revisions at once take the next numbers in turn
	frappe.db.get_value(DOCTYPE, family, "name", for_update=True)
	members = frappe.get_all(DOCTYPE, filters={"proposal_family": family}, fields=["name", "revision_no"])
	revision = frappe.copy_doc(doc)
	revision.prepared_by = frappe.session.user
	# its images are copied onto it once it has a name (proposal_media.copy_images)
	images = [row.image for row in revision.sections]
	for row in revision.sections:
		row.image = None
	revision.update(
		{
			"proposal_family": family,
			"revision_no": max([cint(row.revision_no) for row in members] + [cint(doc.revision_no)]) + 1,
			"is_latest": 1,
			"status": DRAFT,
			"valid_till": add_days(today(), validity_days()),
			**{field: None for field in TRACKING_FIELDS},
			"view_count": 0,
		}
	)
	revision.flags.proposal_workflow = True
	revision.insert()
	if any(images):
		for row, image in zip(revision.sections, images, strict=True):
			row.image = image
		media.copy_images(doc, revision)
		revision.save()
	for row in members:
		if row.name != revision.name:
			frappe.db.set_value(DOCTYPE, row.name, "is_latest", 0, update_modified=False)
	return revision


def delete_draft(doc) -> None:
	"""A draft deleted for good: one that went out (sent, viewed, accepted…) stays on the lead's
	record, and so does one a later document was made from. Its quotation goes with it when it is
	a draft no other version prices from; else it stays, pointing at the version that now prices
	from it. A deleted latest revision makes the one before it the latest again."""
	if doc.status != DRAFT:
		frappe.throw(
			_("Only a draft can be deleted. A proposal that is {0} stays on the lead's record.").format(
				_(doc.status)
			)
		)
	if frappe.db.exists(DOCTYPE, {"source_document": doc.name}):
		frappe.throw(_("A document was made from this one. Delete that first."))
	family, was_latest = doc.proposal_family, cint(doc.is_latest)
	drop_quotation(doc)
	frappe.delete_doc(DOCTYPE, doc.name, ignore_permissions=True)
	if family and was_latest:
		previous = frappe.get_all(
			DOCTYPE,
			or_filters={"proposal_family": family, "name": family},
			order_by="revision_no desc",
			pluck="name",
			limit=1,
		)
		if previous:
			frappe.db.set_value(DOCTYPE, previous[0], "is_latest", 1, update_modified=False)


def drop_quotation(doc) -> None:
	"""The draft's quotation unlinked from it, and deleted when it is a draft no other version
	prices from (anything else linking to it keeps it). A quotation that stays is pointed at
	the version now pricing from it by the draft's own delete (`release_quotations`)."""
	quotation = doc.quotation
	if not quotation or not frappe.db.exists("Quotation", quotation):
		return
	others = frappe.get_all(
		DOCTYPE,
		filters={"quotation": quotation, "name": ["!=", doc.name]},
		order_by="revision_no desc",
		pluck="name",
	)
	frappe.db.set_value(DOCTYPE, doc.name, "quotation", None, update_modified=False)
	if others or frappe.db.get_value("Quotation", quotation, "docstatus") != 0:
		return
	try:
		frappe.delete_doc("Quotation", quotation, ignore_permissions=True)
	except frappe.LinkExistsError:
		# an approval or another record points at it: it stays, unlinked
		pass


def changes_asked(doc) -> dict | None:
	"""On a draft revision: what the client asked to change on the version before it (its reason,
	who and when), so presales sees it while revising. None otherwise."""
	family = doc.proposal_family
	if doc.status != DRAFT or not family or cint(doc.revision_no) < 1:
		return None
	previous = frappe.get_all(
		DOCTYPE,
		filters={"revision_no": ("<", cint(doc.revision_no))},
		or_filters={"proposal_family": family, "name": family},
		fields=["name", "status", "decline_reason", "decided_by_name", "decided_on"],
		order_by="revision_no desc",
		limit=1,
	)
	if not previous or previous[0].status != DECLINED:
		return None
	row = previous[0]
	return {"name": row.name, "reason": row.decline_reason, "by": row.decided_by_name, "on": row.decided_on}


def revisions(doc) -> list[dict]:
	return frappe.get_all(
		DOCTYPE,
		filters={"proposal_family": doc.proposal_family or doc.name},
		fields=["name", "revision_no", "status", "is_latest", "sent_on", "modified"],
		order_by="revision_no asc",
	)


# ---------- sending ----------


def public_url(doc, preview: bool = False) -> str:
	return get_url(f"/proposal/{doc.public_token}" + ("?preview=1" if preview else ""))


def send_blockers(doc, by_email: bool = True) -> list[str]:
	"""Why the proposal can't be sent now, in words for the salesperson; empty when it can."""
	from tbo_smart.quotation_control import QuotationControl
	from tbo_smart.tbo_smart.doctype.tbo_quotation_approval_settings.tbo_quotation_approval_settings import (
		format_limit,
	)

	reasons = []
	if not cint(doc.is_latest):
		reasons.append(_("Only the latest revision can be sent."))
	if doc.status not in (DRAFT, *WITH_CLIENT):
		reasons.append(_("A proposal that is {0} can't be sent.").format(_(doc.status)))
	if not doc.sections:
		reasons.append(_("Add at least one block."))
	if doc.valid_till and getdate(doc.valid_till) < getdate(today()):
		reasons.append(_("Its validity has passed. Set a new valid till date."))
	if by_email and not has_outgoing_email():
		reasons.append(_("The ERP site has no outgoing email account yet. Ask an admin to set one up."))
	spec = kinds.of(doc)
	if spec.questionnaire:
		from tbo_smart.lead_pipeline.brd import unapplied

		if unapplied(doc):
			reasons.append(_("The client sent new answers. Update the document from them first."))
	if spec.dated and not doc.get("start_date"):
		reasons.append(_("Set the project's start date: the timeline's dates follow from it."))
	if spec.shows_price:
		return reasons + accepted_price_blockers(doc)
	if not doc.quotation:
		if spec.name == kinds.QUOTATION:
			reasons.append(_("Price the quotation first."))
		elif kinds.final_price(doc):
			# the proposal is the quotation: the client accepts its price, so it needs one
			reasons.append(_("Price the proposal first."))
		return reasons
	quotation = frappe.get_doc("Quotation", doc.quotation)
	if quotation.docstatus == 2 or quotation.get("tbo_quote_status") in q.CLOSED:
		reasons.append(
			_("Its quotation {0} is {1}. Price it again.").format(
				quotation.name, _(quotation.get("tbo_quote_status") or "Cancelled")
			)
		)
	elif price_expired(quotation):
		reasons.append(
			_("Its quotation {0} was valid till {1}. Price it again.").format(
				quotation.name, frappe.utils.formatdate(quotation.valid_till)
			)
		)
	elif quotation.docstatus == 0:
		for kind, percent, limit in QuotationControl(quotation).uncovered():
			waiting = q.draft_status(quotation) == q.PENDING
			reasons.append(
				(
					_("The pricing's {0} of {1}% is waiting for approval (your limit is {2}).")
					if waiting
					else _(
						"The pricing's {0} of {1}% is above your limit ({2}). Request approval, or bring it within the limit."
					)
				).format(_(kind).lower(), percent, format_limit(limit))
			)
	return reasons


def accepted_price_blockers(doc) -> list[str]:
	"""A document after the price shows the price the client accepted: it needs that quotation (the
	accepted proposal's, while the proposal is the quotation), still accepted."""
	if not doc.quotation and not kinds.priced_lineage(doc):
		# no priced document before it (the proposal skipped, or the chain started here): it states
		# no price, so there is no accepted one to wait for
		return []
	status = frappe.db.get_value("Quotation", doc.quotation, "tbo_quote_status") if doc.quotation else None
	if status == q.ACCEPTED:
		return []
	if kinds.proposal_is_quotation():
		return [_("It needs the client's accepted price. Revise the proposal and have it accepted first.")]
	return [_("It needs the client's accepted quotation. Make a new quotation and have it accepted first.")]


def has_outgoing_email() -> bool:
	"""An email account the ERP site sends a lead's email from."""
	from frappe.email.doctype.email_account.email_account import EmailAccount

	return bool(EmailAccount.find_outgoing(match_by_doctype="Lead"))


def send(
	doc,
	recipients: str | None = None,
	message: str | None = None,
	attach_pdf: bool = False,
	cc: str | None = None,
	subject: str | None = None,
) -> None:
	"""Email the client the link (and with `attach_pdf` the PDF), copying `cc` (comma-separated),
	under `subject` (blank: the document type's own), recorded as a Communication on the lead.
	The quotation goes out with it (quotations.mark_sent: submitted, Sent to Client, the lead to
	Proposal Sent and a follow-up); without one the lead moves to Proposal Sent."""
	refuse_while_blocked(doc)
	lead = frappe.db.get_value("Lead", doc.lead, ["email_id", "lead_name", "company_name"], as_dict=True)
	to = (recipients or lead.email_id or "").strip()
	if not to:
		frappe.throw(_("The lead has no email. Give the address to send it to."))
	release(doc, "Email", to)
	email(doc, lead, to, message, attach_pdf, (cc or "").strip() or None, subject)


def share(doc) -> str:
	"""The client's link without an email: the proposal goes out exactly as Send does (refused
	while anything blocks it, the quotation sent, the content fixed) and its link opens for the
	client. Until then a draft's link shows nothing (docs/proposals.md §6). Returns the link."""
	if doc.status not in WITH_CLIENT:
		refuse_while_blocked(doc, by_email=False)
		release(doc, "Manual", None)
	return public_url(doc)


def refuse_while_blocked(doc, by_email: bool = True) -> None:
	reasons = send_blockers(doc, by_email)
	if reasons:
		frappe.throw("<br>".join(escape_html(reason) for reason in reasons), title=_("Not sent"))


def release(doc, via: str, to: str | None) -> None:
	"""The proposal goes to the client: its quotation goes out with it (or the lead moves to
	Proposal Sent), it becomes Sent, and the uploads it doesn't show are deleted."""
	if kinds.of(doc).priced:
		send_price(doc, via)
	if doc.status == DRAFT:
		doc.status = SENT
	doc.sent_on = now_datetime()
	doc.ready_on = doc.ready_on or doc.sent_on
	doc.sent_to = to or doc.sent_to
	doc.valid_till = doc.valid_till or add_days(today(), validity_days())
	doc.flags.proposal_workflow = True
	doc.save()
	media.drop_unused_images(doc)
	from tbo_smart.lead_pipeline import document_steps

	# going out means the step is done after all, if it was skipped
	document_steps.clear(doc.lead, kinds.of(doc).name)
	noun = kinds.words(kinds.of(doc).name)["noun"]
	tell_owner(
		doc,
		(_("{0} sent the {1} {2} to {3}") if to else _("{0} shared the {1} {2}")).format(
			frappe.utils.get_fullname(frappe.session.user), noun, doc.title, to
		),
	)


def send_price(doc, via: str) -> None:
	"""A priced document's quotation goes out with it; a proposal without one moves the lead."""
	if doc.quotation:
		tag_quotation(doc)
		quotation = frappe.get_doc("Quotation", doc.quotation)
		if quotation.get("tbo_quote_status") not in q.WITH_CLIENT:
			q.mark_sent(quotation, via)
	else:
		advance_lead(doc.lead, PROPOSAL_SENT, _("proposal {0} sent").format(doc.name))


def email(
	doc,
	lead,
	to: str,
	message: str | None,
	attach_pdf: bool,
	cc: str | None = None,
	subject: str | None = None,
) -> None:
	from frappe.core.doctype.communication.email import make

	company = frappe.db.get_value("Company", frappe.defaults.get_global_default("company"), "company_name")
	said = kinds.words(kinds.of(doc).name)
	greeting = _("Dear {0},").format(lead.lead_name or lead.company_name)
	text = (message or "").strip() or "\n\n".join([greeting, said["email_intro"]])
	paragraphs = "".join(
		f"<p>{escape_html(part).replace(chr(10), '<br>')}</p>" for part in text.split("\n\n")
	)
	link = public_url(doc)
	content = (
		f'{paragraphs}<p><a href="{link}">{escape_html(said["read_link"].format(doc.title))}</a></p>'
		f"<p>{escape_html(link)}</p>"
	)
	attachments = [{"fname": pdf_file_name(doc), "fcontent": render_pdf(doc)}] if attach_pdf else None
	make(
		doctype="Lead",
		name=doc.lead,
		recipients=to,
		cc=cc,
		subject=" ".join((subject or "").split())[:MAX_SUBJECT]
		or (said["subject"].format(company) if company else doc.title),
		content=content,
		send_email=1,
		attachments=attachments,
	)


def email_template() -> dict:
	"""TBO Smart Settings → the subject and message a proposal's Send starts with, placeholders
	({client}, {contact}, {title}, {my_name}) unfilled: the hub fills them in. Blank: the
	standard wording."""
	return {
		"subject": setting("proposal_email_subject") or "",
		"message": setting("proposal_email_message") or "",
	}


def save_email_template(subject: str | None, message: str | None) -> None:
	"""The team's one template, which anyone who edits leads may change (the owner's request
	of 2026-12-08: salespeople, not only the preset editors)."""
	if not frappe.has_permission("Lead", "write"):
		frappe.throw(_("Only people who edit leads may change the proposal email."), frappe.PermissionError)
	subject = " ".join((subject or "").split())
	message = (message or "").strip()
	if len(subject) > MAX_SUBJECT:
		frappe.throw(_("Keep the subject to {0} characters.").format(MAX_SUBJECT))
	if len(message) > MAX_EMAIL_MESSAGE:
		frappe.throw(_("Keep the message to {0} characters.").format(MAX_EMAIL_MESSAGE))
	frappe.db.set_single_value(
		"TBO Smart Settings",
		{"proposal_email_subject": subject or None, "proposal_email_message": message or None},
	)
	# a cached settings document saved later must not write the old values back
	frappe.clear_document_cache("TBO Smart Settings", "TBO Smart Settings")


# ---------- the client's page ----------


def by_token(token: str | None):
	"""The proposal behind a link, or None (a malformed or unknown token)."""
	if not isinstance(token, str) or not TOKEN.match(token):
		return None
	name = frappe.db.get_value(DOCTYPE, {"public_token": token}, "name")
	return frappe.get_doc(DOCTYPE, name) if name else None


def public_doc(token: str | None, preview: bool = False):
	"""The proposal a client may read: sent (or decided), or any revision in preview."""
	doc = by_token(token)
	if not doc or not proposals_enabled() or (doc.status == DRAFT and not preview):
		return None
	return doc


@contextmanager
def as_system():
	"""The client is Guest; their accept or decline moves the lead as a system action."""
	user = frappe.session.user
	frappe.set_user("Administrator")  # the token was checked; the pipeline moves - nosemgrep
	try:
		yield
	finally:
		frappe.set_user(user)  # back to the guest - nosemgrep


def record_view(doc) -> None:
	"""One more view; the first moves Sent to Viewed (and its quotation to Viewed /
	Acknowledged) and tells the lead's owner."""
	# under the row lock, so two views at once both count and neither undoes an answer
	locked = frappe.db.get_value(DOCTYPE, doc.name, ["status", "view_count"], as_dict=True, for_update=True)
	if locked.status not in WITH_CLIENT:
		return
	values = {"view_count": cint(locked.view_count) + 1, "last_viewed_on": now_datetime()}
	first = locked.status == SENT
	if first:
		values.update({"status": VIEWED, "first_viewed_on": values["last_viewed_on"]})
	frappe.db.set_value(DOCTYPE, doc.name, values, update_modified=False)
	doc.update(values)
	if not first:
		return
	with as_system():
		quotation = quotation_with_client(doc) if kinds.of(doc).priced else None
		if quotation and quotation.tbo_quote_status == q.SENT:
			q.set_status(quotation, q.VIEWED, _("opened proposal {0}").format(doc.name))
		noun = kinds.words(kinds.of(doc).name)["noun"]
		tell_owner(doc, _("{0} opened the {1} {2}").format(client_name(doc), noun, doc.title))


def decide(
	doc,
	accept: bool,
	name: str | None,
	email_address: str | None,
	reason: str | None = None,
	designation: str | None = None,
) -> None:
	"""The client accepts (signs) or declines. Once decided it stays so: the same answer again
	changes nothing, the other one is refused. Accepting a priced document moves its quotation to
	Accepted (the lead to Closed – Won, which makes its deal) or, without a quotation, the lead
	itself; a document signed with a designation (the agreement) needs it."""
	target = ACCEPTED if accept else DECLINED
	# read under the row lock: a revision or another answer at the same moment is seen
	locked = frappe.db.get_value(
		DOCTYPE, doc.name, ["status", "is_latest", "valid_till", "quotation"], as_dict=True, for_update=True
	)
	doc.update(locked)
	status = locked.status
	if status == target:
		return
	if status in (ACCEPTED, DECLINED):
		frappe.throw(_("This proposal was already {0}.").format(_(status).lower()))
	if status not in WITH_CLIENT or not cint(locked.is_latest):
		frappe.throw(_("This proposal can't be answered any more. Ask us for the latest one."))
	if locked.valid_till and getdate(locked.valid_till) < getdate(today()):
		frappe.throw(_("This proposal has expired. Ask us for a new one."))
	spec = kinds.of(doc)
	if spec.priced and price_unavailable(doc):
		# its price has expired or was withdrawn: there is nothing left to accept or decline
		frappe.throw(_("The price in this proposal is no longer valid. Ask us for a new one."))
	name = clean(name, MAX_HEADING)
	email_address = clean(email_address, MAX_HEADING)
	designation = clean(designation, MAX_HEADING)
	if accept and not (name and email_address):
		frappe.throw(_("Type your name and email to accept."))
	if accept and spec.signature and not designation:
		frappe.throw(_("Type your designation to sign."))
	if email_address:
		frappe.utils.validate_email_address(email_address, throw=True)
	values = {
		"status": target,
		"decided_on": now_datetime(),
		"decided_by_name": name or None,
		"decided_by_email": email_address or None,
		"decided_by_designation": (designation or None) if accept else None,
		"decline_reason": None if accept else (clean(reason, MAX_REASON) or None),
	}
	who = name or email_address or client_name(doc)
	noun = kinds.words(spec.name)["noun"]
	# the line reads the answer (its reason), so the doc carries it before the line is written
	doc.update(values)
	record_decision(doc, spec, accept, values, decision_line(spec, accept, who, noun, doc))


def record_decision(doc, spec, accept: bool, values: dict, line: str) -> None:
	"""Save the answer, move the pipeline for a priced document, say it on the lead, and queue the
	next document as a draft (accepted) or the revision (changes asked), made in the background as
	the lead's owner once this answer is saved."""
	frappe.db.set_value(DOCTYPE, doc.name, values)
	doc.update(values)
	with as_system():
		if spec.priced:
			move_pipeline(doc, accept)
	if frappe.session.user == "Guest":
		with as_system():
			tell_owner(doc, line)
	else:
		# a person recorded it: the owner hears unless it was them
		tell_owner(doc, line)
	frappe.enqueue(
		"tbo_smart.lead_pipeline.client_documents.after_decision",
		name=doc.name,
		accepted=accept,
		enqueue_after_commit=True,
	)


def accept_for_client(doc, note: str) -> None:
	"""The client accepted the proposal outside its page (by email, on a call, a signed copy) and a
	person records it, saying how (required): it is Accepted as if the client had pressed Accept,
	with the same pipeline move (its quotation Accepted, or the lead Closed – Won) and the next
	document prepared. Who may as for skipping a step (the caller checks); refused once decided,
	for an older version, past its validity or its price. Accepted stays: only a revision changes
	it."""
	if kinds.of(doc).name != kinds.PROPOSAL:
		frappe.throw(_("Only a proposal can be marked accepted here."))
	note = clean(note, MAX_REASON)
	if not note:
		frappe.throw(_("Say how the client accepted, in a few words."))
	locked = frappe.db.get_value(
		DOCTYPE, doc.name, ["status", "is_latest", "valid_till", "quotation"], as_dict=True, for_update=True
	)
	doc.update(locked)
	if locked.status == ACCEPTED:
		frappe.throw(_("This proposal is already accepted."))
	if locked.status not in WITH_CLIENT:
		frappe.throw(
			_("Only a proposal that was sent can be marked accepted. This one is {0}.").format(
				_(locked.status).lower()
			)
		)
	if not cint(locked.is_latest):
		frappe.throw(_("This is an older version. Open the latest one to mark it accepted."))
	if locked.valid_till and getdate(locked.valid_till) < getdate(today()):
		frappe.throw(_("This proposal has expired. Revise it and send the new version."))
	spec = kinds.of(doc)
	if spec.priced and price_unavailable(doc):
		frappe.throw(_("The price in this proposal is no longer valid. Revise it and send the new version."))
	values = {
		"status": ACCEPTED,
		"decided_on": now_datetime(),
		# the person the proposal is for, as the page would have asked them
		"decided_by_name": contact_name(doc) or client_name(doc),
		"decided_by_email": None,
		"decided_by_designation": None,
		"decline_reason": None,
		"accepted_by_user": frappe.session.user,
		"acceptance_note": note,
	}
	line = _("{0} marked the proposal {1} accepted: {2}").format(
		frappe.utils.get_fullname(frappe.session.user), doc.title, note
	)
	record_decision(doc, spec, True, values, line)


def decision_line(spec, accept: bool, who: str, noun: str, doc) -> str:
	"""The client's answer on the lead's timeline, in the type's words."""
	if not accept and spec.name in kinds.REVISED_ON_CHANGES:
		line = _("{0} asked for changes to the {1} {2}").format(who, noun, doc.title)
		return f"{line}: {doc.decline_reason}" if doc.decline_reason else line
	if not accept:
		return _("{0} declined the {1} {2}").format(who, noun, doc.title)
	if spec.signature:
		return _("{0} signed the {1} {2}").format(who, noun, doc.title)
	if spec.accepted_as == "Approved":
		return _("{0} approved the {1} {2}").format(who, noun, doc.title)
	return _("{0} accepted the {1} {2}").format(who, noun, doc.title)


def move_pipeline(doc, accept: bool) -> None:
	quotation = quotation_with_client(doc)
	note = _("on proposal {0}").format(doc.name)
	if accept:
		if quotation:
			q.set_status(quotation, q.ACCEPTED, note)
		else:
			advance_lead(doc.lead, CLOSED_WON, _("proposal {0} accepted").format(doc.name))
	elif quotation:
		q.set_status(quotation, q.REJECTED, doc.decline_reason or _("declined proposal {0}").format(doc.name))


def quotation_with_client(doc):
	"""The proposal's quotation while it is with the client and its price still valid (the
	nightly expiry may not have run yet)."""
	if not doc.quotation or not frappe.db.exists("Quotation", doc.quotation):
		return None
	quotation = frappe.get_doc("Quotation", doc.quotation)
	if quotation.get("tbo_quote_status") not in q.WITH_CLIENT or price_expired(quotation):
		return None
	return quotation


def price_unavailable(doc) -> bool:
	"""The proposal is priced, but its quotation is no longer with the client or valid."""
	return bool(doc.quotation) and not quotation_with_client(doc)


def price_expired(quotation) -> bool:
	return bool(quotation.valid_till and getdate(quotation.valid_till) < getdate(today()))


def client_name(doc) -> str:
	label = frappe.db.get_value("Lead", doc.lead, ["company_name", "lead_name"], as_dict=True)
	return label.company_name or label.lead_name


def contact_name(doc) -> str | None:
	"""The person the proposal is prepared for, when the client is a company."""
	label = frappe.db.get_value("Lead", doc.lead, ["company_name", "lead_name"], as_dict=True)
	return label.lead_name if label.company_name and label.lead_name != label.company_name else None


def tell_owner(doc, subject: str) -> None:
	tell_lead_owner(doc.lead, subject)


def tell_lead_owner(lead: str, subject: str, always: bool = False) -> None:
	"""A timeline comment on the lead and an in-app note (and push) to its owner, unless the owner
	is the one who did it (the client's answers run as Administrator, so the owner hears of them)
	and not `always` (work done for them in the background)."""
	from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification

	frappe.get_doc("Lead", lead).add_comment("Info", subject)
	owner = frappe.db.get_value("Lead", lead, "lead_owner")
	if owner and (always or owner != frappe.session.user):
		enqueue_create_notification(
			[owner],
			{
				"type": "Alert",
				"document_type": "Lead",
				"document_name": lead,
				"subject": subject,
				"from_user": frappe.session.user if frappe.session.user != "Guest" else "Administrator",
			},
		)


def expire_proposals() -> int:
	"""Daily: proposals still with the client after their valid till date expire."""
	if not proposals_enabled():
		return 0
	names = frappe.get_all(
		DOCTYPE,
		filters={"status": ("in", WITH_CLIENT), "valid_till": ("<", today())},
		pluck="name",
	)
	for name in names:
		frappe.db.set_value(DOCTYPE, name, "status", EXPIRED)
	return len(names)


# ---------- what the client sees ----------


def page_context(doc, preview: bool = False, pdf: bool = False) -> dict:
	"""Everything the page and the PDF show, and nothing else: the cover, the contents, the
	numbered sections in their parts with their images, tables and diagrams, the letter head, the
	quotation's lines and totals, and the acceptance block (the accepter's email masked). No other emails, notes, owners or internal
	names. In the PDF the images are data URIs."""
	company = (
		frappe.db.get_value(
			"Company",
			frappe.db.get_value("Quotation", doc.quotation, "company")
			if doc.quotation
			else frappe.defaults.get_global_default("company"),
			["company_name", "company_logo"],
			as_dict=True,
		)
		or frappe._dict()
	)
	spec = kinds.of(doc)
	expired = bool(doc.valid_till and getdate(doc.valid_till) < getdate(today()))
	pricing = pricing_table(doc.quotation) if doc.quotation else None
	price_gone = spec.priced and doc.status in WITH_CLIENT and price_unavailable(doc)
	blocks = numbered_blocks(doc, pricing, pdf)
	if pricing:
		pricing["breakdown"] = investment_breakdown(pricing, doc.get("pricing_mode") == "Consolidated")
	letter_head = media.letter_head_context(doc, pdf)
	logo = get_url(company.company_logo) if (company.company_logo or "").startswith("/files/") else None
	cover = next((row for row in doc.sections if row.section_type == "Cover" and cint(row.enabled)), None)
	context = {
		"title": doc.title,
		"theme": "ivory",
		"client": client_name(doc),
		"company": company.company_name,
		"logo": logo,
		"share": share_card(doc, company.company_name, logo, letter_head),
		"words": kinds.words(spec.name),
		"signature": spec.signature,
		"valid_till": frappe.utils.formatdate(doc.valid_till, "d MMMM yyyy") if doc.valid_till else None,
		"revision": cint(doc.revision_no),
		"cover": {
			"shown": bool(cover),
			"solution": doc.get("solution_type")
			if spec.name == kinds.PROPOSAL
			else kinds.words(spec.name)["kicker"],
			"tagline": text_parts(cover.body) if cover else [],
			"image": media.image_payload(doc, cover, pdf) if cover else None,
			"prepared_by": frappe.utils.get_fullname(doc.prepared_by) if doc.get("prepared_by") else None,
			"contact": contact_name(doc),
			"date": frappe.utils.formatdate(doc.sent_on or doc.creation, "d MMMM yyyy"),
			"reference": doc.name if spec.name != kinds.PROPOSAL else None,
			"version": cint(doc.revision_no) + 1,
		},
		"toc": table_of_contents(blocks) if spec.contents else [],
		"glance": at_a_glance(doc, blocks, pricing) if spec.name == kinds.PROPOSAL else [],
		"status": doc.status,
		"preview": preview,
		"superseded": not cint(doc.is_latest),
		"can_decide": not preview
		and doc.status in WITH_CLIENT
		and cint(doc.is_latest)
		and not expired
		and not price_gone,
		"price_unavailable": price_gone,
		"expired": expired or doc.status == EXPIRED,
		"decided_by": doc.decided_by_name,
		"decided_on": frappe.utils.formatdate(doc.decided_on, "d MMMM yyyy") if doc.decided_on else None,
		"letter_head": letter_head,
		"fonts": media.font_faces(pdf),
		"page": pdf_page(letter_head) if pdf else None,
		"blocks": blocks,
		"pricing": pricing,
		"consolidated": doc.get("pricing_mode") == "Consolidated",
		"included": [row.module_name for row in doc.get("modules") or []],
		"acceptance": {
			"client": client_name(doc),
			"name": doc.decided_by_name,
			"designation": doc.get("decided_by_designation") if doc.status == ACCEPTED else None,
			"email": masked_email(doc.decided_by_email) if doc.status == ACCEPTED else None,
			"date": frappe.utils.formatdate(doc.decided_on, "d MMMM yyyy")
			if doc.status == ACCEPTED and doc.decided_on
			else None,
			"accepted": doc.status == ACCEPTED,
			"our_company": company.company_name,
			"our_signatory": frappe.utils.get_fullname(doc.prepared_by) if doc.get("prepared_by") else None,
		},
		"token": doc.public_token,
	}
	return riyals_by_code(context, riyal_sign())


def riyal_sign() -> re.Pattern:
	"""The riyal's sign, U+20C1 or the Arabic letters its Currency has: neither is in the bundled
	font, and the PDF printed a box."""
	symbol = frappe.db.get_value("Currency", "SAR", "symbol") or ""
	signs = {"\u20c1"} if symbol.isascii() else {"\u20c1", symbol}
	return re.compile(rf"(?:{'|'.join(map(re.escape, sorted(signs)))})\s*")


def riyals_by_code(value, sign: re.Pattern):
	"""`value` (the page's context) with "SAR" for the riyal's sign in every text of it, so the
	amounts saved in a section are covered too."""
	if isinstance(value, dict):
		return {key: riyals_by_code(item, sign) for key, item in value.items()}
	if isinstance(value, list):
		return [riyals_by_code(item, sign) for item in value]
	return sign.sub("SAR ", value) if isinstance(value, str) and sign.search(value) else value


BUNDLED_ICON = "/assets/tbo_smart/images/tbo-proposal-icon"


def share_card(doc, company: str | None, logo: str | None, letter_head: dict | None) -> dict:
	"""The tab icon, and what a shared link shows (WhatsApp, mail): the title and the client's
	name only, never a price or the proposal's text. The icon is Website Settings' favicon, else
	its app logo or the company logo, else the bundled TBO icon."""
	website = [frappe.db.get_single_value("Website Settings", field) for field in ("favicon", "app_logo")]
	public = [url for url in website if (url or "").startswith("/files/")]
	icon = get_url(public[0]) if public else logo or get_url(f"{BUNDLED_ICON}.svg")
	header = (letter_head or {}).get("header") or {}
	brand = company or _("Team Back Office")
	return {
		"brand": brand,
		"title": f"{doc.title} · {brand}",
		"description": kinds.words(kinds.of(doc).name)["for"].format(client_name(doc), brand),
		"icon": icon,
		"touch_icon": logo or get_url(f"{BUNDLED_ICON}.png"),
		"image": header.get("image")
		if (header.get("image") or "").startswith("http")
		else logo or get_url(f"{BUNDLED_ICON}.png"),
		"url": public_url(doc),
	}


def masked_email(email: str | None) -> str | None:
	"""Who accepted, without showing their address to everyone with the link: a•••@client.example."""
	local, at, domain = (email or "").partition("@")
	return f"{local[:1]}•••@{domain}" if at and local else None


def numbered_blocks(doc, pricing, pdf: bool) -> list[dict]:
	"""The sections the client sees, in order: on, not empty (the pricing and acceptance always),
	numbered 1, 2, … after the cover, their subheadings 1.1, 1.2, …, each part's title before its
	first section."""
	blocks, number, part = [], 0, None
	part_of = kinds.of(doc).part_of
	for row in doc.sections:
		if not cint(row.enabled) or row.section_type == "Cover":
			continue
		block = page_block(doc, row, pdf, pricing)
		always = row.section_type == ACCEPTANCE or (row.section_type == PRICING and pricing)
		if not (block["parts"] or block["image"] or always):
			continue
		# a custom or image block stays in the part it is placed in
		new_part = part_of.get(row.section_type) or part
		block["part"] = _(new_part) if new_part and new_part != part else None
		part = new_part or part
		if not block["heading_hidden"]:
			number += 1
			block["number"] = number
			sub = 0
			for item in block["parts"]:
				if item["kind"] == "heading":
					sub += 1
					item["number"] = f"{number}.{sub}"
		blocks.append(block)
	return blocks


def table_of_contents(blocks: list[dict]) -> list[dict]:
	"""[{part, items: [{number, heading}]}] for the contents page."""
	toc = []
	for block in blocks:
		if not block.get("number"):
			continue
		if block["part"] or not toc:
			toc.append({"part": block["part"], "items": []})
		toc[-1]["items"].append({"number": block["number"], "heading": block["heading"]})
	return toc


def page_block(doc, row, pdf: bool, pricing: dict | None = None) -> dict:
	parts = text_parts(row.body) if row.section_type != "Image" else []
	block = {
		"type": row.section_type,
		"heading": row.heading or _(kinds.of(doc).headings.get(row.section_type, row.section_type)),
		# an Image block without a heading of its own names itself for screen readers only
		"heading_hidden": row.section_type == "Image" and not row.heading,
		"parts": parts,
		"image": media.image_payload(doc, row, pdf),
		"number": None,
	}
	for part in parts:
		# an ID column (the SRS's FR numbers) never wraps
		if part["kind"] == "table" and part["header"] and part["header"][0] == _("ID"):
			part["ids"] = True
	block["parts"] = parts = draw_parts(parts, row.section_type)
	if row.section_type == "Project Timeline":
		block["timeline"] = timeline(parts)
	elif row.section_type == "Modules & Features":
		block["modules"] = module_cards(parts, doc)
		block["effort"] = sum(card["days"] for card in block["modules"] or [])
	elif row.section_type == "Payment Terms":
		add_payment_amounts(parts, pricing)
		block["milestones"] = milestones(parts)
		block["milestones_total"] = pricing["grand_total"] if pricing and block["milestones"] else None
	elif row.section_type == "Implementation Plan":
		block["phases"] = phases(parts)
	elif row.section_type == "AMC":
		block["amc"] = amc_plans(parts, builder.scoping_answers(doc.scoping, doc.solution_type)["amc_plan"])
		block["free_months"] = free_support_months(doc) if block["amc"] else None
	return block


def first_table(parts: list[dict]) -> dict | None:
	return next((part for part in parts if part["kind"] == "table"), None)


def timeline(parts: list[dict]) -> dict | None:
	"""The phases table ("phase | days") as bars, each starting where the one before ends."""
	found = first_table(parts)
	if not found:
		return None
	rows = [(cells[0], flt(cells[1])) for cells in found["rows"] if len(cells) > 1 and flt(cells[1]) > 0]
	total = sum(weeks for _name, weeks in rows)
	if not total:
		return None
	bars, start = [], 0.0
	for name, weeks in rows:
		bars.append(
			{
				"phase": name,
				"length": f"{weeks:g}",
				"left": round(start / total * 100, 2),
				"width": round(weeks / total * 100, 2),
			}
		)
		start += weeks
	# a dated timeline (the agreement's) keeps its table under the bars: the dates are in it
	found["hidden"] = len(found["header"]) <= 2
	# the unit is the table's own ("days" in the timeline templates, "weeks" in older proposals)
	return {"bars": bars, "total": f"{total:g}", "unit": found["header"][1]}


def module_cards(parts: list[dict], doc=None) -> list[dict] | None:
	"""The modules table ("module | fit | what it covers | key features") as cards: the module
	map, each with its effort in days (a bar against the largest) and, when the proposal spans
	more than one app (ERPNext, the mobile app, the website), grouped and labelled by app."""
	found = first_table(parts)
	if not found or len(found["header"]) < 2:
		return None
	found["hidden"] = True

	def cell(cells, index):
		value = cells[index].strip() if len(cells) > index else ""
		return "" if value == "–" else value

	features_at = 3 if len(found["header"]) > 3 else 2
	cards = [
		{
			"name": cell(cells, 0),
			"fit": cell(cells, 1),
			"description": cell(cells, 2) if features_at == 3 else "",
			"features": [item.strip() for item in cell(cells, features_at).split(";") if item.strip()],
		}
		for cells in found["rows"]
	]
	days = {row.module_name: flt(row.effort_days) for row in (doc.get("modules") if doc else None) or []}
	most = max(days.values(), default=0)
	for index, card in enumerate(cards):
		card["tone"] = tone(index)
		card["days"] = days.get(card["name"], 0)
		card["bar"] = round(card["days"] / most * 100, 2) if most else 0
	groups = builder.app_groups([card["name"] for card in cards])
	if len(groups) > 1:
		labels = {"main": app_label(doc), "mobile": _("Mobile app"), "website": _("Website")}
		order = {name: index for index, (_key, names) in enumerate(groups) for name in names}
		app = {name: labels[key] for key, names in groups for name in names}
		cards.sort(key=lambda card: order[card["name"]])
		for card in cards:
			card["app"] = app[card["name"]]
	return cards


def app_label(doc) -> str:
	"""What the modules other than the mobile app and the website are grouped as."""
	solution = (doc.get("solution_type") if doc else "") or ""
	return _("ERPNext") if "ERPNext" in solution else _("Modules")


AMC_INCLUDED = {"yes", "✓", "included"}


def amc_plans(parts: list[dict], recommended: str | None) -> list[dict] | None:
	"""The AMC table ("what you get | plan…", the yearly fee its last row) as a card a plan, side
	by side: its yearly fee and what it includes ("–" not included; "Yes" included, no detail),
	the recommended plan marked."""
	found = first_table(parts)
	if not found or len(found["header"]) < 2 or not found["rows"]:
		return None
	found["hidden"] = True
	rows = found["rows"]
	fees = rows[-1] if rows[-1] and rows[-1][0].strip() == _("Yearly fee") else None
	features = rows[:-1] if fees else rows

	def cell(cells, index):
		return cells[index].strip() if len(cells) > index else ""

	plans = []
	for index, name in enumerate(found["header"][1:], start=1):
		included = []
		for cells in features:
			value = cell(cells, index)
			on = value not in ("", "–", "-")
			included.append(
				{
					"label": cell(cells, 0),
					"on": on,
					"detail": value if on and value.casefold() not in AMC_INCLUDED else "",
				}
			)
		plans.append(
			{
				"name": name,
				"fee": cell(fees, index) if fees else "",
				"recommended": bool(recommended) and name == recommended,
				"included": sum(1 for f in included if f["on"]),
				"features": included,
			}
		)
	return plans


def add_payment_amounts(parts: list[dict], pricing: dict | None) -> None:
	"""Each milestone's amount from its share of the total ("milestone | 30%")."""
	found = first_table(parts)
	if not found or not pricing:
		return
	found["header"] = [*found["header"][:2], _("Amount")]
	for cells in found["rows"]:
		share = flt(str(cells[1] if len(cells) > 1 else 0).replace("%", ""))
		cells[2:] = [builder.money(pricing["grand_total_value"] * share / 100, pricing["currency"])]
	found["numeric"] = True


TONES = 4


def tone(index: int) -> str:
	"""The accent a card, tile or step takes, in turn: teal, green, orange, red (the TBO palette)."""
	return f"t{index % TONES}"


FIGURE = "Figure"
NUMBERED = ("Out of Scope", "Assumptions")
SHORT_TEXT = 240


def draw_parts(parts: list[dict], section_type: str) -> list[dict]:
	"""The parts drawn as graphics where their shape allows: a "Figure | label | detail" table as
	big-number tiles; two or more short subsections in a row (a heading and one short paragraph)
	as a grid of cards; the deliverables as cards; out of scope and assumptions as numbered rows
	with their lead words in bold."""
	drawn: list[dict] = []
	index = 0
	while index < len(parts):
		part = parts[index]
		if part["kind"] == "table" and part["header"] and part["header"][0].strip() in (FIGURE, _(FIGURE)):
			drawn.append(stat_tiles(part))
		elif short_subsection(parts, index):
			cards = []
			while short_subsection(parts, index):
				cards.append({"title": parts[index]["text"], "text": " ".join(parts[index + 1]["lines"])})
				index += 2
			if len(cards) > 1:
				drawn.append({"kind": "cards", "items": toned(cards)})
			else:
				drawn.extend(parts[index - 2 : index])
			continue
		elif part["kind"] == "list" and section_type == "Deliverables":
			drawn.append({"kind": "cards", "items": toned([lead_and_text(item) for item in part["items"]])})
		elif part["kind"] == "list" and section_type in NUMBERED:
			drawn.append(
				{
					"kind": "numbered",
					"items": [
						{"number": n, **lead_and_text(item)} for n, item in enumerate(part["items"], 1)
					],
				}
			)
		else:
			drawn.append(part)
		index += 1
	return drawn


def short_subsection(parts: list[dict], index: int) -> bool:
	return (
		index + 1 < len(parts)
		and parts[index]["kind"] == "heading"
		and parts[index + 1]["kind"] == "text"
		and len(" ".join(parts[index + 1]["lines"])) <= SHORT_TEXT
		# what comes next starts something else: a heading, or a callout (always its own box)
		and (index + 2 >= len(parts) or parts[index + 2]["kind"] in ("heading", "callout"))
	)


def lead_and_text(item: str) -> dict:
	""" "Lead words: the rest" split so the lead can be bold; a plain line is all lead."""
	lead, sep, rest = item.partition(": ")
	return (
		{"title": lead.strip(), "text": rest.strip()}
		if sep and len(lead) <= 60
		else {"title": item, "text": ""}
	)


def toned(items: list[dict]) -> list[dict]:
	return [{**item, "tone": tone(index)} for index, item in enumerate(items)]


def stat_tiles(part: dict) -> dict:
	"""A "Figure | label | detail" table as big-number tiles (10 · Years in the market)."""
	return {
		"kind": "stats",
		"items": toned(
			[
				{
					"figure": cells[0],
					"label": cells[1] if len(cells) > 1 else "",
					"detail": cells[2] if len(cells) > 2 else "",
				}
				for cells in part["rows"]
				if cells and cells[0]
			]
		),
	}


def phases(parts: list[dict]) -> list[dict] | None:
	"""The implementation plan's phases table ("phase | activities") as numbered markers on a
	line, in order; the table hidden."""
	found = first_table(parts)
	if not found or not found["rows"]:
		return None
	found["hidden"] = True
	return [
		{
			"number": index + 1,
			"name": cells[0],
			"text": cells[1] if len(cells) > 1 else "",
			"tone": tone(index),
		}
		for index, cells in enumerate(found["rows"])
	]


def free_support_months(doc) -> int | None:
	"""The free support period after go-live, read from the Warranty & Support text ("six months
	of free support", "6-month free support"), for the AMC's go-live → AMC line."""
	text = " ".join(
		row.body or ""
		for row in doc.sections
		if row.section_type == "Warranty & Support" and cint(row.enabled)
	).lower()
	words = {"one": 1, "two": 2, "three": 3, "four": 4, "six": 6, "nine": 9, "twelve": 12}
	found = re.search(r"\b(\d{1,2}|" + "|".join(words) + r")[\s-]*months?\b", text)
	if found:
		value = found.group(1)
		return int(value) if value.isdigit() else words[value]
	# "90 days after go-live": whole months only
	found = re.search(r"\b(\d{2,3})[\s-]*days?\b", text)
	days = int(found.group(1)) if found else 0
	return days // 30 if days and days % 30 == 0 else None


def milestones(parts: list[dict]) -> list[dict] | None:
	"""The payment terms table ("milestone | share | amount") as equal columns, numbered in
	order; none unless the shares add up to 100%. The columns say it all, so the table is hidden."""
	found = first_table(parts)
	if not found:
		return None
	steps, total = [], 0.0
	for number, cells in enumerate(found["rows"], start=1):
		share = flt(str(cells[1] if len(cells) > 1 else 0).replace("%", ""))
		if share <= 0:
			return None
		steps.append(
			{
				"number": f"{number:02d}",
				"label": cells[0],
				"tone": f"s{(number - 1) % 4}",
				"share": f"{share:g}%",
				"amount": cells[2] if len(cells) > 2 else None,
			}
		)
		total += share
	if round(total, 2) != 100:
		return None
	found["hidden"] = True
	return steps


BREAKDOWN_SHOWN = 5


def investment_breakdown(pricing: dict, consolidated: bool) -> list[dict] | None:
	"""How the total splits, for a stacked bar: each quotation line (the largest few; the rest as
	"Other"), or the project alone when the price is shown consolidated, then the taxes. Each part
	is its share of the grand total, after any discount."""
	net, taxes = flt(pricing["net_total_value"]), flt(pricing["tax_value"])
	lines = [
		(line["item"], flt(line["amount_value"]))
		for line in pricing["lines"]
		if flt(line["amount_value"]) > 0
	]
	listed = sum(amount for _item, amount in lines)
	if consolidated or not listed:
		lines, listed = [(_("Project"), net)], net
	if net + taxes <= 0 or not listed:
		return None
	lines.sort(key=lambda line: line[1], reverse=True)
	if len(lines) > BREAKDOWN_SHOWN:
		rest = lines[BREAKDOWN_SHOWN - 1 :]
		lines = [
			*lines[: BREAKDOWN_SHOWN - 1],
			(_("Other ({0})").format(len(rest)), sum(a for _i, a in rest)),
		]
	whole = net + taxes
	parts = [
		{"label": item, "value": amount * net / listed, "tone": f"c{index}"}
		for index, (item, amount) in enumerate(lines)
	]
	if taxes:
		parts.append({"label": _("Taxes"), "value": taxes, "tone": "tax"})
	for part in parts:
		value = part.pop("value")
		part["amount"] = builder.money(value, pricing["currency"])
		part["width"] = round(value / whole * 100, 2)
		part["share"] = f"{round(value / whole * 100):g}%"
	return parts


def at_a_glance(doc, blocks: list[dict], pricing: dict | None) -> list[dict]:
	"""The proposal in four figures, before its first section: the modules in scope, the
	timeline, the total investment and the AMC plan recommended (else how long it is valid)."""
	timeline = next((block["timeline"] for block in blocks if block.get("timeline")), None)
	plan = next(
		(plan["name"] for block in blocks for plan in block.get("amc") or [] if plan["recommended"]), None
	)
	modules = len(doc.get("modules") or [])
	tiles = [
		{"label": _("Modules"), "value": str(modules), "note": _("in scope")} if modules else None,
		{"label": _("Timeline"), "value": timeline["total"], "note": timeline["unit"].lower()}
		if timeline
		else None,
		{
			"label": _("Investment"),
			"value": pricing["grand_total"],
			"note": _("with taxes") if pricing["taxes"] else _("in total"),
		}
		if pricing
		else None,
		{"label": _("Support"), "value": plan, "note": _("AMC plan")}
		if plan
		else {
			"label": _("Valid till"),
			"value": frappe.utils.formatdate(doc.valid_till, "d MMM yyyy"),
			"note": "",
		}
		if doc.valid_till
		else None,
	]
	tiles = toned([tile for tile in tiles if tile])
	return tiles if len(tiles) > 1 else []


def text_parts(body: str | None) -> list[dict]:
	"""Plain text as the page lays it out, for the template to escape: a blank line starts a
	part; "## " a subheading; lines starting "- " a list; lines with " | " a table (the first its
	header); a line with " → " a chain of steps; lines starting "> " a highlight (its first line
	the title, "title | tag" for a tag such as "Special offer"); anything else a paragraph."""
	parts = []
	for chunk in re.split(r"\n\s*\n", (body or "").strip()):
		lines = [line.strip() for line in chunk.splitlines() if line.strip()]
		while lines and lines[0].startswith("## "):
			parts.append({"kind": "heading", "text": lines.pop(0)[3:].strip(), "number": None})
		if not lines:
			continue
		if all(line.startswith(">") for line in lines):
			said = [line.lstrip(">").strip() for line in lines]
			title, _sep, tag = said[0].partition(" | ")
			parts.append({"kind": "callout", "title": title.strip(), "tag": tag.strip(), "lines": said[1:]})
		elif all(line.startswith(("- ", "• ")) for line in lines):
			parts.append({"kind": "list", "items": [line[2:].strip() for line in lines]})
		elif len(lines) > 1 and all(" | " in line for line in lines):
			rows = [[cell.strip() for cell in line.split(" | ")] for line in lines]
			parts.append(
				{"kind": "table", "header": rows[0], "rows": rows[1:], "hidden": False, "numeric": False}
			)
		elif len(lines) == 1 and " → " in lines[0]:
			parts.append(
				{"kind": "chain", "steps": [step.strip() for step in lines[0].split("→") if step.strip()]}
			)
		else:
			parts.append({"kind": "text", "lines": lines})
	return parts


def pricing_table(quotation: str) -> dict | None:
	if not frappe.db.exists("Quotation", quotation):
		return None
	doc = frappe.get_doc("Quotation", quotation)

	def money(value):
		return builder.money(value, doc.currency)

	return {
		"lines": [pricing_line(row, money, setting("proposal_service_item")) for row in doc.items],
		"total": money(doc.total),
		"discount": money(doc.discount_amount) if doc.discount_amount else None,
		"net_total": money(doc.net_total),
		"taxes": [{"label": row.description, "amount": money(row.tax_amount)} for row in doc.taxes],
		"tax_value": flt(doc.total_taxes_and_charges),
		"net_total_value": flt(doc.net_total),
		"grand_total": money(doc.grand_total),
		"grand_total_value": flt(doc.grand_total),
		"currency": doc.currency,
		"in_words": doc.in_words,
		"payment_terms": [
			{
				"label": row.description or row.payment_term or _("Payment"),
				"due": frappe.utils.formatdate(row.due_date, "d MMM yyyy") if row.due_date else None,
				"amount": money(row.payment_amount),
			}
			for row in doc.get("payment_schedule") or []
		],
	}


def pricing_line(row, money, service_item: str | None = None) -> dict:
	"""One quotation line as the page shows it: the description as plain text, left out when it
	only repeats the item's name. A line on the proposal service item (a module without an Item
	of its own, the customisation days) is named by its description's first line, and the rest is
	its description."""
	description = plain_text(row.description)
	item = row.item_name or row.item_code
	if service_item and row.item_code == service_item and description:
		item, _newline, rest = description.partition("\n")
		item, description = item.strip(), rest.strip()
	return {
		"item": item,
		"description": description if description and description != (row.item_name or "").strip() else None,
		"qty": frappe.utils.fmt_money(row.qty, precision=0) if row.qty == int(row.qty) else row.qty,
		"rate": money(row.rate),
		"amount": money(row.amount),
		"amount_value": flt(row.amount),
	}


def render_html(doc, preview: bool = False, pdf: bool = False) -> str:
	return render_page(page_context(doc, preview, pdf), pdf)


def render_page(context: dict, pdf: bool) -> str:
	return frappe.render_template(  # our own template; the values are escaped in it - nosemgrep
		"tbo_smart/www/proposal.html",
		{"proposal": context, "pdf": pdf, "print": False},
	)


# The PDF's page, in mm: A4 with 18 mm on every side, but a footer picture sits at the page's foot.
# The letter head sits inside the top margin and its footer inside the bottom one (Frappe's get_pdf
# repeats #header-html and #footer-html on every page): a footer picture at the content's width with the page number on a line above it, else a
# footer line with the page number at its right end. The paper, the page numbers and the cover's
# blank footer line are drawn after (on_paper): wkhtmltopdf's own text footer doesn't render
# beside an HTML one.
MARGIN_MM = 18
HEADER_GAP_MM = 8  # under the letter head: its rule and the space before the content
FOOTER_MM = 9  # the footer line, above the bottom margin
FOOTER_GAP_MM = 3  # between the content and a footer picture's page number line
FOOTER_EDGE_MM = 6  # under a footer picture: at the page's foot, clear of printers' unprintable edge
NUMBER_LINE_MM = 5  # the page number's line above a footer picture
HTML_HEADER_MM = 20  # a letter head written in HTML, whose height isn't known before rendering
BRAND_HEADER_MM = 10  # no letter head: the company's logo or name
PT_PER_MM = 72 / 25.4
PAGE_NUMBER_PT = 8
PAPER = (1, 1, 1)  # white, as the page (docs/proposals.md §5.1)
MUTED = (103 / 255, 98 / 255, 90 / 255)


def pdf_page(letter_head: dict | None) -> dict:
	"""The page frame in mm: the letter head's height, the footer picture's (None for a footer
	line), the top and bottom margins and the page number's baseline from the bottom edge."""
	header = (letter_head or {}).get("header")
	height = (header.get("height") or HTML_HEADER_MM) if header else BRAND_HEADER_MM
	footer = (letter_head or {}).get("footer") or {}
	picture = (footer.get("height") or media.FOOTER_MAX_MM) if footer.get("image") else None
	top = MARGIN_MM + height + HEADER_GAP_MM
	if picture:
		bottom = FOOTER_EDGE_MM + picture + NUMBER_LINE_MM + FOOTER_GAP_MM
		number = FOOTER_EDGE_MM + picture + 1.5
	else:
		bottom, number = MARGIN_MM + FOOTER_MM, MARGIN_MM
	return {
		"header": height,
		"footer": picture,
		"top": top,
		"bottom": bottom,
		"number": number,
	}


def pdf_options(page: dict) -> dict:
	"""wkhtmltopdf's options: full bleed at the sides (the 18 mm are padding in the page, so the
	paper reaches the edges), the letter head and the footer line in the top and bottom margins."""
	return {
		"page-size": "A4",
		"margin-top": f"{page['top']}mm",
		"margin-bottom": f"{page['bottom']}mm",
		"margin-left": "0mm",
		"margin-right": "0mm",
	}


def pdf_file_name(doc) -> str:
	"""A proposal's PDF is named by its title, with "v2" on for a revision; the other documents by
	their number. In plain ASCII: Frappe's PDF response garbles other characters in the name, or
	fails on them. A title with none left (all in Arabic) keeps the number."""
	if kinds.of(doc).name != kinds.PROPOSAL:
		return f"{doc.name}.pdf"
	title = (doc.title or "").translate({0x2013: "-", 0x2014: "-", 0x2019: "'"})
	title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
	title = " ".join(re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', " ", title).split())[:MAX_FILE_TITLE].strip(" .")
	if not re.search(r"[A-Za-z0-9]", title):
		return f"{doc.name}.pdf"
	version = cint(doc.revision_no) + 1
	return f"{title} v{version}.pdf" if version > 1 else f"{title}.pdf"


def render_pdf(doc) -> bytes:
	"""The PDF. With contents it is rendered twice: the second time with each section's page in
	the contents (the page numbers don't move anything, so the pages stay where they were)."""
	from frappe.utils.pdf import get_pdf

	context = page_context(doc, pdf=True)
	options = pdf_options(context["page"])
	pdf = get_pdf(render_page(context, True), dict(options))
	if context["toc"] and number_contents(context["toc"], pdf):
		pdf = get_pdf(render_page(context, True), dict(options))
	return on_paper(pdf, context["page"])


def number_contents(toc: list[dict], pdf: bytes) -> bool:
	"""Each contents item's page, from a rendered PDF: the first page from the contents' end (on
	that page only after the contents: the first section may follow them there), and not before
	the item above it, whose text has the section's number and heading. Whether any was found."""
	import io

	from pypdf import PdfReader

	def squeeze(text: str) -> str:
		return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or "")).lower()

	pages = [squeeze(page.extract_text()) for page in PdfReader(io.BytesIO(pdf)).pages]
	items = [item for group in toc for item in group["items"]]
	keys = [squeeze(f"{item['number']}{item['heading']}") for item in items]
	# the contents list every heading; the sections start after its last one
	page = next((n for n, text in enumerate(pages) if keys[-1] in text), len(pages))
	if page < len(pages):
		pages[page] = pages[page].split(keys[-1], 1)[1]
	found = False
	for item, key in zip(items, keys, strict=True):
		at = next((n for n in range(page, len(pages)) if key in pages[n]), None)
		if at is not None:
			item["page"], page, found = at + 1, at, True
	return found


def on_paper(pdf: bytes, frame: dict) -> bytes:
	"""Every page on the page's white paper to its edges (one colour to the bottom, under the
	footer too), with "n / N" in Geist on every page but the cover, right-aligned at `frame`'s
	number baseline (pdf_page). The cover has a footer line of its own, so a running footer line
	is painted over there; a footer picture stays."""
	import io

	from pypdf import PdfReader, PdfWriter
	from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

	pages = PdfReader(io.BytesIO(pdf)).pages
	writer = PdfWriter()
	scratch = PdfWriter()
	font, width_of = page_number_font(scratch)
	paper = f"{PAPER[0]:.4f} {PAPER[1]:.4f} {PAPER[2]:.4f} rg"
	muted = f"{MUTED[0]:.4f} {MUTED[1]:.4f} {MUTED[2]:.4f} rg"
	margin = MARGIN_MM * PT_PER_MM
	baseline = frame["number"] * PT_PER_MM

	def layer(width, height, ops: str):
		page = scratch.add_blank_page(width, height)
		stream = DecodedStreamObject()
		stream.set_data(ops.encode())
		page[NameObject("/Contents")] = scratch._add_object(stream)
		page[NameObject("/Resources")] = DictionaryObject(
			{NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
		)
		return page

	for number, page in enumerate(pages, start=1):
		width, height = float(page.mediabox.width), float(page.mediabox.height)
		sheet = writer.add_blank_page(width, height)
		sheet.merge_page(layer(width, height, f"{paper} 0 0 {width} {height} re f"))
		sheet.merge_page(page)
		if number == 1:
			if not frame["footer"]:
				footer = frame["bottom"] * PT_PER_MM
				sheet.merge_page(layer(width, height, f"{paper} 0 0 {width} {footer:.1f} re f"))
			continue
		label = f"{number} / {len(pages)}"
		x = width - margin - width_of(label, PAGE_NUMBER_PT)
		sheet.merge_page(
			layer(
				width, height, f"BT /F1 {PAGE_NUMBER_PT} Tf {muted} {x:.1f} {baseline:.1f} Td ({label}) Tj ET"
			)
		)
	out = io.BytesIO()
	writer.write(out)
	return out.getvalue()


def page_number_font(writer):
	"""Geist Regular embedded as a TrueType font with the page numbers' characters (space to 9),
	and label → its width in points at a size."""
	import io

	from PIL import ImageFont
	from pypdf.generic import (
		ArrayObject,
		DecodedStreamObject,
		DictionaryObject,
		NameObject,
		NumberObject,
	)

	data = media.font_data(400)
	metrics = ImageFont.truetype(io.BytesIO(data), 1000)
	first, last = ord(" "), ord("9")
	widths = [round(metrics.getlength(chr(code))) for code in range(first, last + 1)]
	ascent, descent = metrics.getmetrics()
	program = DecodedStreamObject()
	program.set_data(data)
	program[NameObject("/Length1")] = NumberObject(len(data))
	name = NameObject("/Geist-Regular")
	descriptor = DictionaryObject(
		{
			NameObject("/Type"): NameObject("/FontDescriptor"),
			NameObject("/FontName"): name,
			NameObject("/Flags"): NumberObject(32),
			NameObject("/FontBBox"): ArrayObject(
				[NumberObject(0), NumberObject(-descent), NumberObject(1000), NumberObject(ascent)]
			),
			NameObject("/ItalicAngle"): NumberObject(0),
			NameObject("/Ascent"): NumberObject(ascent),
			NameObject("/Descent"): NumberObject(-descent),
			NameObject("/CapHeight"): NumberObject(ascent),
			NameObject("/StemV"): NumberObject(80),
			NameObject("/FontFile2"): writer._add_object(program),
		}
	)
	font = DictionaryObject(
		{
			NameObject("/Type"): NameObject("/Font"),
			NameObject("/Subtype"): NameObject("/TrueType"),
			NameObject("/BaseFont"): name,
			NameObject("/FirstChar"): NumberObject(first),
			NameObject("/LastChar"): NumberObject(last),
			NameObject("/Widths"): ArrayObject([NumberObject(w) for w in widths]),
			NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
			NameObject("/FontDescriptor"): writer._add_object(descriptor),
		}
	)

	def width_of(label: str, size: float) -> float:
		return sum(widths[ord(char) - first] for char in label) * size / 1000

	return writer._add_object(font), width_of


def latest_proposals(leads: list[str]) -> dict:
	"""{lead: its newest priced client document (a proposal or a quotation document), latest
	revision: {name, document_type, status, view_count, sent_on}} for a page of leads, in one
	query."""
	if not leads:
		return {}
	found = {}
	for row in frappe.get_all(
		DOCTYPE,
		filters={
			"lead": ("in", list(leads)),
			"is_latest": 1,
			"document_type": ("in", (kinds.PROPOSAL, kinds.QUOTATION)),
		},
		fields=["lead", "name", "document_type", "status", "view_count", "sent_on"],
		order_by="creation desc",
		limit_page_length=0,
	):
		found.setdefault(row.pop("lead"), row)
	return found


def payment_milestones(body: str | None) -> list[tuple[str, float]]:
	"""The (milestone, share %) rows of a Payment Terms block's table ("milestone | 30%")."""
	found = first_table(text_parts(body))
	return milestones_of(found) if found else []


def milestones_of(table: dict) -> list[tuple[str, float]]:
	return [(cells[0], flt(str(cells[1]).replace("%", ""))) for cells in table["rows"] if len(cells) > 1]


def lead_proposals(lead: str) -> list[dict]:
	"""The lead's proposals and the documents after them, newest first, for the lead page."""
	return frappe.get_all(
		DOCTYPE,
		filters={"lead": lead},
		fields=[
			"name",
			"document_type",
			"source_document",
			"title",
			"status",
			"revision_no",
			"is_latest",
			"proposal_family",
			"quotation",
			"sent_on",
			"view_count",
			"last_viewed_on",
			"decided_on",
			"modified",
		],
		order_by="creation desc",
	)
