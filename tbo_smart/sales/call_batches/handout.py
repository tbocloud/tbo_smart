"""Handing a department's leads to its people by hand (docs/call-batches.md §12): the hub's Assign
leads page lists a member's open leads and the unassigned ones, gives leads to a member (picked, or
the next N of a product, industry or district) and takes them back to the unassigned pool.

The same people as the call plans may (`plans.planned_department`): Sales Managers and System
Managers, and a department's heads for it. A lead changes hands as the batches give one: the owner
is set and the person gets it as a ToDo assignment; the previous owner's assignment closes and the
lead leaves their running batch if they had not called it yet. The leads given are in the person's
Today's calls at once, at whatever open stage they are (`queue_handed`).
"""

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import Coalesce, Count
from frappe.utils import cint, get_datetime, getdate, now_datetime

from tbo_smart.sales import products, stale
from tbo_smart.sales.call_batches import (
	ACTIVE,
	BATCH,
	HANDED,
	ITEM,
	REASONS,
	assign_undated,
	slot_window,
	slots_of,
)
from tbo_smart.sales.call_batches.fill import lock_batches
from tbo_smart.sales.call_batches.focus import clean
from tbo_smart.sales.call_batches.plans import clean_district, clean_industry, planned_department
from tbo_smart.sales.duplicates import newer_duplicates

MAX_LEADS = 500
HANDED_NOTE = "Assigned to you on Assign leads"
# the name of their batch, where a slot's has the slot's
HANDED_SLOT = "Assigned"
MAX_PAGE = 100


def has_phone(Lead):
	return (
		(Coalesce(Lead.mobile_no, "") != "")
		| (Coalesce(Lead.phone, "") != "")
		| (Coalesce(Lead.whatsapp_no, "") != "")
	)


def department_leads(
	department: str,
	owner: str | None = None,
	product: str | None = None,
	search: str | None = None,
	start=0,
	page_length=50,
	industry: str | None = None,
	district: str | None = None,
) -> dict:
	"""A page of the department's open leads: `owner` a member's (blank: the unassigned ones),
	optionally one `product`, `industry` or `district` ("-": none) and a `search` on the name,
	company or phone. {rows: [{name, lead_name, company_name, product, industry, district, stage,
	temperature, phone, modified}], total, products: {product ("" for none): leads}, industries:
	{industry: leads}, districts: {district: leads}} (the counts ignore the product, industry,
	district and search). A viewer may read it too."""
	doc = planned_department(department, view=True)
	owner = (owner or "").strip()
	if owner and owner not in {row.user for row in doc.members}:
		frappe.throw(_("{0} is not a member of {1}.").format(owner, department))
	Lead = frappe.qb.DocType("Lead")
	base = (
		frappe.qb.from_(Lead)
		.where(Lead.tbo_department == department)
		.where(Lead.tbo_stage.isin(list(stale.STALE_STAGES)))
		.where((Lead.lead_owner == owner) if owner else (Lead.lead_owner.isnull() | (Lead.lead_owner == "")))
	)
	has_product = frappe.db.has_column("Lead", "tbo_product")
	has_district = frappe.db.has_column("Lead", "tbo_district")
	counts = {}
	if has_product:
		counts = {
			(name or ""): total
			for name, total in base.select(Lead.tbo_product, Count(Lead.name)).groupby(Lead.tbo_product).run()
		}
	query = base
	industries = {
		(name or ""): total
		for name, total in base.select(Lead.industry, Count(Lead.name)).groupby(Lead.industry).run()
	}
	if product and has_product:
		query = query.where(Coalesce(Lead.tbo_product, "") == ("" if product == "-" else product))
	if industry:
		query = query.where(Coalesce(Lead.industry, "") == ("" if industry == "-" else industry))
	districts: dict[str, int] = {}
	if has_district:
		for name, total in base.select(Lead.tbo_district, Count(Lead.name)).groupby(Lead.tbo_district).run():
			districts[clean(name)] = districts.get(clean(name), 0) + total
		if district:
			query = query.where(
				Coalesce(Lead.tbo_district, "") == ("" if district == "-" else clean(district))
			)
	text = " ".join(str(search or "").split())
	if text:
		like = f"%{text}%"
		query = query.where(
			Lead.lead_name.like(like) | Lead.company_name.like(like) | Lead.mobile_no.like(like)
		)
	total = query.select(Count(Lead.name)).run()[0][0]
	fields = [
		Lead.name,
		Lead.lead_name,
		Lead.company_name,
		Lead.tbo_stage,
		Lead.tbo_temperature,
		Coalesce(Lead.mobile_no, Lead.phone, Lead.whatsapp_no).as_("phone"),
		Lead.industry,
		Lead.modified,
	]
	if has_product:
		fields.append(Lead.tbo_product)
	if has_district:
		fields.append(Lead.tbo_district)
	rows = (
		query.select(*fields)
		.orderby(Lead.modified, order=frappe.qb.desc)
		.offset(max(cint(start), 0))
		.limit(min(max(cint(page_length) or 50, 1), MAX_PAGE))
	).run(as_dict=True)
	return {
		"rows": [
			{
				"name": row.name,
				"lead_name": row.lead_name,
				"company_name": row.company_name,
				"product": row.get("tbo_product") or None,
				"industry": row.get("industry") or None,
				"district": clean(row.get("tbo_district")) or None,
				"stage": row.tbo_stage,
				"temperature": row.tbo_temperature,
				"phone": row.phone,
				"modified": row.modified,
			}
			for row in rows
		],
		"total": total,
		"products": counts,
		"industries": industries,
		"districts": districts,
	}


