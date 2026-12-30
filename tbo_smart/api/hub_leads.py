"""Leads for the TBO Support hub (docs/hub-leads-api.md).

The hub calls these with one API key, its integration user's (TBO Smart Settings → Hub
integration role, "Hub Integration" by default). Every call names the hub user it acts for in
`acting_user` (their email); that user must exist here, be enabled and hold a sales role, and the
call runs as them: lists are their `frappe.get_list`, a lead opens only when they may read it,
and every write is theirs (owner, comments, the lead's default owner). Anyone else calling these
acts as themselves and may not name another user. Writes are POST.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.query_builder.functions import Min
from frappe.utils import add_days, cint, flt, get_datetime, getdate

from tbo_smart import lead_source, outreach
from tbo_smart.api.mobile.capabilities import CRM_ROLES, get_capabilities
from tbo_smart.api.mobile.crm import check_assignee, get_crm_users
from tbo_smart.api.mobile.utils import get_full_names
from tbo_smart.finance import get_default_company
from tbo_smart.lead_pipeline import call_outcomes as lead_calls
from tbo_smart.lead_pipeline import (
	lead_category,
	lead_files,
	lead_place,
	rate_card,
	require_quotations,
	setting,
	transitions,
)
from tbo_smart.lead_pipeline.analysis import LeadAnalysis
from tbo_smart.lead_pipeline.billing import lead_billing
from tbo_smart.lead_pipeline.business import build_business, can_view_business
from tbo_smart.lead_pipeline.client_documents import chain as document_chain
from tbo_smart.lead_pipeline.daily_report import DailyReport, my_calls, week_start
from tbo_smart.lead_pipeline.dashboard import company_currency, people, scope_owners
from tbo_smart.lead_pipeline.meetings import CANCELLED as MEETING_CANCELLED
from tbo_smart.lead_pipeline.meetings import DOCTYPE as MEETING
from tbo_smart.lead_pipeline.money import ProposalMoney
from tbo_smart.lead_pipeline.overview import LeadOverview, SalesActivity, period_range
from tbo_smart.lead_pipeline.proposal_media import decode
from tbo_smart.lead_pipeline.proposals import latest_proposals, lead_proposals, proposals_enabled
from tbo_smart.lead_pipeline.quotations import latest_quotations, lead_quotations
from tbo_smart.lead_pipeline.setup import HUB_ROLE, MANAGEMENT_ROLE, SEGMENTS
from tbo_smart.lead_pipeline.statuses import CLOSED_WON, STATUS_NAMES, needs_lost_reason, stage_options
from tbo_smart.outreach import replies, whatsapp
from tbo_smart.prospecting import runs as prospect_runs
from tbo_smart.prospecting import signals as prospect_signals
from tbo_smart.query import aggregate
from tbo_smart.sales import (
	bulk_edit,
	company_scope,
	contacts,
	departments,
	duplicates,
	erpnext_installed,
	handover,
	lead_customer,
	numbers,
	products,
	stale,
)
from tbo_smart.sales import merge as lead_merge
from tbo_smart.sales.activities import (
	OPEN,
	add_follow_up_task,
	add_log,
	call_counts,
	events_of,
	next_follow_ups,
	notes_of,
	plain_text,
)
from tbo_smart.sales.activities import add_note as add_comment_note
from tbo_smart.sales.assignment import is_round_robin
from tbo_smart.sales.call_batches import handout as call_handout
from tbo_smart.sales.call_batches import outcomes as call_outcomes
from tbo_smart.sales.call_batches import plans as call_plans
from tbo_smart.sales.call_batches import reads as call_reads
from tbo_smart.sales.opportunity import lead_opportunity
from tbo_smart.sales.stages import quoted_amount, set_lead_stage, won_refusal
from tbo_smart.smart_leads import (
	FOLLOW_UP_TYPE,
	ai_leads_enabled,
	autopilot,
	call_today_size,
	notes_enabled,
	scoring_enabled,
)
from tbo_smart.smart_leads.call_today import build_call_today
from tbo_smart.telephony import MANUAL_OUTCOMES
from tbo_smart.telephony.calls import call_details, can_call, log_manual_call

VIEWS = ("all", "mine", "call_today", "follow_up", "called")
# when a lead's earliest open follow-up is due, as the Follow-up view's cards split them
DUE_BUCKETS = ("overdue", "today", "tomorrow", "week", "later")
# the views the follow-up due days (due_from, due_to) narrow
DUE_DAYS_VIEWS = ("follow_up", "mine")
TEMPERATURES = ("Hot", "Warm", "Cold")
SALES_USER = "Sales User"
MAX_PAGE_LENGTH = 100
MAX_INTAKE_DAYS = 62
WHATSAPP_TIMELINE_LIMIT = 100
# what the hub may write on a lead, by the key it sends
LEAD_FIELDS = {
	"first_name": "first_name",
	"last_name": "last_name",
	"company_name": "company_name",
	"email_id": "email_id",
	"mobile_no": "mobile_no",
	"phone": "phone",
	"whatsapp_no": "whatsapp_no",
	"job_title": "job_title",
	"website": "website",
	"source": "source",
	"territory": "territory",
	"industry": "industry",
	"state": "state",
	"district": "tbo_district",
	"address": "tbo_address",
	"city": "city",
	"pincode": "tbo_pincode",
	"org_size": "no_of_employees",
	"segment": "tbo_segment",
	"lead_owner": "lead_owner",
	"department": "tbo_department",
	"tbo_department": "tbo_department",
	"lead_type": "tbo_lead_type",
	"tbo_lead_type": "tbo_lead_type",
	"product": "tbo_product",
	"google_profile_url": "tbo_google_profile_url",
	"maps_url": "tbo_maps_url",
	"latitude": "tbo_latitude",
	"longitude": "tbo_longitude",
	"location_note": "tbo_location_note",
}
ROW_FIELDS = [
	"name",
	"lead_name",
	"company_name",
	"email_id",
	"mobile_no",
	"tbo_stage",
	"tbo_last_call_result as last_call_result",
	"tbo_last_call_on as last_call_on",
	"tbo_last_reply_class as last_reply_class",
	"tbo_last_reply_on as last_reply_on",
	"tbo_segment as segment",
	"tbo_department",
	"tbo_lead_type",
	"tbo_product as product",
	"source",
	"industry",
	"state",
	"tbo_district as district",
	"no_of_employees as org_size",
	"lead_owner",
	"owner as created_by",
	"tbo_score as score",
	"modified",
]
LEAD_DETAIL_FIELDS = [
	"name",
	"lead_name",
	"first_name",
	"last_name",
	"company_name",
	"email_id",
	"mobile_no",
	"phone",
	"whatsapp_no",
	"job_title",
	"website",
	"source",
	"territory",
	"industry",
	"state",
	"tbo_district",
	"tbo_address as address",
	"city",
	"tbo_pincode as pincode",
	"no_of_employees",
	"tbo_segment",
	"tbo_department",
	"tbo_lead_type",
	"tbo_product as product",
	"tbo_stage",
	"tbo_last_call_result as last_call_result",
	"tbo_last_call_on as last_call_on",
	"tbo_last_reply_class as last_reply_class",
	"tbo_last_reply_on as last_reply_on",
	"status",
	"lead_owner",
	"owner as created_by",
	"tbo_score",
	"tbo_temperature",
	"tbo_score_reason",
	"tbo_lost_reason",
	"tbo_lost_notes",
	"tbo_won_amount",
	"tbo_handed_over",
	"tbo_handed_over_from",
	"tbo_handed_over_by",
	"tbo_handed_over_on",
	"tbo_handover_reason",
	"tbo_google_profile_url",
	"tbo_maps_url",
	"tbo_latitude",
	"tbo_longitude",
	"tbo_location_note",
	"tbo_web_profile",
	"creation",
	"modified",
]
QUOTATION_FIELDS = [
	"name",
	"docstatus",
	"tbo_quote_status",
	"transaction_date",
	"valid_till",
	"currency",
	"grand_total",
	"tbo_revision_no",
	"tbo_is_latest",
	"tbo_proposal",
]


# ---------- who is acting ----------


def integration_role() -> str:
	return setting("hub_integration_role") or HUB_ROLE


def hub_user_problem(user: str, allowed_roles: set | None = None) -> str | None:
	"""Why `user` may not be acted for (not an enabled System User with a sales role, or with
	one of `allowed_roles` when given, or an integration user), or None when they are a person
	the hub may name."""
	row = frappe.db.get_value("User", user, ["name", "enabled", "user_type"], as_dict=True)
	if not row or not row.enabled or row.user_type != "System User":
		return _("{0} is not an enabled user here.").format(user)
	roles = set(frappe.get_roles(row.name))
	if allowed_roles is not None:
		if not roles & allowed_roles:
			return _("{0} has none of the roles this needs here.").format(user)
	elif not roles & (CRM_ROLES | {MANAGEMENT_ROLE}):
		return _("{0} has no sales role here.").format(user)
	if integration_role() in roles:
		# a call must be a person's, never the integration user's own wider view
		return _("{0} is an integration user, not a person.").format(user)
	return None


def resolve_acting_user(acting_user: str | None, allowed_roles: set | None = None) -> str:
	"""The user the call runs as. The integration user must name a hub user (one with a sales
	role, or with one of `allowed_roles` when given); anyone else acts as themselves (naming
	yourself is allowed)."""
	caller = frappe.session.user
	acting_user = (acting_user or "").strip()
	is_integration = integration_role() in frappe.get_roles(caller)
	if not is_integration:
		if acting_user and acting_user != caller:
			frappe.throw(
				_("Only the hub's integration user may act for someone else."), frappe.PermissionError
			)
		return caller
	if not acting_user:
		frappe.throw(_("Name the hub user this call is for (acting_user)."), frappe.PermissionError)
	if problem := hub_user_problem(acting_user, allowed_roles):
		frappe.throw(problem, frappe.PermissionError)
	return frappe.db.get_value("User", acting_user, "name")


@contextmanager
def acting_as(acting_user: str | None, allowed_roles: set | None = None):
	"""Run the block as the acting user, then give the session back to the caller.
	`allowed_roles` lets the hub act for people outside sales (the HR and Finance reports).
	An `erp_company` in the request keeps the block to that company (sales/company_scope.py)."""
	if not erpnext_installed():
		frappe.throw(_("Leads need ERPNext on this site."))
	caller = frappe.session.user
	# read before frappe.set_user, which empties frappe.form_dict
	company = company_scope.requested()
	user = resolve_acting_user(acting_user, allowed_roles)
	if user == caller:
		with company_scope.keep_to(company, user):
			yield user
		return
	frappe.set_user(user)  # the integration user acts for a hub user checked above - nosemgrep
	try:
		with company_scope.keep_to(company, user):
			yield user
	finally:
		frappe.set_user(caller)  # back to the integration user - nosemgrep


# ---------- options ----------


@frappe.whitelist()
def get_options(acting_user: str | None = None) -> dict:
	"""Pick lists for the lead page: stages (in pipeline order), sources, segments, owners (the
	sales users), territories, industries, `can_find_prospects` and `prospecting` (providers, default
	department and limits, for those who may find prospects), `outreach` (Outreach is on), `departments` (the active lead departments:
	{name, lead_type, is_active, is_head, is_member} for the acting user) and `lead_types`.
	`can_filter_assigned_to`: list_leads takes `assigned_to` (an older site ignores it).
	`can_filter_activity`: list_leads takes the `activity` and `called` metrics (an older site
	refuses them).
	`can_assign_leads`: bulk_update_leads takes `assign_to` (an older site refuses it)."""
	with acting_as(acting_user):
		prospecting = prospect_runs.options()
		return {
			"stages": stage_options(),
			"sources": lead_source.names(),
			"segments": list(SEGMENTS),
			"departments": departments.active_departments_for(frappe.session.user),
			"lead_types": list(departments.LEAD_TYPES),
			"owners": [{"email": row.user, "full_name": row.full_name} for row in get_crm_users(None)],
			"territories": frappe.get_all("Territory", pluck="name", order_by="name asc"),
			**lead_category.get_options(),
			# MyOperator click-to-call for the acting user (docs/telephony-myoperator.md)
			"can_call": can_call(),
			"can_filter_assigned_to": True,
			"can_assign_leads": True,
			"can_filter_activity": True,
			# the Business overview is for System Manager and the TBO Management role only
			"can_view_business": can_view_business(),
			# Find prospects (docs/prospecting.md): managers and department heads, while it is on
			"can_find_prospects": prospecting is not None,
			"prospecting": prospecting,
			# the Outreach tab (docs/prospecting.md Phase 2): drafts a person approves, while it is on
			"outreach": outreach.enabled(),
		}


# ---------- the list ----------


@frappe.whitelist()
def list_leads(
	search: str | None = None,
	stage: str | None = None,
	owner: str | None = None,
	segment: str | None = None,
	department: str | None = None,
	view: str = "all",
	start: int = 0,
	page_length: int = 20,
	source: str | None = None,
	temperature: str | None = None,
	metric: str | None = None,
	period: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	industry: list | str | None = None,
	state: list | str | None = None,
	district: list | str | None = None,
	org_size: list | str | None = None,
	last_call_result: list | str | None = None,
	last_reply_class: list | str | None = None,
	product: list | str | None = None,
	mine: bool | int | str = False,
	created_by_me: bool | int | str = False,
	due: str | None = None,
	due_from: str | None = None,
	due_to: str | None = None,
	handed_over: bool | int | str = False,
	assigned_to: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""The leads the acting user may see, newest change first: {rows, total}. `view`: all, mine
	(they own it, created it or are assigned it), call_today (their Call today list, in its
	order), follow_up (an open follow-up due by today, earliest first) or called (called at least once, last called
	first; `from_date` and `to_date` without a `metric` keep the leads last called in those
	days). `mine` keeps any view to the leads they own, created or are
	assigned; `created_by_me` to the ones they created or collected through the Lead Bank
	(whoever owns them now: they may read, not change, those). `due` (with
	follow_up) keeps the leads whose earliest open follow-up is overdue, today, tomorrow, in the
	week after (`week`: 2 to 7 days on) or `later`; without it follow_up is overdue and today.
	`due_from` and `due_to` (with follow_up or mine; either may be left out) keep the leads whose
	earliest open follow-up falls in those days, earliest first; on follow_up they take the place
	of `due`. `metric` (with `period`, or `from_date` and
	`to_date`) keeps the leads one number of the overview counts (get_overview). `department`
	keeps one lead department's leads (the acting user still sees only what they may).
	`industry`, `state`, `district`, `org_size` and `product` (a product of the department) each take a value or a list (a JSON list in a
	GET) and keep the leads with any of them; `last_call_result` does the same for the outcome of
	the lead's last call (Connected, Not answered, Busy, Call back, Not interested, Wrong number);
	`last_reply_class` the same for the class of its last email reply (Interested, Question, …).
	`handed_over` keeps the leads handed over from another department (sales.handover).
	`assigned_to` (a user) keeps the leads assigned to them now, whoever owns them: the ones
	whose row names them in `assigned_to`."""
	if view not in VIEWS:
		frappe.throw(_("view must be one of {0}.").format(", ".join(VIEWS)))
	start = max(cint(start), 0)
	page_length = min(max(cint(page_length) or 20, 1), MAX_PAGE_LENGTH)
	days = follow_up_days(due_from, due_to) if view in DUE_DAYS_VIEWS else None
	with acting_as(acting_user) as user:
		filters = lead_filters(stage, owner, segment)
		if source:
			filters[lead_source.field()] = source
		if department:
			filters["tbo_department"] = department
		if cint(handed_over):
			filters["tbo_handed_over"] = 1
		filters.update(lead_category.category_filters(industry, state, district, org_size, product))
		if last_call_result:
			filters["tbo_last_call_result"] = ("in", lead_calls.result_filter(last_call_result))
		if last_reply_class:
			filters["tbo_last_reply_class"] = ("in", replies.class_filter(last_reply_class))
		if temperature:
			if temperature not in TEMPERATURES:
				frappe.throw(_("temperature must be one of {0}.").format(", ".join(TEMPERATURES)))
			filters["tbo_temperature"] = temperature
		if metric:
			board, _allowed = overview_board(
				resolve_period(period, from_date, to_date), from_date, to_date, owner
			)
			filters["name"] = ("in", board.metric_leads(metric) or [""])
		or_filters = search_filters(search)
		order_by = "modified desc"
		if cint(created_by_me):
			filters["name"] = ("in", within(filters, created_by(user)) or [""])
		if cint(mine) or view == "mine":
			filters["name"] = ("in", within(filters, my_leads(user)) or [""])
		if assigned_to:
			filters["name"] = ("in", within(filters, assigned_leads(assigned_to)) or [""])
		if view == "called":
			filters["tbo_last_call_on"] = called_between(from_date, to_date) if not metric else ("is", "set")
			order_by = "tbo_last_call_on desc"
		elif view == "call_today":
			names = call_today_names(user)
			filters["name"] = ("in", within(filters, names) or [""])
		by_due = None
		if days:
			by_due = follow_ups_between(*days)
		elif view == "follow_up":
			by_due = due_follow_ups(clean_due(due))
		if by_due is not None:
			filters["name"] = ("in", within(filters, list(by_due)) or [""])
		# these are ordered here, not by the query, so the page is cut after sorting
		in_memory = view == "call_today" or by_due is not None
		rows = frappe.get_list(
			"Lead",
			filters=filters,
			or_filters=or_filters,
			fields=lead_source.fields(ROW_FIELDS),
			order_by=order_by,
			limit_page_length=0 if in_memory else page_length,
			limit_start=0 if in_memory else start,
		)
		if view == "call_today":
			order = {name: index for index, name in enumerate(names)}
			rows.sort(key=lambda row: order[row.name])
		elif by_due is not None:
			rows.sort(key=lambda row: (by_due[row.name], row.name))
		total = len(rows) if in_memory else count_leads(filters, or_filters)
		if in_memory:
			rows = rows[start : start + page_length]
		return {"rows": serialize_rows(rows), "total": total}


