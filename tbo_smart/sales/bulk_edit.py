"""Bulk edit (docs/hub-leads-api.md §2.14): the leads picked on the hub's list get the same owner,
stage, source, segment, city, next follow-up and/or categories in one call.

The values are checked once, then each lead is saved on its own: a lead that may not be
written, or that its own rules refuse (e.g. a stage move it may not make), is skipped with the
reason and the others still change.
"""

import frappe
from frappe import _
from frappe.utils import getdate

from tbo_smart import lead_source
from tbo_smart.api.mobile.capabilities import get_capabilities
from tbo_smart.api.mobile.crm import check_assignee
from tbo_smart.lead_pipeline import lead_category
from tbo_smart.lead_pipeline.setup import SEGMENTS
from tbo_smart.lead_pipeline.statuses import CLOSED_WON, PROPOSAL_SENT, STATUS_NAMES, needs_lost_reason
from tbo_smart.sales import LEAD, products
from tbo_smart.sales.activities import DONE, OPEN, add_follow_up_task
from tbo_smart.sales.call_batches import assign_undated
from tbo_smart.sales.stages import set_lost_reason, system_save
from tbo_smart.smart_leads import FOLLOW_UP_TYPE

FIELDS = ("lead_owner", "stage", "lost_reason", "source", "segment", "city", "next_follow_up", "assign_to")
ASSIGNED_NOTE = "Assigned to you from the leads list"
# each needs something of its own lead: the proposal that went
ONE_AT_A_TIME = (CLOSED_WON, PROPOSAL_SENT)


def bulk_update(leads, values: dict) -> dict:
	"""Set `values` on up to lead_category.MAX_BULK leads: {updated, skipped: [{name, reason}]}.
	`values` holds any of FIELDS and the categories (industry, state, district, org_size,
	product); "" clears one (not the owner, the stage or `assign_to`). `assign_to` adds one person
	to those the leads are assigned to; the owner stays. Categories alone keep their own rules
	(lead_category.bulk_set: a department head may set the product); anything else needs a
	System Manager or Sales Manager."""
	unknown = sorted(set(values) - set(FIELDS) - set(lead_category.FACETS))
	if unknown:
		frappe.throw(_("Unknown fields: {0}").format(", ".join(unknown)))
	fields = {key: value for key, value in values.items() if key in FIELDS}
	categories = {key: value for key, value in values.items() if key in lead_category.FACETS}
	if not fields:
		return lead_category.bulk_set(leads, categories)
	lead_category.require_manager()
	names = picked(leads)
	changes = {
		**field_changes(fields),
		**lead_category.category_fields({k: v for k, v in categories.items() if k != "product"}),
	}
	lost_reason = (fields.get("lost_reason") or "").strip()
	updated, skipped = 0, []
	for name in names:
		reason = update_lead(name, changes, lost_reason, categories, fields)
		if reason:
			skipped.append({"name": name, "reason": reason})
		else:
			updated += 1
	return {"updated": updated, "skipped": skipped}


def picked(leads) -> list[str]:
	names = list(dict.fromkeys(lead_category.as_list(leads)))
	if not names:
		frappe.throw(_("Pick the leads first."))
	if len(names) > lead_category.MAX_BULK:
		frappe.throw(_("At most {0} leads at a time.").format(lead_category.MAX_BULK))
	return names