def assign_leads(
	department: str,
	user: str,
	leads=None,
	count=0,
	product: str | None = None,
	industry: str | None = None,
	district: str | None = None,
) -> dict:
	"""Give `user` (a member) the `leads` named, or else the next `count` unassigned open leads
	with a phone (of `product`, `industry` and `district` when given), hot first, then newest. A
	lead owned by someone else moves to `user`. {assigned, queued, skipped: [{name, reason}]}:
	`queued` of them are in `user`'s Today's calls now (queue_handed)."""
	doc = planned_department(department)
	if user not in {row.user for row in doc.members}:
		frappe.throw(
			_("{0} is not a member of {1}. Add them to the department first.").format(user, department)
		)
	names = list(dict.fromkeys(frappe.parse_json(leads) if isinstance(leads, str) else leads or []))
	skipped = []
	if names:
		check_size(len(names))
		found = {
			row.name: row
			for row in frappe.get_all(
				"Lead",
				filters={"name": ("in", names)},
				fields=["name", "tbo_department", "lead_owner"],
			)
		}
		chosen = []
		for name in names:
			row = found.get(name)
			if not row or row.tbo_department != department:
				skipped.append({"name": name, "reason": _("not in {0}").format(department)})
			elif row.lead_owner == user:
				skipped.append({"name": name, "reason": _("already theirs")})
			else:
				chosen.append(name)
	else:
		count = cint(count)
		if count <= 0:
			frappe.throw(_("Pick the leads, or say how many to give."))
		check_size(count)
		chosen = next_unassigned(
			doc,
			count,
			clean_product(doc, product),
			clean_industry(industry),
			clean_district(doc, district),
		)
	for name in chosen:
		hand(name, user)
	return {"assigned": len(chosen), "queued": queue_handed(doc, user, chosen), "skipped": skipped}


def queue_handed(department, user: str, leads: list[str]) -> int:
	"""Puts the `leads` just given to `user` in their Today's calls, in a batch of their own that
	runs to the end of the day's last slot (after it, to the end of the day): the slots only hand
	out new leads, later. Left out: a lead with no phone, one that is no longer open, a newer
	duplicate (Today's calls never lists it) and one already waiting there. They count towards the
	day's limit. Returns how many were queued."""
	if not leads:
		return 0
	now = now_datetime()
	lock_batches(user, now)
	Lead, Batch, Item = (frappe.qb.DocType(name) for name in ("Lead", BATCH, ITEM))
	callable_leads = {
		name
		for (name,) in frappe.qb.from_(Lead)
		.select(Lead.name)
		.where(Lead.name.isin(leads) & Lead.tbo_stage.isin(list(stale.STALE_STAGES)) & has_phone(Lead))
		.run()
	}
	waiting = {
		name
		for (name,) in frappe.qb.from_(Item)
		.join(Batch)
		.on(Batch.name == Item.parent)
		.select(Item.lead)
		.where(
			(Batch.user == user)
			& (Batch.status == ACTIVE)
			& (Batch.ends_at > now)
			& Item.lead.isin(leads)
			& (Coalesce(Item.outcome, "") == "")
		)
		.run()
	}
	skip = waiting | newer_duplicates(leads)
	queued = [lead for lead in leads if lead in callable_leads and lead not in skip]
	if not queued:
		return 0
	ends = max(slot_window(slot, now)[1] for slot in slots_of(department))
	if ends <= now:
		ends = get_datetime(f"{getdate(now)} 23:59:59")
	earlier = frappe.db.count(
		BATCH,
		{
			"user": user,
			"department": department.name,
			"batch_date": getdate(now),
			"slot": ("like", f"{HANDED_SLOT}%"),
		},
	)
	frappe.get_doc(
		{
			"doctype": BATCH,
			"user": user,
			"department": department.name,
			"batch_date": getdate(now),
			"slot": f"{HANDED_SLOT} +{earlier + 1}" if earlier else HANDED_SLOT,
			"starts_at": now,
			"ends_at": ends,
			"status": ACTIVE,
			"items": [
				{"lead": lead, "priority": HANDED, "priority_reason": _(REASONS[HANDED]), "attempts": 0}
				for lead in queued
			],
		}
	).insert(ignore_permissions=True)
	return len(queued)