def my_leads(user: str) -> list[str]:
	"""The leads `user` owns, created or has an open assignment on (the list query still applies
	who may see what)."""
	return frappe.get_all(
		"Lead",
		or_filters={
			"lead_owner": user,
			"owner": user,
			"tbo_collected_by": user,
			"name": ("in", assigned_leads(user) or [""]),
		},
		pluck="name",
	)


def assigned_leads(user: str, lead: str | None = None) -> list[str]:
	"""The leads (or only `lead`) assigned to `user` now: an open ToDo, a follow-up included. A
	closed one still lets them read the lead (sales/permissions.py), but it is no longer theirs."""
	filters = {"reference_type": "Lead", "allocated_to": user, "status": "Open"}
	if lead:
		filters["reference_name"] = lead
	return frappe.get_all("ToDo", filters=filters, pluck="reference_name")


def open_assignees(leads: list[str]) -> dict[str, list[str]]:
	"""{lead: the users it is assigned to now}, first assigned first: whoever has an open ToDo on
	it, a follow-up included, as `assigned_leads` counts them."""
	assignees: dict[str, list[str]] = {}
	for todo in frappe.get_all(
		"ToDo",
		filters={
			"reference_type": "Lead",
			"reference_name": ("in", leads or [""]),
			"allocated_to": ("is", "set"),
			"status": "Open",
		},
		fields=["reference_name", "allocated_to"],
		order_by="creation asc",
	):
		users = assignees.setdefault(todo.reference_name, [])
		if todo.allocated_to not in users:
			users.append(todo.allocated_to)
	return assignees


def created_by(user: str) -> list[str]:
	"""The leads `user` created: made by them, or collected by them through the Lead Bank, whose
	leads the integration user inserts (the list query still applies who may see what)."""
	return frappe.get_all("Lead", or_filters={"owner": user, "tbo_collected_by": user}, pluck="name")


def called_between(from_date: str | None, to_date: str | None):
	"""The filter on a lead's last call for the Called view: set, or within the days given."""
	if not (from_date or to_date):
		return ("is", "set")
	start = getdate(from_date) if from_date else getdate("2000-01-01")
	end = getdate(to_date) if to_date else getdate()
	if end < start:
		frappe.throw(_("The end date is before the start date."))
	return ("between", [f"{start} 00:00:00", f"{end} 23:59:59.999999"])


def within(filters: dict, names: list[str]) -> list[str]:
	"""`names` kept to the leads a metric already picked, in their order."""
	if "name" not in filters:
		return names
	picked = set(filters["name"][1])
	return [name for name in names if name in picked]