def field_changes(fields: dict) -> dict:
	"""The Lead fields `fields` sets, checked once for every lead (next_follow_up, lost_reason
	and assign_to are not Lead fields and are left out)."""
	changes = {}
	if "lead_owner" in fields:
		owner = (fields["lead_owner"] or "").strip()
		if not owner:
			frappe.throw(_("Pick who the leads go to."))
		check_assignee(get_capabilities(), owner)
		changes["lead_owner"] = owner
	if "assign_to" in fields:
		assignee = (fields["assign_to"] or "").strip()
		if not assignee:
			frappe.throw(_("Pick who the leads are assigned to."))
		check_assignee(get_capabilities(), assignee)
	if "stage" in fields:
		changes["tbo_stage"] = checked_stage(fields["stage"], fields.get("lost_reason"))
	elif (fields.get("lost_reason") or "").strip():
		frappe.throw(_("A lost reason goes with a Lost stage."))
	if "source" in fields:
		source = (fields["source"] or "").strip()
		if source and not lead_source.exists(source):
			frappe.throw(_("{0} is not a lead source.").format(source))
		changes[lead_source.field()] = source
	if "segment" in fields:
		segment = (fields["segment"] or "").strip()
		if segment and segment not in SEGMENTS:
			frappe.throw(_("{0} is not a segment.").format(segment))
		changes["tbo_segment"] = segment
	if "city" in fields:
		changes["city"] = " ".join(str(fields["city"] or "").split())
	if fields.get("next_follow_up"):
		getdate(fields["next_follow_up"])
	return changes


def checked_stage(stage: str | None, lost_reason: str | None) -> str:
	stage = (stage or "").strip()
	if stage not in STATUS_NAMES:
		frappe.throw(_("{0} is not a lead stage.").format(stage or _("An empty stage")))
	if stage in ONE_AT_A_TIME:
		frappe.throw(_("Move leads to {0} one at a time, from the lead.").format(stage))
	if needs_lost_reason(stage) and not (lost_reason or "").strip():
		frappe.throw(_("Give a reason for losing the leads."))
	if not needs_lost_reason(stage) and (lost_reason or "").strip():
		frappe.throw(_("A lost reason goes with a Lost stage."))
	return stage


def update_lead(name: str, changes: dict, lost_reason: str, categories: dict, fields: dict) -> str | None:
	"""Save the changes on lead `name`: None, or why it was skipped (nothing of it changes)."""
	if not frappe.db.exists(LEAD, name):
		return "missing"
	if not frappe.has_permission(LEAD, "write", name):
		return "not allowed"
	assignee = (fields.get("assign_to") or "").strip()
	if assignee and frappe.db.exists(
		"ToDo", {"reference_type": LEAD, "reference_name": name, "allocated_to": assignee, "status": OPEN}
	):
		return _("already assigned to them")
	lead_changes = dict(changes)
	if "product" in categories:
		product, reason = products.bulk_value(name, categories["product"])
		if reason:
			return reason
		lead_changes["tbo_product"] = product
	savepoint = "bulk_edit_lead"
	frappe.db.savepoint(savepoint)
	try:
		lead = frappe.get_doc(LEAD, name)
		lead.update(lead_changes)
		if lost_reason:
			set_lost_reason(lead, lost_reason, _("Give a reason for losing the leads."))
		system_save(lead)
		if "next_follow_up" in fields:
			move_follow_up(lead, fields["next_follow_up"])
		if assignee:
			assign_undated(name, assignee, ASSIGNED_NOTE)
	except (frappe.ValidationError, frappe.PermissionError) as error:
		frappe.db.rollback(save_point=savepoint)
		frappe.clear_last_message()
		return frappe.utils.strip_html(str(error)) or error.__class__.__name__
	return None


def move_follow_up(lead, due) -> None:
	"""The lead's next follow-up is `due` (none when empty): its other open dated follow-ups are
	done, and one is made for its owner on `due` unless that day already has one."""
	day = getdate(due) if due else None
	kept = False
	for task in frappe.get_all(
		"ToDo",
		filters={"reference_type": LEAD, "reference_name": lead.name, "status": OPEN, "date": ("is", "set")},
		fields=["name", "date"],
	):
		if day and getdate(task.date) == day:
			kept = True
			continue
		# saved, not updated in place: ToDo's hooks keep the lead's assignments in step
		todo = frappe.get_doc("ToDo", task.name)
		todo.status = DONE
		todo.save(ignore_permissions=True)
	if day and not kept:
		add_follow_up_task(LEAD, lead.name, day, assigned_to=lead.lead_owner, task_type=FOLLOW_UP_TYPE)