def unassign_leads(department: str, leads) -> dict:
	"""Take the `leads` back to the department's unassigned pool: {unassigned, skipped}."""
	planned_department(department)
	names = list(dict.fromkeys(frappe.parse_json(leads) if isinstance(leads, str) else leads or []))
	if not names:
		frappe.throw(_("Pick the leads first."))
	check_size(len(names))
	found = {
		row.name: row
		for row in frappe.get_all(
			"Lead", filters={"name": ("in", names)}, fields=["name", "tbo_department", "lead_owner"]
		)
	}
	done, skipped = 0, []
	for name in names:
		row = found.get(name)
		if not row or row.tbo_department != department:
			skipped.append({"name": name, "reason": _("not in {0}").format(department)})
		elif not row.lead_owner:
			skipped.append({"name": name, "reason": _("not assigned")})
		else:
			hand(name, None)
			done += 1
	return {"unassigned": done, "skipped": skipped}


def check_size(size: int) -> None:
	if size > MAX_LEADS:
		frappe.throw(_("At most {0} leads at a time.").format(MAX_LEADS))


def clean_product(department, product: str | None) -> str:
	wanted = " ".join(str(product or "").split())
	if not wanted:
		return ""
	chosen = products.find(department.name, wanted)
	if not chosen:
		frappe.throw(_("{0} is not an active product of {1}.").format(wanted, department.name))
	return chosen


def next_unassigned(
	department, count: int, product: str, industry: str = "", district: str = ""
) -> list[str]:
	"""The next `count` unassigned open leads with a phone (of `product`, `industry` and
	`district` when given), rows locked (SKIP LOCKED) so the batches pulling at the same moment
	never take the same one."""
	Lead = frappe.qb.DocType("Lead")
	query = (
		frappe.qb.from_(Lead)
		.select(Lead.name)
		.where(
			(Lead.tbo_department == department.name)
			& (Lead.lead_owner.isnull() | (Lead.lead_owner == ""))
			& Lead.tbo_stage.isin(list(stale.STALE_STAGES))
			& has_phone(Lead)
		)
		.orderby(Case().when(Lead.tbo_temperature == "Hot", 0).else_(1))
		.orderby(Lead.creation, order=frappe.qb.desc)
		.limit(count)
	)
	if product:
		query = query.where(Lead.tbo_product == product)
	if industry:
		query = query.where(Lead.industry == industry)
	if district:
		query = query.where(Lead.tbo_district == district)
	return [name for (name,) in query.for_update(skip_locked=True).run()]


def hand(lead: str, user: str | None, note: str = HANDED_NOTE) -> None:
	"""`lead` to `user` (None: nobody). The previous owner's open assignment closes and the lead
	leaves their running batch where it is still waiting to be called. `note` is the assignment's
	text: by hand on Assign leads, or the daily auto-assign (auto_assign.AUTO_NOTE)."""
	doc = frappe.get_doc("Lead", lead)
	previous = doc.lead_owner
	doc.lead_owner = user
	doc.save(ignore_permissions=True)
	if previous and previous != user:
		close_assignments(lead, previous)
		drop_from_batches(lead, previous)
	if user:
		assign_undated(lead, user, note)


def close_assignments(lead: str, user: str) -> None:
	"""`user`'s open ToDos on `lead` are cancelled. Saving each ToDo also takes `user` off the
	lead's assigned list. Not `assign_to.remove`: its arguments differ between Frappe versions
	(the live site's has no `ignore_permissions`)."""
	for name in frappe.get_all(
		"ToDo",
		filters={"reference_type": "Lead", "reference_name": lead, "allocated_to": user, "status": "Open"},
		pluck="name",
	):
		todo = frappe.get_doc("ToDo", name)
		todo.status = "Cancelled"
		todo.save(ignore_permissions=True)


def drop_from_batches(lead: str, user: str) -> None:
	"""`user`'s calls of `lead` that were never made go: those waiting in a running batch and the
	overdue ones of ended batches, so the lead leaves their Today's calls and Overdue lists. Calls
	already made stay (the day's report counts them)."""
	Batch, Item = frappe.qb.DocType(BATCH), frappe.qb.DocType(ITEM)
	items = (
		frappe.qb.from_(Item)
		.join(Batch)
		.on(Batch.name == Item.parent)
		.select(Item.name)
		.where((Batch.user == user) & (Item.lead == lead) & (Coalesce(Item.outcome, "") == ""))
	).run(pluck=True)
	if items:
		frappe.db.delete(ITEM, {"name": ("in", items)})