def lead_filters(stage: str | None, owner: str | None, segment: str | None) -> dict:
	filters = {}
	if stage:
		if stage not in STATUS_NAMES:
			frappe.throw(_("{0} is not a lead stage.").format(stage))
		filters["tbo_stage"] = stage
	if owner:
		filters["lead_owner"] = owner
	if segment:
		if segment not in SEGMENTS:
			frappe.throw(_("{0} is not a segment.").format(segment))
		filters["tbo_segment"] = segment
	return filters


def search_filters(search: str | None) -> dict | None:
	search = (search or "").strip()
	if not search:
		return None
	or_filters = {
		field: ("like", f"%{search}%") for field in ("lead_name", "company_name", "email_id", "mobile_no")
	}
	# a lead's other numbers live in its number rows, not on the Lead
	by_number = numbers.leads_with_digits(search)
	if by_number:
		or_filters["name"] = ("in", by_number)
	return or_filters


def count_leads(filters: dict, or_filters: dict | None) -> int:
	return cint(
		frappe.get_list(
			"Lead", filters=filters, or_filters=or_filters, fields=[aggregate("count", "name", "total")]
		)[0].total
	)


def call_today_names(user: str) -> list[str]:
	"""The user's Call today list, in its order; empty while lead scoring is off."""
	if not scoring_enabled():
		return []
	result = build_call_today(user, size=call_today_size())
	return [row["id"] for row in result["data"]]


def open_follow_ups() -> dict:
	"""{lead: its earliest open follow-up's day}, for every lead that has one."""
	ToDo = frappe.qb.DocType("ToDo")
	return dict(
		(
			frappe.qb.from_(ToDo)
			.select(ToDo.reference_name, Min(ToDo.date))
			.where((ToDo.reference_type == "Lead") & (ToDo.status == OPEN) & ToDo.date.isnotnull())
			.groupby(ToDo.reference_name)
		).run()
	)


def due_bucket(day, today) -> str:
	"""Which of DUE_BUCKETS a follow-up due on `day` is in, seen on `today`."""
	day = getdate(day)
	if day < today:
		return "overdue"
	if day == today:
		return "today"
	if day == add_days(today, 1):
		return "tomorrow"
	return "week" if day <= add_days(today, 7) else "later"


def follow_up_days(due_from: str | None, due_to: str | None) -> tuple | None:
	"""(start, end) of the follow-up days asked for, either None when left out; None for neither."""
	if not (due_from or due_to):
		return None
	start = getdate(due_from) if due_from else None
	end = getdate(due_to) if due_to else None
	if start and end and end < start:
		frappe.throw(_("The end date is before the start date."))
	return start, end


def follow_ups_between(start, end) -> dict:
	"""{lead: its earliest open follow-up's day} for the leads whose day is within start and end
	(either None: open on that side)."""
	return {
		lead: day
		for lead, day in open_follow_ups().items()
		if (not start or getdate(day) >= start) and (not end or getdate(day) <= end)
	}


def clean_due(due: str | None) -> str | None:
	if due and due not in DUE_BUCKETS:
		frappe.throw(_("due must be one of {0}.").format(", ".join(DUE_BUCKETS)))
	return due or None


def due_follow_ups(due: str | None = None) -> dict:
	"""{lead: its earliest open follow-up's day} for the leads in the `due` bucket; none: overdue
	and today, the Follow-up view."""
	today = getdate()
	wanted = {due} if due else {"overdue", "today"}
	return {lead: day for lead, day in open_follow_ups().items() if due_bucket(day, today) in wanted}


# the most meetings one calendar read returns
MAX_CALENDAR_ROWS = 1000
# the most days one calendar read covers (a month view with the days around it)
MAX_CALENDAR_DAYS = 62


@frappe.whitelist()
def get_lead_calendar(
	from_date: str,
	to_date: str,
	mine: bool | int | str = False,
	owner: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""The follow-ups and meetings of the leads the acting user may see, from `from_date` to
	`to_date` (at most MAX_CALENDAR_DAYS), for the hub's lead calendar:
	{follow_ups: [{lead, lead_name, company_name, date, lead_owner, owner_name, tbo_stage}],
	meetings: [{name, lead, lead_name, company_name, scheduled_at, duration_minutes, stage_label,
	status, meeting_type, bde, bde_name, lead_owner}]}. A follow-up is a lead's earliest open
	follow-up day, as on the Follow-up view; a cancelled meeting is left out. `mine` keeps the
	leads they own, created or are assigned, and the meetings they hold; `owner` one person's leads."""
	start, end = getdate(from_date), getdate(to_date)
	if end < start:
		frappe.throw(_("The calendar's end comes before its start."))
	if (end - start).days >= MAX_CALENDAR_DAYS:
		frappe.throw(_("Pick at most {0} days.").format(MAX_CALENDAR_DAYS))
	with acting_as(acting_user) as user:
		days = follow_ups_between(start, end)
		meetings = frappe.get_all(
			MEETING,
			filters={
				"scheduled_at": ("between", [f"{start} 00:00:00", f"{end} 23:59:59"]),
				"status": ("!=", MEETING_CANCELLED),
			},
			fields=[
				"name",
				"lead",
				"scheduled_at",
				"duration_minutes",
				"stage_label",
				"status",
				"meeting_type",
				"bde",
			],
			order_by="scheduled_at asc",
			limit_page_length=MAX_CALENDAR_ROWS,
		)
		filters = {"name": ("in", list(set(days) | {row.lead for row in meetings}) or [""])}
		if owner:
			filters["lead_owner"] = owner
		# what the acting user may see of those leads
		leads = {
			row.name: row
			for row in frappe.get_list(
				"Lead",
				filters=filters,
				fields=["name", "lead_name", "company_name", "lead_owner", "tbo_stage"],
				limit_page_length=0,
			)
		}
		theirs = set(my_leads(user)) if cint(mine) else None
	names = get_full_names(
		{row.lead_owner for row in leads.values() if row.lead_owner}
		| {row.bde for row in meetings if row.bde}
	)
	follow_ups = []
	for lead, day in sorted(days.items(), key=lambda item: (getdate(item[1]), item[0])):
		row = leads.get(lead)
		if not row or (theirs is not None and lead not in theirs):
			continue
		follow_ups.append(
			{
				"lead": lead,
				"lead_name": row.lead_name,
				"company_name": row.company_name,
				"date": getdate(day),
				"lead_owner": row.lead_owner,
				"owner_name": names.get(row.lead_owner),
				"tbo_stage": row.tbo_stage,
			}
		)
	held = []
	for meeting in meetings:
		row = leads.get(meeting.lead)
		if not row or (theirs is not None and meeting.lead not in theirs and meeting.bde != user):
			continue
		held.append(
			{
				**meeting,
				"lead_name": row.lead_name,
				"company_name": row.company_name,
				"lead_owner": row.lead_owner,
				"bde_name": names.get(meeting.bde),
			}
		)
	return {"from_date": start, "to_date": end, "follow_ups": follow_ups, "meetings": held}


@frappe.whitelist()
def get_follow_up_counts(
	owner: str | None = None, mine: bool | int | str = False, acting_user: str | None = None
) -> dict:
	"""{overdue, today, tomorrow, week, later}: how many of the leads the acting user may see
	(`owner`'s, or with `mine` the ones they own, created or are assigned) have their
	earliest open follow-up in each, as list_leads(view="follow_up", due=…) lists them."""
	with acting_as(acting_user) as user:
		filters = lead_filters(None, owner, None)
		if cint(mine):
			filters["name"] = ("in", my_leads(user) or [""])
		today = getdate()
		buckets: dict[str, list] = {bucket: [] for bucket in DUE_BUCKETS}
		for lead, day in open_follow_ups().items():
			buckets[due_bucket(day, today)].append(lead)
		counts = {}
		for bucket, names in buckets.items():
			picked = within(filters, names)
			counts[bucket] = count_leads({**filters, "name": ("in", picked)}, None) if picked else 0
		return counts


def serialize_rows(rows: list) -> list[dict]:
	names = [row.name for row in rows]
	follow_ups = next_follow_ups("Lead", names)
	calls = call_counts("Lead", names)
	assignees = open_assignees(names)
	people = get_full_names({row.lead_owner for row in rows if row.lead_owner}.union(*assignees.values()))
	# where each lead stands with the client, for the list row: two queries for the page
	quotations = latest_quotations(names)
	proposals = latest_proposals(names) if proposals_enabled() else {}
	return [
		{
			"name": row.name,
			"lead_name": row.lead_name,
			"company_name": row.company_name,
			"email_id": row.email_id,
			"mobile_no": row.mobile_no,
			"tbo_stage": row.tbo_stage,
			"last_call_result": row.last_call_result or None,
			"last_call_on": row.last_call_on,
			"last_reply_class": row.last_reply_class,
			"last_reply_on": row.last_reply_on,
			"segment": row.segment,
			"tbo_department": row.tbo_department,
			"tbo_lead_type": row.tbo_lead_type,
			"product": row.product,
			"source": row.source,
			"industry": row.industry,
			"state": row.state,
			"district": row.district,
			"org_size": row.org_size,
			"lead_owner": row.lead_owner,
			"owner_name": people.get(row.lead_owner),
			"assigned_to": [people.get(user) or user for user in assignees.get(row.name, [])],
			"created_by": row.get("created_by"),
			"call_count": calls.get(row.name, 0),
			"score": cint(row.score),
			"next_follow_up": follow_ups.get(row.name),
			"modified": row.modified,
			"latest_quotation": quotations.get(row.name),
			"latest_proposal": proposals.get(row.name),
		}
		for row in rows
	]


# ---------- the overview and the sales scoreboard ----------


def resolve_period(period: str | None, from_date, to_date) -> str:
	"""Dates without a period are a custom range; neither is this month."""
	return period or ("custom" if (from_date or to_date) else "month")


def overview_board(
	period: str,
	from_date,
	to_date,
	owner: str | None,
	board: type[LeadOverview] = LeadOverview,
	source: str | None = None,
	department: str | None = None,
) -> tuple[LeadOverview, list | None]:
	"""(the overview's figures, the scope's owners): the session user's sales scope (their own
	leads, their team's, or everyone's: None), narrowed to `owner` when that person is in it,
	and to one lead `source` and one lead `department` when given.
	`board`: LeadOverview or a figure set built on it (ProposalMoney)."""
	allowed = scope_owners()
	owners = allowed
	if owner:
		if allowed is not None and owner not in allowed:
			frappe.throw(_("{0} is not in your team.").format(owner), frappe.PermissionError)
		owners = [owner]
	start, end = period_range(period, from_date, to_date)
	return board(start, end, owners, source=source, department=department), allowed


@frappe.whitelist()
def get_overview(
	period: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	owner: str | None = None,
	source: str | None = None,
	department: str | None = None,
	stages_on: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""The Leads overview for the acting user's sales scope: totals, the pipeline by stage with
	its value, the funnel, lost reasons, hot leads, and figures by owner, segment and source.
	`period`: week, month, quarter or custom (with `from_date` and `to_date`; dates alone are
	custom too). `source` and `department` count only the leads of that lead source and lead
	department, the AI's counts too. `stages_on` (a date) counts the pipeline and the open leads
	as they stood at the end of that day, from the stage log, said back as `stages_on`."""
	with acting_as(acting_user):
		period = resolve_period(period, from_date, to_date)
		board, allowed = overview_board(
			period, from_date, to_date, owner, source=source, department=department
		)
		board.stages_on = getdate(stages_on) if stages_on else None
		result = board.build_overview()
		result["period"] = period
		result["stages_on"] = board.stages_on
		result["scope"] = (
			"all" if allowed is None else ("own" if allowed == [frappe.session.user] else "team")
		)
		result["people"] = people(allowed)
		result["narrowed"] = board.narrowed_by()
		# the AI's part: the plan of the person picked (else the acting user's own)
		result["ai"] = autopilot.overview_ai(
			owners_of(owner, allowed),
			owner or frappe.session.user,
			board.narrowing if board.narrowed() else None,
		)
		return result


@frappe.whitelist()
def get_lead_analysis(
	period: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	owner: str | None = None,
	source: str | None = None,
	department: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""The overview's Calling performance (per person) and Lead quality (per source, industry,
	district, department and product) for the acting user's sales scope (docs/hub-leads-api.md
	§2.25). `period` as get_overview; `source` and `department` count only the calls and leads
	of that lead source and lead department."""
	with acting_as(acting_user):
		period = resolve_period(period, from_date, to_date)
		board, _allowed = overview_board(
			period, from_date, to_date, owner, LeadAnalysis, source=source, department=department
		)
		return {**board.build_analysis(), "narrowed": board.narrowed_by()}


@frappe.whitelist()
def get_lead_intake(
	from_date: str | None = None,
	to_date: str | None = None,
	owner: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""New leads taken each day from `from_date` to `to_date` (default today, at most 62 days),
	and by whom, for the acting user's sales scope (narrowed to `owner`). Leads copied in from
	the old CRM (`crm_lead_ref` set) are left out: they weren't taken that day. `people` is the
	scope's salespeople (Sales User), so someone who took none still shows."""
	with acting_as(acting_user):
		day = frappe.utils.today()
		start, end = getdate(from_date or day), getdate(to_date or day)
		if (end - start).days >= MAX_INTAKE_DAYS:
			frappe.throw(_("Choose at most {0} days.").format(MAX_INTAKE_DAYS))
		board, allowed = overview_board("custom", start, end, owner)
		result = board.build_intake()
		result["people"] = [
			{"user": row.user, "full_name": row.full_name}
			for row in get_crm_users([owner] if owner else allowed, roles=(SALES_USER,))
		]
		return result


@frappe.whitelist()
def get_my_call_counts(days: int | str = 60, acting_user: str | None = None) -> dict:
	"""The acting user's own calls for My leads: {today, week, month, all_time: {calls,
	connected}, days: [{date, calls, connected}]} for the days with calls in the last `days` days
	(at most 366), newest first; counted as get_daily_report counts `calls_total` and
	`calls_connected`."""
	with acting_as(acting_user) as user:
		return my_calls(user, days=days)


@frappe.whitelist()
def get_daily_report(
	date: str | None = None, owner: str | None = None, acting_user: str | None = None
) -> dict:
	"""The Daily Sales Performance Report for `date` (default today, site time): one row per
	salesperson in the acting user's sales scope, or only `owner` (who must be in it). Counts, and
	the leads and quotations behind the lists; the hub holds the targets and compares.

	Per person, for the day: `calls_total` (TBO Calls the person made or took, answered or not),
	`calls_connected` (answered ones); `fresh_leads` (distinct leads whose first contact, a first
	call or a first move out of New Lead, was that day, by this person) and `follow_up_leads`
	(distinct leads they contacted that day that had been contacted before: a call, a stage move
	or a completed follow-up), the two never overlapping; `positive_leads` (leads that entered
	Positive / Interested that day, listed); `new_quotations` (quotations sent that day, every
	revision, plus proposals sent with no quotation behind them: count, value and items);
	`meetings_held` (meetings scheduled that day that have ended, not cancelled), `follow_ups_done`
	(completed that day), `follow_ups_overdue` (open and past their day now); `new_leads` (created
	that day with the person as owner, old-CRM imports left out, listed). `week_to_date` is
	Monday to `date`: `leads` (new, as above), `meetings`, `proposals` (as `new_quotations`) and
	`follow_ups` (done)."""
	with acting_as(acting_user):
		allowed = scope_owners()
		if owner and allowed is not None and owner not in allowed:
			frappe.throw(_("{0} is not in your team.").format(owner), frappe.PermissionError)
		day = getdate(date or frappe.utils.today())
		users = get_crm_users([owner] if owner else allowed, roles=CRM_ROLES if owner else (SALES_USER,))
		names = [row.user for row in users]
		owners = [owner] if owner else allowed
		report = DailyReport(day, day, owners)
		figures = report.build_day(names)
		week = DailyReport(week_start(day), day, owners).build_week(names)
		return {
			"date": day,
			"week_from": week_start(day),
			"currency": company_currency(),
			"people": [
				{
					"user": row.user,
					"full_name": row.full_name,
					**figures[row.user],
					"week_to_date": week[row.user],
				}
				for row in users
			],
		}


@frappe.whitelist(methods=["POST"])
def log_call(
	lead: str,
	outcome: str,
	note: str | None = None,
	callback_at: str | None = None,
	number: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Log a call the acting user made outside MyOperator on `lead`: `outcome` is Connected, Not
	answered, Busy, Call back (`callback_at` required), Not interested or Wrong number (No answer
	and Voicemail also read as Not answered). It is stored as an outgoing TBO Call by them, the
	single source of calls, and shows on the lead's timeline. It also sets the lead's last call
	result and moves its stage (docs/lead-pipeline.md §2.3). Needs write permission on the
	lead. `number` is the lead's number that was called (default: its main number); a Wrong number
	outcome marks that number Wrong number, and the lead becomes the Wrong Number stage only when
	no usable number is left (docs/lead-numbers.md). Returns {name, status, outcomes, stage}:
	`stage` the one it moved the lead to, else null."""
	with acting_as(acting_user):
		if outcome == "Call back" and not callback_at:
			frappe.throw(_("Say when to call back."))
		call = log_manual_call(lead, outcome, note, number)
		stage = lead_calls.apply_call_outcome(
			lead, outcome, call.started_at, callback_at, number=call.customer_number
		)
		return {
			"name": call.name,
			"status": call.status,
			"outcomes": list(MANUAL_OUTCOMES),
			"stage": stage,
		}


@frappe.whitelist()
def get_proposal_money(
	period: str | None = None,
	from_date: str | None = None,
	to_date: str | None = None,
	owner: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Proposals and the money after them for the acting user's sales scope (narrowed to
	`owner`): in the period, the proposals sent and their value, the value won and the advances
	received; now, every payment split still to come in, with its status, and their total by
	month (docs/hub-leads-api.md §2.8). `period` as get_overview. The hub's integration user
	may ask without `acting_user` for the whole site (the hub's Divisions page, read for Super
	Admins who aren't users here); `owner` is then ignored."""
	if not (acting_user or "").strip() and integration_role() in frappe.get_roles():
		if not erpnext_installed():
			frappe.throw(_("Leads need ERPNext on this site."))
		period = resolve_period(period, from_date, to_date)
		start, end = period_range(period, from_date, to_date)
		result = ProposalMoney(start, end, None).build_money()
		result["period"] = period
		return result
	with acting_as(acting_user):
		period = resolve_period(period, from_date, to_date)
		board, _allowed = overview_board(period, from_date, to_date, owner, ProposalMoney)
		result = board.build_money()
		result["period"] = period
		return result


@frappe.whitelist()
def get_business_overview(
	from_date: str | None = None,
	to_date: str | None = None,
	department: str | None = None,
	include_profit: int | str | bool = 0,
	acting_user: str | None = None,
) -> dict:
	"""The management-only Business overview, company-wide: the pipeline, proposals given,
	onboardings, revenue (invoiced, collected, outstanding), the six-month trend, top clients and
	figures by department (docs/hub-leads-api.md §2.12). Only System Manager and the TBO
	Management role; anyone else is refused whatever their sales scope. `include_profit` adds
	income minus expense from the ledger."""
	with acting_as(acting_user):
		return build_business(from_date, to_date, department, bool(cint(include_profit)))


def owners_of(owner: str | None, allowed: list | None) -> list | None:
	return [owner] if owner else allowed


@frappe.whitelist()
def get_sales_activity(
	from_date: str | None = None, to_date: str | None = None, acting_user: str | None = None
) -> dict:
	"""Each salesperson's CRM activity from `from_date` to `to_date` (counts and totals only),
	for the hub's Sales scoreboard. The hub's integration user may ask without `acting_user`:
	the Scoreboard is open to the whole team and closes its periods at night with nobody signed
	in. Anyone else gets their own sales scope."""
	if not (acting_user or "").strip() and integration_role() in frappe.get_roles():
		if not erpnext_installed():
			frappe.throw(_("Leads need ERPNext on this site."))
		return SalesActivity(from_date, to_date).build_activity()
	with acting_as(acting_user):
		return SalesActivity(from_date, to_date, scope_owners()).build_activity()


# ---------- one lead ----------


@frappe.whitelist()
def get_lead(name: str, acting_user: str | None = None) -> dict:
	"""{lead, timeline, quotations, allowed_stages}: the lead's fields, everything that happened
	on it newest first (notes, calls and logged activity, meetings, stage changes, quotations),
	its quotations, and the stages the acting user may move it to."""
	with acting_as(acting_user):
		return lead_payload(name)


def lead_payload(name: str) -> dict:
	frappe.has_permission("Lead", "read", name, throw=True)
	lead = frappe.get_all("Lead", filters={"name": name}, fields=lead_source.fields(LEAD_DETAIL_FIELDS))[0]
	lead.segment = lead.pop("tbo_segment")
	lead.place = lead_place.place_of(lead)
	for key in (
		"tbo_google_profile_url",
		"tbo_maps_url",
		"tbo_latitude",
		"tbo_longitude",
		"tbo_location_note",
	):
		lead.pop(key)
	lead.prospect = prospect_signals.prospect_of(lead.pop("tbo_web_profile"))
	lead.photo_count = lead_place.photo_count(name)
	lead.district = lead.pop("tbo_district")
	lead.last_call_result = lead.last_call_result or None
	lead.org_size = lead.pop("no_of_employees")
	lead.product_intro = (products.calling_for([name]).get(name) or {}).get("intro_line")
	lead.owner_name = frappe.utils.get_fullname(lead.lead_owner) if lead.lead_owner else None
	lead.deal = lead_opportunity(name)
	lead.won_amount = lead.pop("tbo_won_amount") or None
	lead.quoted_amount = quoted_amount(name)
	# why Closed – Won is refused for now (no proposal sent yet), for the Move stage dialog
	lead.won_refused = None if lead.tbo_stage == CLOSED_WON else won_refusal(name)
	lead.customer = lead_customer.details(lead_customer.customer_of_lead(name))
	lead.next_follow_up = next_follow_ups("Lead", [name]).get(name)
	lead.whatsapp = whatsapp.lead_state(name)
	lead.can_write = bool(frappe.has_permission("Lead", "write", name))  # a flag for the screen - nosemgrep
	lead.can_create_customer = bool(lead.can_write and not lead_customer.refusal(name))
	lead.assigned_to_me = bool(assigned_leads(frappe.session.user, name))
	lead.can_call = can_call()
	lead.numbers = numbers.numbers_of(name)
	lead.can_remove_numbers = numbers.can_remove()
	lead.contacts = contacts.contacts_of(name)
	lead.can_merge = lead_merge.can_merge(lead.tbo_department)
	lead.can_hand_over = bool(lead.can_write and handover.can_hand_over(lead))
	lead.handed_over_by_name = (
		frappe.utils.get_fullname(lead.tbo_handed_over_by) if lead.tbo_handed_over_by else None
	)
	quotations = lead_quotations(name, QUOTATION_FIELDS)
	proposals = lead_proposals(name) if proposals_enabled() else []
	return {
		"lead": lead,
		"timeline": timeline(name, quotations, proposals),
		# staff only: the internal ERPNext Quotation, its desk link and the proposal it prices
		"quotations": [
			{
				**{key: row.get(key) for key in QUOTATION_FIELDS},
				"url": frappe.utils.get_url_to_form("Quotation", row.name),
			}
			for row in quotations
		],
		"proposals": proposals,
		"documents": document_chain(name) if proposals_enabled() else None,
		"billing": lead_billing(name),
		"allowed_stages": [stage for stage in STATUS_NAMES if stage != lead.tbo_stage]
		if lead.can_write
		else [],
	}


def timeline(name: str, quotations: list, proposals: list) -> list[dict]:
	"""Notes, calls and logged activity, meetings, stage changes, quotations and proposals,
	newest first."""
	items = []
	for note in notes_of("Lead", [name]).get(name, []):
		items.append(
			{
				"kind": "note",
				"at": note.creation,
				"who": note.owner,
				"text": plain_text(note.content),
				"ref": note.name,
			}
		)
	items.extend(whatsapp_items(name))
	query, Event, _participant = events_of("Lead", [name])
	events = query.select(
		Event.name, Event.event_category, Event.subject, Event.description, Event.starts_on, Event.owner
	).run(as_dict=True)
	# a call through MyOperator: its length, direction, status, recording and AI summary
	telephony = call_details([event.name for event in events if event.event_category == "Call"])
	for event in events:
		kind = "call" if event.event_category == "Call" else "activity"
		text = plain_text(event.description if kind == "call" else event.subject) or plain_text(event.subject)
		items.append(
			{
				"kind": kind,
				"at": event.starts_on,
				"who": event.owner,
				"text": text,
				"ref": event.name,
				**telephony.get(event.name, {}),
			}
		)
	for meeting in frappe.get_all(
		MEETING,
		filters={"lead": name},
		fields=["name", "stage_label", "status", "scheduled_at", "bde", "discussion_points"],
	):
		items.append(
			{
				"kind": "meeting",
				"at": meeting.scheduled_at,
				"who": meeting.bde,
				"text": f"{meeting.stage_label}: {meeting.status}",
				"ref": meeting.name,
			}
		)
	for change in frappe.get_all(
		"TBO Stage Change",
		filters={"parenttype": "Lead", "parent": name},
		fields=["stage", "previous_stage", "changed_on", "changed_by", "name"],
	):
		items.append(
			{
				"kind": "stage",
				"at": change.changed_on,
				"who": change.changed_by,
				"text": f"{change.previous_stage} → {change.stage}"
				if change.previous_stage
				else change.stage,
				"ref": change.name,
			}
		)
	for quotation in quotations:
		items.append(
			{
				"kind": "quotation",
				"at": quotation.transaction_date,
				"who": None,
				"text": f"{quotation.name}: {quotation.tbo_quote_status or ''}".strip(": "),
				"ref": quotation.name,
			}
		)
	for note in ai_notes(name):
		items.append(
			{
				"kind": "ai",
				"at": note.creation,
				"who": None,
				"text": plain_text(note.content),
				"ref": note.name,
			}
		)
	for proposal in proposals:
		items.append(
			{
				"kind": "proposal",
				"at": proposal.decided_on or proposal.last_viewed_on or proposal.sent_on or proposal.modified,
				"who": None,
				"text": f"{proposal.title}: {proposal.status}",
				"ref": proposal.name,
			}
		)
	names = get_full_names({item["who"] for item in items if item["who"]})
	for item in items:
		item["who_name"] = (
			names.get(item["who"]) if item["who"] else (autopilot.AI_AUTHOR if item["kind"] == "ai" else None)
		)
	items.sort(
		key=lambda item: get_datetime(item["at"]) if item["at"] else get_datetime("1900-01-01"), reverse=True
	)
	return items


def whatsapp_items(name: str) -> list[dict]:
	"""The WhatsApp conversation with the lead (filed by outreach/whatsapp.py): `direction` is
	"incoming" for what the lead wrote, "outgoing" for what we sent."""
	return [
		{
			"kind": "whatsapp",
			"direction": "incoming" if row.sent_or_received == "Received" else "outgoing",
			"at": row.communication_date,
			"who": None if row.sent_or_received == "Received" else row.sender,
			"text": plain_text(row.content),
			"ref": row.name,
		}
		for row in frappe.get_all(
			"Communication",
			filters={
				"reference_doctype": "Lead",
				"reference_name": name,
				"communication_medium": whatsapp.MEDIUM,
			},
			fields=["name", "sent_or_received", "communication_date", "sender", "content"],
			order_by="communication_date desc",
			limit_page_length=WHATSAPP_TIMELINE_LIMIT,
		)
	]


def ai_notes(name: str) -> list:
	"""What the AI did on the lead (autopilot.log_on_timeline), newest first."""
	return frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": "Lead",
			"reference_name": name,
			"comment_type": "Info",
			"comment_by": autopilot.AI_AUTHOR,
		},
		fields=["name", "content", "creation"],
		order_by="creation desc",
	)


# ---------- AI runs leads (docs/smart-leads.md §11) ----------


def require_ai_leads() -> None:
	if not ai_leads_enabled():
		frappe.throw(_("AI runs leads is switched off in TBO Smart Settings."))


@frappe.whitelist()
def get_lead_ai(name: str, acting_user: str | None = None) -> dict:
	"""The lead's "AI suggests": summary, sentiment, intent, next best action, a stage to
	suggest and a drafted message (the stored insight), its health and likely duplicates."""
	with acting_as(acting_user):
		return autopilot.lead_ai(name)


@frappe.whitelist(methods=["POST"])
def refresh_lead_ai(name: str, acting_user: str | None = None) -> dict:
	"""Ask the AI to read the lead again now (write on the lead, once a minute)."""
	with acting_as(acting_user):
		require_ai_leads()
		autopilot.refresh_now(name)
		return autopilot.lead_ai(name)


@frappe.whitelist(methods=["POST"])
def apply_ai_stage(name: str, acting_user: str | None = None) -> dict:
	"""Move the lead to the stage the AI suggested, as the acting user (never Won or Lost).
	Returns the lead as get_lead does."""
	with acting_as(acting_user):
		require_ai_leads()
		autopilot.apply_stage(name)
		return lead_payload(name)


@frappe.whitelist(methods=["POST"])
def dismiss_ai_stage(name: str, acting_user: str | None = None) -> dict:
	"""Drop the AI's stage suggestion."""
	with acting_as(acting_user):
		autopilot.clear_stage(name)
		return autopilot.lead_ai(name)


@frappe.whitelist(methods=["POST"])
def draft_lead_message(name: str, channel: str, language: str = "en", acting_user: str | None = None) -> dict:
	"""An email or WhatsApp text for the acting user to edit and send from their own mail or
	WhatsApp: {channel, subject, text, to?, url?}. Nothing is sent."""
	with acting_as(acting_user):
		if not (ai_leads_enabled() or notes_enabled()):
			frappe.throw(_("AI drafts are switched off in TBO Smart Settings."))
		return autopilot.draft_message(name, channel, language)


@frappe.whitelist(methods=["POST"])
def log_message_sent(name: str, channel: str, text: str, acting_user: str | None = None) -> dict:
	"""The acting user sent a message from their own mail or WhatsApp: log it on the lead as
	theirs. Returns the timeline entry."""
	with acting_as(acting_user) as user:
		if channel not in autopilot.MESSAGE_CHANNELS:
			frappe.throw(_("channel must be whatsapp or email."))
		if not (text or "").strip():
			frappe.throw(_("Write the message first."))
		frappe.has_permission("Lead", "read", name, throw=True)
		event = add_log("Lead", name, channel, text)
		if channel == "email":
			transitions.email_sent(name)
		return {
			"kind": "activity",
			"at": event.starts_on,
			"who": user,
			"who_name": frappe.utils.get_fullname(user),
			"text": plain_text(event.subject),
			"ref": event.name,
		}


# ---------- writes ----------


def parse_data(data) -> dict:
	data = frappe.parse_json(data) if isinstance(data, str) else data
	if not isinstance(data, dict):
		frappe.throw(_("data must be an object."))
	return data


def lead_values(data: dict) -> dict:
	"""The fields the hub sent, under the Lead's names; unknown keys are refused."""
	unknown = sorted(set(data) - set(LEAD_FIELDS) - {"lead_name", "note", "next_follow_up"})
	if unknown:
		frappe.throw(_("Unknown fields: {0}").format(", ".join(unknown)))
	values = lead_category.category_values(
		{LEAD_FIELDS[key]: value for key, value in data.items() if key in LEAD_FIELDS}
	)
	if "source" in values:
		values[lead_source.field()] = values.pop("source")
	if data.get("lead_name") and not (values.get("first_name") or values.get("last_name")):
		first, _space, last = str(data["lead_name"]).strip().partition(" ")
		values.update({"first_name": first, "last_name": last})
	if values.get("tbo_segment") and values["tbo_segment"] not in SEGMENTS:
		frappe.throw(_("{0} is not a segment.").format(values["tbo_segment"]))
	if values.get("tbo_lead_type") and values["tbo_lead_type"] not in departments.LEAD_TYPES:
		frappe.throw(_("{0} is not a lead type.").format(values["tbo_lead_type"]))
	return values


def schedule_follow_up(lead, due) -> None:
	"""A follow-up for the lead's owner on `due`, unless one is already open for that day."""
	if not due:
		return
	if next_follow_ups("Lead", [lead.name]).get(lead.name) == getdate(due):
		return
	add_follow_up_task(
		"Lead", lead.name, due, assigned_to=lead.lead_owner or frappe.session.user, task_type=FOLLOW_UP_TYPE
	)


def check_owner(owner: str | None) -> None:
	"""A lead may be given to someone else only as the app's Assign to allows (their team)."""
	if owner and owner != frappe.session.user:
		check_assignee(get_capabilities(), owner)


@frappe.whitelist(methods=["POST"])
def create_lead(
	data: dict | str, allow_duplicate: int | str | bool = 0, acting_user: str | None = None
) -> dict:
	"""A new lead (owner: the acting user unless `lead_owner` names someone they may assign to,
	or, with the owner left empty in a Round robin department, its next member), with `note` as
	its first note. A lead whose email or phone another lead has is refused with
	DuplicateEntryError "Possible duplicate of <lead> (<owner>)" (the matches are in the response)
	unless `allow_duplicate` is 1. Returns it as get_lead does."""
	with acting_as(acting_user) as user:
		data = parse_data(data)
		values = lead_values(data)
		note = data.get("note")
		if not (values.get("first_name") or values.get("company_name")):
			frappe.throw(_("Give the lead a name or a company."))
		check_owner(values.get("lead_owner"))
		if not cint(allow_duplicate):
			duplicates.refuse_duplicate(
				values.get("email_id"),
				values.get("mobile_no") or values.get("phone"),
				values.get("company_name"),
			)
		lead = frappe.new_doc("Lead")
		lead.update({"lead_owner": user, **values})
		lead.company = company_scope.lead_company(owner=values.get("lead_owner") or user)
		if not lead.company and get_default_company():
			# left to ERPNext the lead would get the default company, a group, which it refuses
			frappe.throw(_("Pick the company this lead is for: switch from All companies to one company."))
		# with the owner left empty, a Round robin department gives the lead to its next member
		lead.flags.round_robin = not values.get("lead_owner") and is_round_robin(values.get("tbo_department"))
		lead.insert()
		schedule_follow_up(lead, data.get("next_follow_up"))
		if (note or "").strip():
			add_comment_note("Lead", lead.name, note)
		return lead_payload(lead.name)


@frappe.whitelist(methods=["POST"])
def update_lead(name: str, data: dict | str, acting_user: str | None = None) -> dict:
	"""Change the lead's fields (not its stage: set_stage). Needs write on the lead."""
	with acting_as(acting_user):
		data = parse_data(data)
		if "note" in data:
			frappe.throw(_("Add notes with add_note."))
		values = lead_values(data)
		lead = frappe.get_doc("Lead", name)
		lead.check_permission("write")
		if "lead_owner" in values and values["lead_owner"] != lead.lead_owner:
			check_owner(values["lead_owner"])
		lead.update(values)
		lead.save()
		schedule_follow_up(lead, data.get("next_follow_up"))
		return lead_payload(name)


@frappe.whitelist()
def get_handover_choices(name: str, acting_user: str | None = None) -> dict:
	"""{can_hand_over, departments: [{name, lead_type, members: [{user, full_name}]}]}: where the
	acting user may hand lead `name` over to (sales.handover)."""
	with acting_as(acting_user):
		lead = frappe.get_doc("Lead", name)
		lead.check_permission("read")
		allowed = handover.can_hand_over(lead)
		return {"can_hand_over": allowed, "departments": handover.choices(lead) if allowed else []}


@frappe.whitelist(methods=["POST"])
def handover_lead(
	name: str, department: str, owner: str, reason: str, acting_user: str | None = None
) -> dict:
	"""Hands lead `name` over to `department`, owned by `owner` (one of its members), for
	`reason`: the lead is flagged as handed over and the move noted on it. Returns the lead as
	get_lead does, read as the acting user (who may no longer see it: then {handed_over: name})."""
	with acting_as(acting_user):
		handover.hand_over(name, department, owner, reason)
		if not frappe.has_permission("Lead", "read", name):
			return {"handed_over": name}
		return lead_payload(name)


@frappe.whitelist()
def get_lead_photos(lead: str, acting_user: str | None = None) -> list[dict]:
	"""The lead's photos, newest first: [{name, file_name, file_url, file_size, caption,
	uploaded_by, uploaded_by_name, uploaded_on}]. `file_url` is private: show a photo through
	get_lead_photo."""
	with acting_as(acting_user):
		return lead_place.get_photos(lead)


@frappe.whitelist(methods=["POST"])
def upload_lead_photo(
	lead: str, filename: str, content: str, caption: str | None = None, acting_user: str | None = None
) -> dict:
	"""A photo on the lead (`content` base64; PNG, JPEG or WebP, at most 10 MB; at most 20 per
	lead). Needs write on the lead. Returns the photo as get_lead_photos lists it."""
	with acting_as(acting_user):
		return lead_place.add_photo(lead, filename, decode(content), caption)


@frappe.whitelist(methods=["POST"])
def delete_lead_photo(lead: str, file: str, acting_user: str | None = None) -> dict:
	"""Delete a photo: who added it, the lead's owner or a manager (with write on the lead)."""
	with acting_as(acting_user):
		lead_place.remove_photo(lead, file)
		return {"deleted": file}


@frappe.whitelist()
def get_lead_photo(lead: str, file: str, thumb: int | str = 0, acting_user: str | None = None) -> None:
	"""The photo's image bytes (`thumb` 1: a JPEG of at most 480 px) to anyone who may read the
	lead; the response is the file, not JSON."""
	with acting_as(acting_user):
		content, mime, name = lead_place.photo_bytes(lead, file, thumb)
	frappe.local.response.filename = name
	frappe.local.response.filecontent = content
	frappe.local.response.content_type = mime
	frappe.local.response.display_content_as = "inline"
	frappe.local.response.type = "download"


@frappe.whitelist()
def get_lead_files(lead: str, acting_user: str | None = None) -> list[dict]:
	"""The lead's attachments (every file on it but its photos), newest first: [{name,
	file_name, file_size, uploaded_by, uploaded_by_name, uploaded_on, can_delete}]. Show one
	through get_lead_file."""
	with acting_as(acting_user):
		return lead_files.get_files(lead)


@frappe.whitelist(methods=["POST"])
def upload_lead_file(lead: str, filename: str, content: str, acting_user: str | None = None) -> dict:
	"""A file on the lead (`content` base64; at most 10 MB, 50 per lead, of the types
	lead_files.TYPES lists, told by the name). Needs write on the lead. Returns the file as
	get_lead_files lists it."""
	with acting_as(acting_user):
		return lead_files.add_file(lead, filename, decode(content))


@frappe.whitelist(methods=["POST"])
def delete_lead_file(lead: str, file: str, acting_user: str | None = None) -> dict:
	"""Delete a file: who added it, the lead's owner or a manager (with write on the lead)."""
	with acting_as(acting_user):
		lead_files.remove_file(lead, file)
		return {"deleted": file}


@frappe.whitelist()
def get_lead_file(lead: str, file: str, acting_user: str | None = None) -> None:
	"""The file's bytes to anyone who may read the lead; the response is the file, not JSON."""
	with acting_as(acting_user):
		content, mime, name = lead_files.file_bytes(lead, file)
	frappe.local.response.filename = name
	frappe.local.response.filecontent = content
	frappe.local.response.content_type = mime
	frappe.local.response.display_content_as = "attachment"
	frappe.local.response.type = "download"


@frappe.whitelist(methods=["POST"])
def set_stage(
	name: str,
	stage: str,
	note: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Move the lead to `stage`. Closed – Lost needs `note`, its lost reason (Not Interested, Wrong Number and Small Business fill their own) (a lost reason's name,
	or free text, saved as "Other" with the text); for any other stage `note` is added as a
	note."""
	with acting_as(acting_user):
		if needs_lost_reason(stage):
			set_lead_stage(name, stage, note)
		else:
			set_lead_stage(name, stage)
			if (note or "").strip():
				add_comment_note("Lead", name, note)
		return lead_payload(name)


@frappe.whitelist(methods=["POST"])
def add_lead_number(
	lead: str,
	number: str,
	label: str | None = None,
	person: str | None = None,
	designation: str | None = None,
	make_primary: int | str | bool = 0,
	note: str | None = None,
	on_call: int | str | bool = 0,
	acting_user: str | None = None,
) -> dict:
	"""Add a contact number to a lead the acting user may write (docs/lead-numbers.md). `label` is
	Mobile (default), Office, WhatsApp, Decision-maker or Other; `make_primary` 1 makes it the
	main number (the old one stays, marked Old); `on_call` 1 records it as added on a call. A
	number the lead already uses is refused, and so is one another lead has (one lead per
	number). Returns {numbers}."""
	with acting_as(acting_user):
		return numbers.add_lead_number(
			lead, number, label, person, designation, bool(cint(make_primary)), note, bool(cint(on_call))
		)


@frappe.whitelist(methods=["POST"])
def update_lead_number(
	lead: str,
	number_id: str,
	status: str | None = None,
	label: str | None = None,
	person: str | None = None,
	designation: str | None = None,
	make_primary: int | str | bool = 0,
	note: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Change a number's `status` (Active, Not reachable, Wrong number, Old), `label`, `person`,
	`designation` or `note`, or `make_primary` 1. A main number that stops being usable hands
	over to the next usable one. Needs write on the lead. Returns {numbers}."""
	with acting_as(acting_user):
		return numbers.update_lead_number(
			lead, number_id, status, label, person, designation, bool(cint(make_primary)), note
		)


@frappe.whitelist(methods=["POST"])
def remove_lead_number(lead: str, number_id: str, acting_user: str | None = None) -> dict:
	"""Take a number off the lead for good: System Manager and Sales Manager only (403 for anyone
	else, who marks it Old or Wrong number instead). Returns {numbers}."""
	with acting_as(acting_user):
		return numbers.remove_lead_number(lead, number_id)


@frappe.whitelist(methods=["POST"])
def add_note(name: str, note: str, acting_user: str | None = None) -> dict:
	"""A note on the lead by the acting user (who may read it). Returns the timeline entry."""
	with acting_as(acting_user) as user:
		if not (note or "").strip():
			frappe.throw(_("Write the note first."))
		frappe.has_permission("Lead", "read", name, throw=True)
		comment = add_comment_note("Lead", name, note)
		return {
			"kind": "note",
			"at": comment.creation,
			"who": user,
			"who_name": frappe.utils.get_fullname(user),
			"text": plain_text(comment.content),
			"ref": comment.name,
		}


# ---------- categories (docs/hub-leads-api.md §2.11) ----------


@frappe.whitelist()
def get_category_counts(acting_user: str | None = None) -> dict:
	"""{industry, state, district, org_size, product, last_call_result, last_reply_class}: each {value: number of leads}
	over the leads the acting user may see."""
	with acting_as(acting_user):
		return {
			**lead_category.get_counts(),
			"last_call_result": lead_calls.get_counts(),
			"last_reply_class": replies.get_counts(),
		}


@frappe.whitelist(methods=["POST"])
def add_industry(name: str, acting_user: str | None = None) -> dict:
	"""A new Industry Type for the pick list (a System Manager or Sales Manager): {name, created}."""
	with acting_as(acting_user):
		return lead_category.add_industry(name)


@frappe.whitelist(methods=["POST"])
def bulk_set_lead_category(leads: list | str, values: dict | str, acting_user: str | None = None) -> dict:
	"""Set `industry`, `state`, `district`, `org_size` and/or `product` (in `values`; "" clears one)
	on up to 500 leads: {updated, skipped: [{name, reason}]}. The first four need a System Manager
	or Sales Manager; `product` alone also a head of the leads' department (a lead whose department
	lacks the product, or that the person does not manage, is skipped)."""
	with acting_as(acting_user):
		return lead_category.bulk_set(leads, parse_data(values))


@frappe.whitelist(methods=["POST"])
def bulk_update_leads(leads: list | str, values: dict | str, acting_user: str | None = None) -> dict:
	"""Bulk edit: set `lead_owner`, `stage` (with `lost_reason` for Closed – Lost; not Closed – Won
	or Proposal Sent), `source`, `segment`, `city`, `next_follow_up` and/or the categories, and
	assign them to one more person (`assign_to`; the owner stays), on up to 500 leads:
	{updated, skipped: [{name, reason}]}. A System Manager or Sales Manager; categories alone
	follow bulk_set_lead_category (bulk_edit.bulk_update)."""
	with acting_as(acting_user):
		return bulk_edit.bulk_update(leads, parse_data(values))


# ---------- duplicates and stale leads (docs/lead-departments.md §6, §7) ----------


@frappe.whitelist()
def find_duplicate_leads(
	email: str | None = None,
	phone: str | None = None,
	company: str | None = None,
	exclude: str | None = None,
	acting_user: str | None = None,
) -> list[dict]:
	"""Up to 5 leads with this email, phone (last 10 digits) or company (case-insensitive,
	exact): [{name, lead_name, company_name, email_id, mobile_no, lead_owner, owner_name,
	tbo_stage, matched_on}], matched_on being some of "email", "phone", "company". `exclude` is
	a lead to leave out (the one being edited). It searches every lead, not only those the
	acting user may see, so nobody works an enquiry a colleague already has; a lead they may not
	read comes back without its email and number."""
	with acting_as(acting_user):
		return duplicates.for_reader(duplicates.find_duplicates(email, phone, company, exclude))


@frappe.whitelist()
def find_company_leads(
	company: str | None = None,
	department: str | None = None,
	city: str | None = None,
	pincode: str | None = None,
	website: str | None = None,
	exclude: str | None = None,
	acting_user: str | None = None,
) -> list[dict]:
	"""The leads of the same company in `department`, the open one first (duplicates.company_leads):
	the same name (case-insensitive, exact) and the same city and pincode or the same website.
	The hub asks this before a new lead is made, as a second lead of the company is refused
	(sales.contacts): the person is added to the first one as a contact instead. Like
	find_duplicate_leads it searches every lead; one the acting user may not read comes back
	without its email and number."""
	with acting_as(acting_user):
		return duplicates.for_reader(
			duplicates.company_leads(company, department, city, pincode, website, exclude)
		)


@frappe.whitelist(methods=["POST"])
def add_lead_contact(
	lead: str,
	contact_name: str,
	designation: str | None = None,
	email_id: str | None = None,
	mobile_no: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Add a person to `lead` as a contact instead of making a second lead for their company
	(sales.contacts): their mobile becomes one of the lead's numbers and its owner is told.
	{lead, contacts, can_read}."""
	with acting_as(acting_user):
		return contacts.add_contact(lead, contact_name, designation, email_id, mobile_no)


@frappe.whitelist(methods=["POST"])
def create_lead_customer(
	name: str, link_existing: int | str | bool = 0, acting_user: str | None = None
) -> dict:
	"""Make the lead's ERPNext Customer once its proposal has gone and it is in Proposal Sent
	(sales.lead_customer). Returns it as get_lead does; or {existing: Customer}, with nothing
	written, when a Customer already has the client's name: `link_existing` 1 links it."""
	with acting_as(acting_user):
		existing = lead_customer.create(name, bool(cint(link_existing)))
		return {"existing": existing} if existing else lead_payload(name)


@frappe.whitelist()
def get_merge_preview(first: str, second: str, acting_user: str | None = None) -> dict:
	"""{leads: [Summary, Summary]} for the merge dialog (docs/hub-leads-api.md §2.26): each lead's name,
	company, email, main number, stage, owner, creation, numbers, `new_numbers` (how many of them the
	other lead lacks) and `counts` of what sits on it. Same people as `merge_leads`."""
	with acting_as(acting_user):
		return lead_merge.preview(first, second)


@frappe.whitelist(methods=["POST"])
def merge_leads(keep: str, merge: str, acting_user: str | None = None) -> dict:
	"""Merge lead `merge` into `keep`: its numbers, empty fields and everything linked move to
	`keep`, and `merge` is deleted. A manager, or the head of the leads' department. Returns the
	kept lead as get_lead does."""
	with acting_as(acting_user):
		return lead_payload(lead_merge.merge_leads(keep, merge))


@frappe.whitelist()
def get_stale_leads(days: int | str = 3, acting_user: str | None = None) -> list[dict]:
	"""The open leads (not Closed – Won, Closed – Lost or On Hold) the acting user may see that
	have had no activity for `days` days, longest quiet first: [{name, lead_name, company_name,
	lead_owner, tbo_department, tbo_stage, last_activity_on, idle_days}]. A department's own
	`stale_after_days`, when set, replaces `days` for its leads."""
	with acting_as(acting_user):
		return stale.stale_leads(max(cint(days), 1))


# ---------- the segment rate card (docs/lead-pipeline.md §9.8) ----------


@frappe.whitelist()
def get_rate_card(acting_user: str | None = None) -> dict:
	"""Each segment's price list and discount band, and every service's rates; `can_edit` says
	whether the acting user may change them (the roles that edit presets and prices)."""
	with acting_as(acting_user):
		require_quotations()
		return rate_card.get_rate_card()


@frappe.whitelist(methods=["POST"])
def save_rate_card(rows: list | str, acting_user: str | None = None) -> dict:
	"""Replace the segments' price lists and bands; returns the rate card."""
	with acting_as(acting_user):
		require_quotations()
		rows = frappe.parse_json(rows) if isinstance(rows, str) else rows
		return rate_card.save_rate_card(rows)


@frappe.whitelist(methods=["POST"])
def set_segment_rate(
	item_code: str, rate: float | str, segment: str | None = None, acting_user: str | None = None
) -> dict:
	"""A service's rate on the segment's own price list (no segment: the selling price list)."""
	with acting_as(acting_user):
		require_quotations()
		return {
			"item_code": item_code,
			"segment": segment or None,
			"rate": rate_card.set_segment_rate(item_code, flt(rate), segment or None),
		}


# ---------- lead departments (docs/lead-departments.md) ----------


@frappe.whitelist()
def get_lead_departments(acting_user: str | None = None) -> list[dict]:
	"""Every lead department, inactive ones too, to any lead user: [{name, department_name,
	lead_type, is_active, heads, viewers, members, products}] (heads, viewers and members: [{user, full_name}];
	products: [{product_name, is_active, intro_line, website}], switched-off ones too)."""
	with acting_as(acting_user):
		return departments.get_departments()


@frappe.whitelist(methods=["POST"])
def save_lead_department(values: dict | str, name: str | None = None, acting_user: str | None = None) -> dict:
	"""Create (no `name`) or update a lead department. `values`: department_name (new only),
	lead_type, is_active, heads, viewers and members (lists of user emails; a list given replaces the
	old one), products (a list of {product_name, is_active, intro_line, website}; it replaces the
	old list, a name is unique within the department) and the call-batch rules. Sales Manager or System Manager only (PermissionError otherwise). Returns the
	department as get_lead_departments lists it."""
	with acting_as(acting_user):
		return departments.save_department(parse_data(values), name or None)


@frappe.whitelist(methods=["POST"])
def set_lead_department_active(name: str, active: int | str | bool, acting_user: str | None = None) -> dict:
	"""Switch a department on or off (off: no new leads; its heads see nothing more of it).
	Same people as save_lead_department. Returns the department."""
	with acting_as(acting_user):
		return departments.set_active(name, active)


# ---------- today's calls (docs/call-batches.md) ----------


@frappe.whitelist()
def get_my_calls(acting_user: str | None = None) -> dict:
	"""The acting user's call queue: {enabled, reason?, date, batch: {name, slot, department,
	starts_at, ends_at, seconds_left, batches} | null, counts: {size, called, connected, pending,
	scheduled, overdue}, today: {size, called, connected}, pending: [Call], scheduled: [Call],
	overdue: [Call], can_call, next_batch: {allowed, reason}, next_slot: {label, starts_at} | null}.
	Call = {item, batch, slot, lead, priority, reason, is_repeat, retry_at, attempts,
	batch_ends_at, product, intro_line, calling_for (the product, else the department's name),
	summary: {name, lead_name, company_name, industry, district, phone, stage, temperature,
	last_note, next_step, wrong_number}}; batch also carries campaign_product; `focus` is what
	the person is calling for ({department, product, district} | null) and `focus_options` what
	they may pick (docs/hub-leads-api.md §2.21). Calls made another way since (MyOperator,
	Log call) are counted first."""
	with acting_as(acting_user):
		return call_reads.get_my_calls()


@frappe.whitelist()
def get_member_calls(user: str, acting_user: str | None = None) -> dict:
	"""A member's Today's calls, read-only, for the people who plan or view one of their departments
	on Assign leads: get_my_calls' queue with nothing to act on, plus `member` {user, full_name}
	and `called` (the day's calls made, newest first: Call + outcome, called_at, note).
	PermissionError for anyone else."""
	with acting_as(acting_user):
		return call_reads.get_member_calls(user)


@frappe.whitelist()
def get_member_call_history(
	user: str,
	department: str,
	from_date: str,
	to_date: str,
	with_calls: int | str = 0,
	acting_user: str | None = None,
) -> dict:
	"""The leads handed to a member on past days and how many they called, for the people who plan
	or view the department: {user, department, from_date, to_date, totals, days: [{date, size,
	called, connected}]}, plus `calls` (Call + outcome, called_at, note) with `with_calls`. At most
	92 days. PermissionError for anyone else."""
	with acting_as(acting_user):
		return call_reads.get_member_call_history(user, department, from_date, to_date, with_calls)


@frappe.whitelist(methods=["POST"])
def get_next_batch(
	department: str | None = None,
	industry: str | None = None,
	state: str | None = None,
	district: str | None = None,
	product: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Hand the acting user their next batch: {created, reason, batch?, slot?, size?}. Nothing
	is created while calls are pending, overdue calls pass the department's limit, the daily cap
	is reached or no slot is open; `reason` says which. `industry`, `state`, `district` and
	`product` narrow the new leads of this batch (blank: the department's campaign filter)."""
	with acting_as(acting_user):
		return call_reads.get_next_batch(department or None, industry, state, district, product)


@frappe.whitelist(methods=["POST"])
def set_calling_focus(
	department: str | None = None,
	product: str | None = None,
	district: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Save what the acting user is calling for (a department of theirs with daily calls, one of
	its active products, a district; all but the department optional) and start the next batch for
	it when the rules allow: {focus: {department, product, district} | null, label, message,
	next_batch: {created, reason, size?, slot?}}. A blank department clears the choice. A
	department's campaign product or district (a manager's limit) is the only choice."""
	with acting_as(acting_user):
		return call_reads.set_calling_focus(department or None, product or None, district or None)


@frappe.whitelist(methods=["POST"])
def record_call_outcome(
	batch_item: str,
	outcome: str,
	note: str | None = None,
	callback_at: str | None = None,
	number: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Record the call for one queue item (its `item`): `outcome` is Connected, Not answered, Busy,
	Call back (`callback_at` required), Not interested or Wrong number. The call is logged as
	log_call does; the item leaves the queue. Not answered and Busy come back once, two hours
	later, if the batch is still running; `callback_at` on Connected sets the lead's next
	follow-up. `number` is the lead's number that was called (default: its main number), the one a
	Wrong number marks. Returns {item, outcome, retry_at}."""
	with acting_as(acting_user):
		return call_outcomes.record(batch_item, outcome, note, callback_at, number)


@frappe.whitelist()
def get_call_plans(acting_user: str | None = None) -> dict:
	"""Managers and department heads: who is handed which product and how many calls per slot
	(docs/call-batches.md §11): {date, departments: [{department, slots: [{label, start_time,
	end_time, size}], products: [{product_name, intro_line}], campaign_product, campaign_district,
	pull_unassigned, unassigned: {product: leads}, industries, unassigned_industries: {industry:
	leads}, districts, unassigned_districts: {district: {products, industries}}, members: [{user,
	full_name, product, industry, district, sizes: {slot: calls}, total, has_plan, today: {size,
	called}, leads}], can_edit}]}. A Sales Manager sees every department
	with batches on, a head theirs, a viewer theirs with can_edit false (read-only); anyone else
	gets PermissionError."""
	with acting_as(acting_user):
		return call_plans.get_call_plans()


@frappe.whitelist(methods=["POST"])
def save_call_plan(
	department: str,
	users: list | str,
	product: str | None = None,
	sizes: dict | str | None = None,
	clear: int | str | bool = 0,
	industry: str | None = None,
	district: str | None = None,
	slot_districts: dict | str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Set the call plan of `users` (members of `department`): the `product` they are handed
	(blank: any), the `industry` (a department without products plans by industry; blank: any),
	the `district` (blank: any; the department's campaign district is the only one it can take)
	and `sizes` ({slot label: calls, 0 to 500}), or `slot_districts` ({slot label: [{district,
	calls}]}, a blank district is Mixed) to split slots by district; `clear` removes it. Same
	people as get_call_plans (a head only for their departments). Returns that department as
	get_call_plans lists it. The plan counts from the next slot or the next batch asked for."""
	with acting_as(acting_user):
		return call_plans.save_call_plan(
			department, users, product, sizes, cint(clear), industry, district, slot_districts
		)


@frappe.whitelist()
def get_department_leads(
	department: str,
	owner: str | None = None,
	product: str | None = None,
	search: str | None = None,
	start: int | str = 0,
	page_length: int | str = 50,
	industry: str | None = None,
	district: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""A page of a department's open leads, for the people who plan it (get_call_plans): `owner`
	a member's (blank: the unassigned ones), `product`, `industry` or `district` ("-" for none),
	`search` on name, company or phone. {rows: [{name, lead_name, company_name, product, industry,
	district, stage, temperature, phone, modified}], total, products: {product: leads}, industries:
	{industry: leads}, districts: {district: leads}} (docs/call-batches.md §12)."""
	with acting_as(acting_user):
		return call_handout.department_leads(
			department, owner, product, search, start, page_length, industry, district
		)


@frappe.whitelist(methods=["POST"])
def assign_leads(
	department: str,
	user: str,
	leads: list | str | None = None,
	count: int | str = 0,
	product: str | None = None,
	industry: str | None = None,
	district: str | None = None,
	acting_user: str | None = None,
) -> dict:
	"""Give a member the `leads` named (moving them from whoever had them), or else the next
	`count` unassigned open leads (of `product`, `industry` and `district`). At most 500.
	{assigned, queued, skipped: [{name, reason}]}: `queued` are in the member's Today's calls now.
	Same people as get_call_plans."""
	with acting_as(acting_user):
		return call_handout.assign_leads(department, user, leads, count, product, industry, district)


@frappe.whitelist(methods=["POST"])
def unassign_leads(department: str, leads: list | str, acting_user: str | None = None) -> dict:
	"""Take the `leads` back to the department's unassigned pool: {unassigned, skipped}. Same
	people as get_call_plans."""
	with acting_as(acting_user):
		return call_handout.unassign_leads(department, leads)


@frappe.whitelist()
def get_call_batches_report(date: str | None = None, acting_user: str | None = None) -> dict:
	"""Managers and department heads: the day's batches per person: {date, people: [{user,
	user_name, department, size, called, connected, overdue, batches: [{name, slot, status,
	starts_at, ends_at, size, called, connected, overdue}]}], totals}."""
	with acting_as(acting_user):
		return call_reads.get_call_batches_report(date)


# ---------- find prospects (docs/prospecting.md) ----------


@frappe.whitelist(methods=["POST"])
def estimate_prospect_run(values: dict | str, acting_user: str | None = None) -> dict:
	"""Create a prospect run (or, with `name` in `values`, estimate a draft again) and price it.
	`values`: industry, state, districts (a list or lines), provider (OpenStreetMap, DataForSEO or
	Serper), max_results, department, product (one of the department's active products; the new
	leads get it), require_phone. Nothing is searched or paid for yet. Managers
	and the department's head only (PermissionError). Returns the run: {name, status "Estimated",
	estimated_cost (USD), expected_count, estimate_note, ...}."""
	with acting_as(acting_user):
		return prospect_runs.estimate_run(values)


@frappe.whitelist(methods=["POST"])
def start_prospect_run(name: str, acting_user: str | None = None) -> dict:
	"""Start an estimated run in the background; refused when a paid run would pass the monthly
	cap. Returns the run, Running."""
	with acting_as(acting_user):
		return prospect_runs.start_run(name)


@frappe.whitelist()
def get_prospect_runs(acting_user: str | None = None) -> list[dict]:
	"""The newest 50 runs the acting user may see: managers all, a head their department's."""
	with acting_as(acting_user):
		return prospect_runs.list_runs()


@frappe.whitelist()
def get_prospect_run(name: str, acting_user: str | None = None) -> dict:
	"""One run with its log and the leads it created: {..., log, leads: [{name, company_name,
	phone, website, city, stage, owner, why_call}]}."""
	with acting_as(acting_user):
		return prospect_runs.read_run(name)
