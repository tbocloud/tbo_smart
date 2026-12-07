"""Calls from MyOperator, CallerDesk or Bonvoice onto leads (docs/telephony-myoperator.md §3,
docs/telephony-callerdesk.md, docs/telephony-bonvoice.md).

The webhook only stores the call (`receive`, a TBO Call keyed by the provider's call ID, so a
retried or repeated event changes nothing) and queues `process_call`, which finds the lead (the
click-to-call that started it, else the number), creates one for an unknown caller, writes the
call Event on the lead as the agent, adds a "Call back" task for a missed call, and queues the
recording's download and the AI summary.
"""

import json
from contextlib import contextmanager
from uuid import uuid4

import frappe
import requests
from frappe import _
from frappe.query_builder import CustomFunction
from frappe.query_builder.functions import Coalesce, Count, Sum
from frappe.utils import (
	add_days,
	add_to_date,
	cint,
	escape_html,
	getdate,
	now_datetime,
	time_diff_in_seconds,
	today,
)

from tbo_smart import lead_source
from tbo_smart.lead_pipeline.call_outcomes import apply_call_outcome
from tbo_smart.lead_pipeline.statuses import OPEN_STATUSES
from tbo_smart.sales import numbers
from tbo_smart.sales.activities import CALL, CANCELLED, OPEN, add_event, add_follow_up_task
from tbo_smart.sales.call_batches import BUSY
from tbo_smart.sales.stages import system_save
from tbo_smart.smart_leads import FOLLOW_UP_TYPE
from tbo_smart.smart_leads.utils import match_digits, normalise_phone, phone_tail
from tbo_smart.telephony import (
	AGENT_PICKED,
	AGENT_SIDE_STATUSES,
	ANSWERED,
	BONVOICE,
	BUSY_STATUSES,
	CALLERDESK,
	ENDED,
	INCOMING,
	LEAD_SOURCE,
	LIVE_EVENT,
	MANUAL_OUTCOMES,
	MISSED,
	ON_CALL,
	OUTGOING,
	RINGING,
	SETTINGS,
	bonvoice,
	callerdesk,
	min_summary_seconds,
	myoperator,
	provider,
	recording_days,
	secret,
	setting,
	summary_enabled,
	telephony_enabled,
)

DOCTYPE = "TBO Call"
AGENT_DOCTYPE = "TBO Telephony Agent"
REFERENCE_KEY = "tbo_smart:telephony:ref:{}"
REFERENCE_SECONDS = 6 * 60 * 60
DIAL_LOCK_KEY = "tbo_smart:telephony:dialing:{}"
DIAL_LOCK_SECONDS = 15
RECORDING_WAIT_SECONDS = 60 * 60
MANUAL_EVENT = "manual"
# a result recorded by hand and the provider's report of the same call arrive this far apart at most
SAME_CALL_MINUTES = 30
LAST_DIAL_KEY = "tbo_smart:telephony:last_dial:{}:{}"
# the provider's clock and ours may differ by this much
DIAL_SLACK_SECONDS = 30
RECONCILE_LOCK_KEY = "tbo_smart:telephony:reconcile"
RECONCILE_LOCK_SECONDS = 5 * 60
RECONCILE_USER_KEY = "tbo_smart:telephony:refresh:{}"
RECONCILE_USER_SECONDS = 20
LIVE_CALLS_KEY = "tbo_smart:telephony:live_calls"
LIVE_CALLS_SECONDS = 3
LIVE_SEEN_KEY = "tbo_smart:telephony:live_seen:{}"
# CallerDesk's list may miss a call for a moment between two of its stages
LIVE_GONE_SECONDS = 6
# a Bonvoice click-to-call still open this long after its last live event has lost its Call Hangup
BONVOICE_STUCK_MINUTES = 5
# a phone rings for well under this long: a call never listed by then was never picked up
NO_PICKUP_SECONDS = 75
INCOMING_SECONDS = 60
LIVE_STATES = {RINGING: "ringing", AGENT_PICKED: "ringing_lead", ON_CALL: "on_call"}
MAX_RECORDING_BYTES = 50 * 1024 * 1024
DOWNLOAD_TIMEOUT = 60
PHONE_FIELDS = ("mobile_no", "phone", "whatsapp_no")
# how an audio file starts, and the extension it is saved with
AUDIO_SIGNATURES = (
	(b"RIFF", "wav"),
	(b"ID3", "mp3"),
	(b"\xff\xfb", "mp3"),
	(b"\xff\xf3", "mp3"),
	(b"\xff\xf2", "mp3"),
	(b"OggS", "ogg"),
)
CALL_BACK_PREFIX = "Call back"
Replace = CustomFunction("REPLACE", ["text", "old", "new"])


# ---------- the webhook ----------


def receive(event: dict) -> dict:
	"""Store a finished call's event once and queue its processing. A later call.summary
	completes a call first stored from call.end; anything else already seen is a duplicate."""
	call = parse_call(event)
	if not call:
		return {"ok": True, "ignored": True}
	values = {
		"direction": call["direction"],
		"status": call["status"],
		"provider_status": call.get("provider_status"),
		"customer_number": call["customer_number"],
		"started_at": call["started_at"],
		"ended_at": call["ended_at"],
		"duration": call["duration"],
		"talk_seconds": call["talk_seconds"],
		"recording_filename": call["recording_filename"],
		"reference_id": call["reference_id"],
		"agent_ref": agent_ref(call["agent"]),
		"last_event": call["event_type"],
		"live_status": ENDED,
		"leg_a_picked_at": call.get("leg_a_picked_at"),
		"leg_b_picked_at": call.get("leg_b_picked_at"),
		"payload": json.dumps(event),
	}
	final = call["event_type"] == myoperator.FINAL_EVENT
	existing = stored_call(call["call_id"])
	if not existing:
		try:
			name = (
				frappe.get_doc({"doctype": DOCTYPE, "call_id": call["call_id"], **values})
				.insert(ignore_permissions=True)
				.name
			)
		except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
			# another request stored this call at the same moment; a call.summary still completes it
			if not final:
				return {"ok": True, "duplicate": True}
			existing = stored_call(call["call_id"])
	if existing:
		if existing.last_event == myoperator.FINAL_EVENT or not final:
			return {"ok": True, "duplicate": True}
		frappe.db.set_value(DOCTYPE, existing.name, {k: v for k, v in values.items() if v not in (None, "")})
		name = existing.name
	frappe.enqueue(
		"tbo_smart.telephony.calls.process_call",
		call=name,
		queue="short",
		enqueue_after_commit=True,
		now=frappe.flags.in_test,
	)
	return {"ok": True}


def receive_live(event: dict) -> dict:
	"""A CallerDesk Live Call event or a Bonvoice Call Notification: the call's live status on its
	TBO Call (made now when the call isn't stored yet), for the call box. It only moves a call
	forward (Ringing, then On call) and never touches one the Call Report has closed, so a
	repeated, late or out-of-order event changes nothing. The lead and the Event are the Call
	Report's job."""
	live = (
		bonvoice.parse_live(event)
		if bonvoice.is_event(event)
		else callerdesk.parse_live(event, agent_number_tails())
	)
	if not live:
		return {"ok": True, "ignored": True}
	existing = frappe.db.get_value(
		DOCTYPE, {"call_id": live["call_id"]}, ["name", "agent", "last_event", "live_status"], as_dict=True
	)
	if existing:
		return advance_live_call(existing, live)
	started = pending_call(live["reference_id"])
	try:
		doc = frappe.get_doc(
			{
				"doctype": DOCTYPE,
				"call_id": live["call_id"],
				"direction": live["direction"],
				"customer_number": live["customer_number"],
				"started_at": live["started_at"],
				"reference_id": live["reference_id"],
				"agent": started.get("user") or map_agent(live["agent"]),
				"agent_ref": agent_ref(live["agent"]),
				"last_event": LIVE_EVENT,
				"live_status": live["live_status"],
				**picked_times(live["live_status"]),
				"payload": json.dumps(event),
			}
		)
		doc.insert(ignore_permissions=True)
	except (frappe.DuplicateEntryError, frappe.UniqueValidationError):
		return {"ok": True, "duplicate": True}
	return {"ok": True}


def advance_live_call(existing, live: dict) -> dict:
	"""Move a stored call to the live status of a newer Live Call event; a closed call, or a
	status it already has or has passed, is a duplicate."""
	rank = {RINGING: 1, AGENT_PICKED: 2, ON_CALL: 3}
	if existing.last_event != LIVE_EVENT:
		return {"ok": True, "duplicate": True}
	if rank[live["live_status"]] <= rank.get(existing.live_status, 0):
		return ring_next_agent(existing, live)
	frappe.db.set_value(
		DOCTYPE,
		existing.name,
		{"live_status": live["live_status"], **picked_times(live["live_status"])},
	)
	return {"ok": True}


def ring_next_agent(existing, live: dict) -> dict:
	"""Bonvoice dials an incoming call's agents one by one, each with a Call Notification naming
	them, after a first one that names nobody: the "Incoming call" notice follows the phone
	ringing now. Anything else at the same status is a duplicate."""
	agent = map_agent(live["agent"]) if existing.live_status == RINGING == live["live_status"] else None
	if not agent or agent == existing.agent:
		return {"ok": True, "duplicate": True}
	frappe.db.set_value(DOCTYPE, existing.name, {"agent": agent, "agent_ref": agent_ref(live["agent"])})
	return {"ok": True}


def picked_times(live_status: str) -> dict:
	"""The pick-up time a live status records (the event's arrival), until the Call Report
	brings CallerDesk's own."""
	field = {AGENT_PICKED: "leg_a_picked_at", ON_CALL: "leg_b_picked_at"}.get(live_status)
	return {field: now_datetime()} if field else {}


def call_status(reference_id: str) -> dict:
	"""Where the session user's click-to-call is, for the call box: {state, call, lead, number,
	answered, duration, talk_seconds, recording_state}. `state` is calling (placed, nothing heard
	yet), ringing (the person's phone), ringing_lead (they picked up; the lead's phone rings), on_call or ended. Only the person who placed the call may ask; a call nobody
	placed is refused the same way a stranger's is."""
	user = frappe.session.user
	placed = pending_call(reference_id)
	row = frappe.db.get_value(
		DOCTYPE,
		{"reference_id": reference_id},
		[
			"name",
			"agent",
			"lead",
			"customer_number",
			"last_event",
			"live_status",
			"status",
			"duration",
			"talk_seconds",
			"recording",
			"recording_filename",
			"creation",
		],
		as_dict=True,
	)
	owner = (row.agent if row else None) or placed.get("user")
	if owner != user:
		frappe.throw(_("This isn't your call."), frappe.PermissionError)
	if not row:
		return unreported_call_status(reference_id, placed)
	ended = row.last_event != LIVE_EVENT
	state = "ended" if ended else LIVE_STATES.get(row.live_status, "calling")
	return {
		"state": state,
		"call": row.name,
		"lead": row.lead or placed.get("lead"),
		"number": row.customer_number,
		"answered": row.status == ANSWERED if ended else None,
		"duration": cint(row.duration) if ended else None,
		"talk_seconds": cint(row.talk_seconds) if ended else None,
		"recording_state": recording_state(row) if ended and row.status == ANSWERED else None,
	}


def incoming_call() -> dict | None:
	"""The call coming in to the session user right now, from a Live Call event in the last
	minute that the Call Report hasn't closed: {call, number, lead, lead_name, state}; None when
	there is none."""
	user = frappe.session.user
	row = frappe.db.get_value(
		DOCTYPE,
		{
			"agent": user,
			"direction": INCOMING,
			"last_event": LIVE_EVENT,
			"modified": (">", add_to_date(now_datetime(), seconds=-INCOMING_SECONDS)),
		},
		["name", "customer_number", "live_status"],
		as_dict=True,
		order_by="modified desc",
	)
	if not row:
		return None
	lead = find_lead(row.customer_number)
	return {
		"call": row.name,
		"number": row.customer_number,
		"lead": lead,
		"lead_name": frappe.db.get_value("Lead", lead, "lead_name") if lead else None,
		"state": LIVE_STATES.get(row.live_status, "ringing"),
	}


def log_manual_call(lead: str, outcome: str, note: str | None = None, number: str | None = None):
	"""A call the session user made outside MyOperator, logged by hand: an outgoing TBO Call by
	them now (answered, missed or voicemail by `outcome`) and its call Event on the lead, as a
	MyOperator call would leave. `number` is the lead's number that was called (default: its main
	number). Needs write permission on the lead; no telephony setting. When the provider has
	already reported this very call, the result goes onto that call: one call, one record."""
	if outcome not in MANUAL_OUTCOMES:
		frappe.throw(_("outcome must be one of {0}.").format(", ".join(MANUAL_OUTCOMES)))
	frappe.has_permission("Lead", "write", lead, throw=True)
	called = numbers.resolve(lead, number) or frappe.db.get_value("Lead", lead, "mobile_no")
	reported = reported_call(lead, frappe.session.user, called)
	if reported:
		return record_result_on(reported, note)
	now = now_datetime()
	doc = frappe.get_doc(
		{
			"doctype": DOCTYPE,
			"call_id": f"manual-{uuid4().hex}",
			"direction": OUTGOING,
			"status": MANUAL_OUTCOMES[outcome],
			"lead": lead,
			"agent": frappe.session.user,
			"customer_number": called,
			"started_at": now,
			"ended_at": now,
			"duration": 0,
			"talk_seconds": 0,
			"last_event": MANUAL_EVENT,
			"result_recorded": 1,
		}
	)
	doc.event = add_event("Lead", lead, CALL, call_subject(doc), note, starts_on=now).name
	return doc.insert(ignore_permissions=True)


def reported_call(lead: str, user: str, number: str | None) -> str | None:
	"""The provider's record of the call `user` just made to this number of the lead, when it has
	no result from them yet: the newest one that ended in the last SAME_CALL_MINUTES, and not one
	from before their latest click-to-call (that call's report is still on its way)."""
	digits = normalise_phone(number)
	if not digits:
		return None
	dialled = frappe.cache.get_value(LAST_DIAL_KEY.format(user, lead))
	earliest = add_to_date(dialled, seconds=-DIAL_SLACK_SECONDS) if dialled else None
	rows = frappe.get_all(
		DOCTYPE,
		filters={
			"lead": lead,
			"agent": user,
			"direction": OUTGOING,
			"last_event": ("not in", (MANUAL_EVENT, LIVE_EVENT)),
			"result_recorded": 0,
			"ended_at": (">=", add_to_date(now_datetime(), minutes=-SAME_CALL_MINUTES)),
		},
		fields=["name", "customer_number", "started_at"],
		order_by="started_at desc",
	)
	return next(
		(
			row.name
			for row in rows
			if same_number(row.customer_number, digits)
			and not (earliest and row.started_at and row.started_at < earliest)
		),
		None,
	)


def record_result_on(call: str, note: str | None):
	"""The person's result on the provider's own record of the call: their note on its Event."""
	doc = frappe.get_doc(DOCTYPE, call, for_update=True)
	doc.result_recorded = 1
	if note and doc.event:
		frappe.db.set_value(
			"Event", doc.event, "description", escape_html(note.strip()), update_modified=False
		)
	doc.save(ignore_permissions=True)
	return doc


def hand_logged_call(doc):
	"""The record the agent made by hand for this very call, before the provider's report came:
	{name, event}. Theirs when it is the same lead, agent and number, logged after this call
	started and before their next reported call to the lead."""
	digits = normalise_phone(doc.customer_number)
	if not (doc.lead and doc.agent and doc.started_at and digits) or doc.direction != OUTGOING:
		return None
	until = add_to_date(doc.ended_at or doc.started_at, minutes=SAME_CALL_MINUTES)
	mine = [["lead", "=", doc.lead], ["agent", "=", doc.agent], ["started_at", ">=", doc.started_at]]
	later = frappe.get_all(
		DOCTYPE,
		filters=[
			*mine,
			["started_at", "<=", until],
			["last_event", "!=", MANUAL_EVENT],
			["name", "!=", doc.name],
		],
		pluck="started_at",
		order_by="started_at asc",
		limit=1,
	)
	rows = frappe.get_all(
		DOCTYPE,
		filters=[
			*mine,
			["started_at", "<=", later[0] if later else until],
			["last_event", "=", MANUAL_EVENT],
		],
		fields=["name", "event", "customer_number"],
		order_by="started_at asc",
	)
	return next((row for row in rows if same_number(row.customer_number, digits)), None)


def adopt_hand_logged(doc, manual) -> None:
	"""The provider's call takes over the hand-made record of the same call: its Event (with the
	person's note) and the fact that the result is theirs; the hand-made record goes."""
	doc.event = manual.event
	doc.result_recorded = 1
	frappe.delete_doc(DOCTYPE, manual.name, ignore_permissions=True, force=True)
	update_call_event(doc)


def parse_call(event: dict) -> dict | None:
	"""The call in a stored or arriving provider payload: a Bonvoice Call Hangup (DataSource
	Bonvoice), a CallerDesk Call Report (it has a CallSid), else a MyOperator event."""
	if bonvoice.is_event(event):
		return bonvoice.parse_report(event, agent_number_tails())
	if callerdesk.is_report(event):
		return callerdesk.parse_report(event, agent_number_tails())
	return myoperator.parse_event(event)


def agent_number_tails() -> set[str]:
	"""The last 10 digits of every number a telecaller is reached on (mobile, CallerDesk number)."""
	return {
		tail
		for row in agent_rows()
		for tail in (callerdesk.tail(row.mobile), callerdesk.tail(row.callerdesk_number))
		if tail
	}


def is_telecaller_number(number: str | None) -> bool:
	"""A telecaller ringing our own number (to try the IVR) is not a new customer."""
	return bool(number) and callerdesk.tail(number) in agent_number_tails()


def stored_call(call_id: str):
	return frappe.db.get_value(DOCTYPE, {"call_id": call_id}, ["name", "last_event"], as_dict=True)


def call_outcome(status: str, provider_status: str | None) -> str | None:
	"""What a finished call means for the lead: its status, "Busy" when CallerDesk says the line
	was engaged, and nothing when the telecaller's own side failed (they never reached the lead,
	so it is not an attempt the lead didn't answer)."""
	said = (provider_status or "").lower()
	if status == ANSWERED:
		return status
	if said in AGENT_SIDE_STATUSES:
		return None
	return BUSY if said in BUSY_STATUSES else status


def agent_ref(agent: dict | None) -> str | None:
	if not agent:
		return None
	return agent.get("uuid") or agent.get("extension") or agent.get("contact") or agent.get("email")


# ---------- processing (background) ----------


def process_call(call: str) -> None:
	"""Background job: the call onto its lead, once. Safe to run again for the same call."""
	if not telephony_enabled():
		return
	doc = frappe.get_doc(DOCTYPE, call, for_update=True)
	parsed = parse_call(json.loads(doc.payload or "{}")) or {}
	started = pending_call(doc.reference_id)
	doc.agent = doc.agent or started.get("user") or map_agent(parsed.get("agent"))
	# a click-to-call the telecaller never picked up has no report of the lead's leg
	doc.customer_number = doc.customer_number or started.get("number")
	if not doc.lead:
		doc.lead = started.get("lead") or find_lead(doc.customer_number)
	if (
		not doc.lead
		and doc.direction == INCOMING
		and cint(setting("telephony_create_leads"))
		and not is_telecaller_number(doc.customer_number)
	):
		doc.lead = new_caller_lead(doc.customer_number, doc.agent or fallback_owner())
	if doc.lead:
		owner = frappe.db.get_value("Lead", doc.lead, "lead_owner")
		with run_as(doc.agent or owner or "Administrator"):
			manual = None if doc.event else hand_logged_call(doc)
			if manual:
				adopt_hand_logged(doc, manual)
			elif doc.event:
				# a call.summary after call.end: the one Event and task follow the final call
				update_call_event(doc)
			else:
				doc.event = log_call_event(doc).name
			settle_call_back(doc, owner or doc.agent or fallback_owner())
			# the person's own result stands; a missed incoming call says nothing about a lead
			# who did not answer us
			if not doc.result_recorded and (doc.direction == OUTGOING or doc.status == ANSWERED):
				outcome = call_outcome(doc.status, doc.provider_status)
				if outcome:
					apply_call_outcome(doc.lead, outcome, doc.started_at)
	if wants_summary(doc) and not doc.ai_status:
		doc.ai_status = "Pending"
	doc.save(ignore_permissions=True)
	if doc.recording_filename and not doc.recording and doc.status == ANSWERED:
		frappe.enqueue(
			"tbo_smart.telephony.calls.fetch_recording",
			call=doc.name,
			queue="long",
			enqueue_after_commit=True,
			now=frappe.flags.in_test,
		)


@contextmanager
def run_as(user: str):
	"""Write the call's records as the person who took it (owner, timeline), then give the
	job's session back."""
	caller = frappe.session.user
	frappe.set_user(user)  # a background job writing as the call's agent - nosemgrep
	try:
		yield
	finally:
		frappe.set_user(caller)  # back to the job's own user - nosemgrep


def pending_call(reference_id: str | None) -> dict:
	"""{lead, user} of the click-to-call that started this call, while it is remembered."""
	if not reference_id:
		return {}
	return frappe.cache.get_value(REFERENCE_KEY.format(reference_id)) or {}


def call_subject(doc) -> str:
	""" "Call from …" / "Call to …" / "Missed call from …" / "Unanswered call to …"."""
	number = doc.customer_number or _("an unknown number")
	if doc.status != ANSWERED:
		return (
			_("Missed call from {0}").format(number)
			if doc.direction == INCOMING
			else _("Unanswered call to {0}").format(number)
		)
	length = format_duration(doc.talk_seconds or doc.duration)
	if doc.direction == INCOMING:
		return _("Call from {0} ({1})").format(number, length)
	return _("Call to {0} ({1})").format(number, length)


def log_call_event(doc):
	"""The call Event on the lead, as the session user (the agent)."""
	# the AI summary feeds the lead's autopilot itself: no second read for this call
	return add_event(
		"Lead",
		doc.lead,
		CALL,
		call_subject(doc),
		None,
		starts_on=doc.started_at,
		ai_read=not wants_summary(doc),
	)


def update_call_event(doc) -> None:
	"""The call's Event as the final payload has it: subject, start and the agent who took it."""
	values = {"subject": call_subject(doc)}
	if doc.started_at:
		values["starts_on"] = doc.started_at
	if doc.agent:
		values["owner"] = doc.agent
	frappe.db.set_value("Event", doc.event, values, update_modified=False)


def settle_call_back(doc, owner: str | None) -> None:
	"""A missed incoming call has its Call back task; one that turned out answered has it
	cancelled, unless another missed call still waits on the same task."""
	# calls on one lead settle their shared task one at a time: the lead's row is locked until
	# this job commits, with the call's own link saved
	frappe.db.get_value("Lead", doc.lead, "name", for_update=True)
	missed = doc.status == MISSED and doc.direction == INCOMING
	if missed and not doc.call_back:
		doc.call_back = call_back_task(doc.lead, owner, doc.customer_number)
	elif not missed and doc.call_back and not other_missed_call(doc):
		# the task stays linked on the call, for the record; another missed call may still need it
		if frappe.db.get_value("ToDo", doc.call_back, "status") == OPEN:
			frappe.db.set_value("ToDo", doc.call_back, "status", CANCELLED)


def other_missed_call(doc) -> bool:
	"""Another missed call shares this one's Call back task (one task a person a day)."""
	return bool(
		frappe.db.exists(DOCTYPE, {"call_back": doc.call_back, "name": ("!=", doc.name), "status": MISSED})
	)


def format_duration(seconds) -> str:
	seconds = cint(seconds)
	return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def call_back_task(lead: str, owner: str | None, number: str | None) -> str | None:
	"""A high-priority "Call back" for today, unless one is already open for the person today:
	the task's name."""
	if not owner:
		return None
	ToDo = frappe.qb.DocType("ToDo")
	open_today = (
		frappe.qb.from_(ToDo)
		.select(ToDo.name)
		.where(
			(ToDo.reference_type == "Lead")
			& (ToDo.reference_name == lead)
			& (ToDo.allocated_to == owner)
			& (ToDo.status == OPEN)
			& (ToDo.date == getdate())
			& ToDo.description.like(f"{CALL_BACK_PREFIX}%")
		)
		.limit(1)
	).run()
	if open_today:
		return open_today[0][0]
	return add_follow_up_task(
		"Lead",
		lead,
		today(),
		title=f"{CALL_BACK_PREFIX}: {number or ''}".strip(": "),
		assigned_to=owner,
		task_type=FOLLOW_UP_TYPE,
		priority="High",
	).name


def fallback_owner() -> str | None:
	return setting("telephony_fallback_owner") or setting("lead_fallback_owner")


def new_caller_lead(number: str | None, owner: str | None) -> str | None:
	"""A new lead for an unknown caller: named by their number, source Phone call."""
	if not number:
		return None
	lead = frappe.new_doc("Lead")
	lead.update(
		{
			"first_name": number,
			"mobile_no": number,
			lead_source.field(): LEAD_SOURCE if lead_source.exists(LEAD_SOURCE) else None,
			"lead_owner": owner,
		}
	)
	lead.flags.number_source = "Added on a call"
	with run_as(owner or "Administrator"):
		# a caller's lead has only their number: Source may be required on the site, but the
		# call can't wait for it
		system_save(lead, ignore_permissions=True)
	return lead.name


# ---------- finding the lead and the agent ----------


def find_lead(number: str | None) -> str | None:
	"""The lead with this number among its number rows, or in its mobile, phone or WhatsApp field
	(spaces, dashes, the country code and a trunk 0 don't matter): an open one first, then the newest."""
	digits = normalise_phone(number)
	if not digits:
		return None
	tail = phone_tail(digits)
	Lead = frappe.qb.DocType("Lead")

	def bare(field):
		value = field
		for char in (" ", "-", "(", ")", "."):
			value = Replace(value, char, "")
		return value

	criterion = numbers.number_criterion(Lead, tail)
	for fieldname in PHONE_FIELDS:
		criterion = criterion | bare(Lead[fieldname]).like(f"%{tail}")
	rows = (
		frappe.qb.from_(Lead)
		.select(Lead.name, Lead.tbo_stage, Lead.mobile_no, Lead.phone, Lead.whatsapp_no)
		.where(criterion)
		.orderby(Lead.modified, order=frappe.qb.desc)
		.limit(20)
	).run(as_dict=True)
	by_row = set(numbers.leads_with(number))
	same = [
		row
		for row in rows
		if row.name in by_row or any(same_number(row[field], digits) for field in PHONE_FIELDS)
	]
	same.sort(key=lambda row: row.tbo_stage not in OPEN_STATUSES)
	return same[0].name if same else None


def same_number(stored: str | None, digits: str) -> bool:
	other = normalise_phone(stored)
	size = match_digits()
	return bool(other) and (other == digits or (len(other) >= size and other[-size:] == digits[-size:]))


def agent_rows() -> list:
	return frappe.get_all(
		AGENT_DOCTYPE,
		filters={"parenttype": SETTINGS, "parentfield": "telephony_agents"},
		fields=["user", "myoperator_user_id", "extension", "mobile", "callerdesk_number"],
		order_by="idx asc",
	)


def map_agent(agent: dict | None) -> str | None:
	"""The user behind the provider's agent: by user ID, extension, mobile or CallerDesk number
	in the mapping, else an enabled user with the agent's email."""
	if not agent:
		return None
	contact = callerdesk.tail(agent.get("contact"))
	for row in agent_rows():
		if (
			(agent.get("uuid") and row.myoperator_user_id == agent["uuid"])
			or (agent.get("extension") and row.extension == str(agent["extension"]))
			or (contact and contact in (callerdesk.tail(row.mobile), callerdesk.tail(row.callerdesk_number)))
		):
			return row.user
	email = (agent.get("email") or "").strip()
	if email and frappe.db.get_value("User", {"name": email, "enabled": 1, "user_type": "System User"}):
		return email
	return None


def agent_of(user: str):
	"""The person's mapping row, or None."""
	return next((row for row in agent_rows() if row.user == user), None)


def can_call(user: str | None = None) -> bool:
	"""Telephony is on and the person has a sales role and a number to ring (MyOperator: a user ID
	or a mobile; CallerDesk: a CallerDesk number or a mobile; Bonvoice: a mobile): the app's
	click_to_call capability and the hub's can_call."""
	from tbo_smart.api.mobile.capabilities import CRM_ROLES  # it imports this module

	user = user or frappe.session.user
	if not telephony_enabled() or not CRM_ROLES & set(frappe.get_roles(user)):
		return False
	agent = agent_of(user)
	if not agent:
		return False
	if provider() == CALLERDESK:
		return bool(normalise_phone(agent.callerdesk_number) or normalise_phone(agent.mobile))
	if provider() == BONVOICE:
		return bool(normalise_phone(agent.mobile))
	return bool((agent.myoperator_user_id or "").strip() or normalise_phone(agent.mobile))


# ---------- the recording ----------


def fetch_recording(call: str) -> None:
	"""Background job: download the recording (MyOperator's links last 24 hours; CallerDesk sends
	the link itself) into a private File on the call, then queue the AI summary when it is
	wanted."""
	doc = frappe.get_doc(DOCTYPE, call, for_update=True)
	if doc.recording or not doc.recording_filename:
		return
	try:
		link = doc.recording_filename
		content = download(link if link.startswith("https://") else myoperator.recording_link(link))
	except (myoperator.MyOperatorError, requests.RequestException, ValueError) as e:
		frappe.log_error(title=f"Call recording not fetched: {doc.name}", message=str(e)[:300])
		return
	recording = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"call-{doc.name}.{recording_extension(doc.recording_filename, content)}",
			"attached_to_doctype": DOCTYPE,
			"attached_to_name": doc.name,
			"attached_to_field": "recording",
			"is_private": 1,
			"content": content,
		}
	).insert(ignore_permissions=True)
	doc.db_set("recording", recording.file_url)
	if doc.ai_status == "Pending":
		frappe.enqueue(
			"tbo_smart.telephony.summary.summarise_call",
			call=doc.name,
			queue="long",
			enqueue_after_commit=True,
			now=frappe.flags.in_test,
		)


def recording_extension(link: str, content: bytes = b"") -> str:
	"""The audio format: by the file's first bytes (Bonvoice's links have no extension and serve
	WAV), else by the link (CallerDesk's are WAV), else mp3."""
	for signature, extension in AUDIO_SIGNATURES:
		if content.startswith(signature):
			return extension
	if content[4:8] == b"ftyp":
		return "m4a"
	extension = link.split("?")[0].rsplit(".", 1)[-1].lower() if "." in link.rsplit("/", 1)[-1] else ""
	return extension if extension in ("mp3", "wav", "ogg", "m4a") else "mp3"


def download(url: str | None) -> bytes:
	if not url or not url.startswith("https://"):
		raise ValueError("the provider gave no https recording link")
	with requests.get(url, timeout=DOWNLOAD_TIMEOUT, stream=True) as response:
		response.raise_for_status()
		chunks, size = [], 0
		for chunk in response.iter_content(64 * 1024):
			size += len(chunk)
			if size > MAX_RECORDING_BYTES:
				raise ValueError("the recording is larger than 50 MB")
			chunks.append(chunk)
	return b"".join(chunks)


def wants_summary(doc) -> bool:
	"""An answered call on a lead, long enough, with a recording, while the summary is on."""
	return bool(
		summary_enabled()
		and doc.lead
		and doc.status == ANSWERED
		and doc.recording_filename
		and cint(doc.talk_seconds or doc.duration) >= min_summary_seconds()
	)


def recording_file(call: str):
	"""The call's recording File for a person who may read its lead; "not found" otherwise."""
	row = frappe.db.get_value(DOCTYPE, call, ["lead", "recording"], as_dict=True)
	if not row or not row.lead or not row.recording:
		frappe.throw(_("This recording isn't available."), frappe.DoesNotExistError)
	frappe.has_permission("Lead", "read", row.lead, throw=True)
	name = frappe.db.get_value("File", {"file_url": row.recording, "attached_to_doctype": DOCTYPE})
	if not name:
		frappe.throw(_("This recording isn't available."), frappe.DoesNotExistError)
	return frappe.get_doc("File", name)


def purge_old_recordings() -> None:
	"""Daily, with telephony on or off: recordings and transcripts older than the retention days
	go (by the call's start, else when it was stored); the call and its summary stay."""
	Call = frappe.qb.DocType(DOCTYPE)
	cutoff = add_days(getdate(), -recording_days())
	old = (
		frappe.qb.from_(Call)
		.select(Call.name)
		.where(
			(Coalesce(Call.started_at, Call.creation) < cutoff)
			& (Call.recording.isnotnull() | Call.transcript.isnotnull())
		)
	).run(pluck=True)
	for name in old:
		for file in frappe.get_all(
			"File", filters={"attached_to_doctype": DOCTYPE, "attached_to_name": name}, pluck="name"
		):
			frappe.delete_doc("File", file, ignore_permissions=True, force=True)
		frappe.db.set_value(DOCTYPE, name, {"recording": None, "transcript": None})


# ---------- missed webhooks (reconcile) ----------


def reconcile_callerdesk() -> None:
	"""Scheduled every 10 minutes: store the calls CallerDesk's call report lists that the
	webhook never delivered (today's and yesterday's), through the normal `receive` path."""
	if not telephony_enabled() or provider() != CALLERDESK or not secret("callerdesk_api_key"):
		return
	key = frappe.cache.make_key(RECONCILE_LOCK_KEY)
	locked = frappe.cache.set(key, 1, nx=True, ex=RECONCILE_LOCK_SECONDS)  # nosemgrep
	if not locked:
		return
	try:
		store_missing_calls(add_days(today(), -1), today())
	except callerdesk.CallerDeskError as e:
		frappe.log_error(title="CallerDesk call list", message=str(e))


def note_unknown_event(event: dict) -> None:
	"""Log, once a day, the field names (never the values) of a provider's event this site can't
	read, so the shape of an undocumented event can be learnt."""
	key = frappe.cache.make_key("tbo_smart:telephony:unknown_event")
	if frappe.cache.set(key, 1, nx=True, ex=24 * 60 * 60):  # nosemgrep
		frappe.log_error(
			title=f"{provider()} event not read", message=", ".join(sorted(str(field) for field in event))
		)


def store_missing_calls(start_date: str, end_date: str) -> int:
	"""Store every finished call in the window that has no closed TBO Call yet; how many. A call
	the live webhook stored but the report never closed is completed too."""
	reports = []
	for url, app in ((callerdesk.CALL_LIST_URL, False), (callerdesk.APP_CALL_LIST_URL, True)):
		rows = callerdesk.fetch_call_list(str(start_date), str(end_date), url)
		reports += [r for r in (callerdesk.report_from_row(row, app=app) for row in rows) if r]
	closed = set(
		frappe.get_all(
			DOCTYPE,
			filters={"call_id": ("in", [r["CallSid"] for r in reports]), "last_event": ("!=", LIVE_EVENT)},
			pluck="call_id",
		)
	)
	stored = 0
	for report in reports:
		if report["CallSid"] not in closed and is_stored(receive(report)):
			stored += 1
	return stored


def refresh_my_call(reference_id: str) -> dict:
	"""For the hub's box, when it can no longer see a call: look for the session user's own
	recent calls in CallerDesk's call report, or for this click-to-call's legs at Bonvoice
	({stored}). Only the person who placed the call may ask, at most once every
	RECONCILE_USER_SECONDS."""
	placed = pending_call(reference_id)
	if placed.get("user") != frappe.session.user:
		frappe.throw(_("This isn't your call."), frappe.PermissionError)
	if not telephony_enabled() or provider() not in (CALLERDESK, BONVOICE):
		return {"stored": 0}
	key = frappe.cache.make_key(RECONCILE_USER_KEY.format(frappe.session.user))
	locked = frappe.cache.set(key, 1, nx=True, ex=RECONCILE_USER_SECONDS)  # nosemgrep
	if not locked:
		return {"stored": 0}
	if provider() == BONVOICE:
		return {"stored": store_bonvoice_call(reference_id)}
	rows = callerdesk.fetch_call_list(str(add_days(today(), -1)), str(today()))
	mine = agent_tails(frappe.session.user)
	cutoff = add_to_date(now_datetime(), seconds=-REFERENCE_SECONDS)
	recent = [
		row
		for row in rows
		if callerdesk.tail(row.get("member_num")) in mine
		and (callerdesk.local_time(row.get("startdatetime")) or cutoff) >= cutoff
	]
	newest = max(recent, key=lambda row: str(row.get("startdatetime")), default=None)
	campids = {str(newest["sid_id"]).strip(): reference_id} if newest else {}
	stored = 0
	for row in recent:
		report = callerdesk.report_from_row(row, campids.get(str(row["sid_id"]).strip()))
		if report and not closed_call(report["CallSid"]) and is_stored(receive(report)):
			stored += 1
	return {"stored": stored}


def reconcile_bonvoice() -> None:
	"""Scheduled every 10 minutes: Bonvoice has no list of calls, so look up each click-to-call of
	the last day that its live events opened and no Call Hangup has closed for
	BONVOICE_STUCK_MINUTES, by its eventID."""
	if not telephony_enabled() or provider() != BONVOICE or not secret("bonvoice_api_token"):
		return
	key = frappe.cache.make_key(RECONCILE_LOCK_KEY)
	if not frappe.cache.set(key, 1, nx=True, ex=RECONCILE_LOCK_SECONDS):  # nosemgrep
		return
	open_calls = frappe.get_all(
		DOCTYPE,
		filters={
			"direction": OUTGOING,
			"last_event": LIVE_EVENT,
			"reference_id": ("is", "set"),
			"modified": ("<", add_to_date(now_datetime(), minutes=-BONVOICE_STUCK_MINUTES)),
			"creation": (">", add_days(now_datetime(), -1)),
		},
		pluck="reference_id",
	)
	for reference_id in open_calls:
		try:
			store_bonvoice_call(reference_id)
		except bonvoice.BonvoiceError as e:
			frappe.log_error(title="Bonvoice call log", message=str(e))
			return


def store_bonvoice_call(reference_id: str) -> int:
	"""Store the click-to-call's ended legs at Bonvoice through the normal `receive` path; 1 when
	that closed the call, else 0."""
	if closed_call(reference_id):
		return 0
	stored = [is_stored(receive(leg)) for leg in bonvoice.fetch_call_legs(reference_id)]
	return 1 if any(stored) else 0


def is_stored(answer: dict) -> bool:
	"""`receive` kept the call (it wasn't ignored or a duplicate)."""
	return bool(answer.get("ok")) and not answer.get("ignored") and not answer.get("duplicate")


def closed_call(call_id: str) -> bool:
	return bool(frappe.db.exists(DOCTYPE, {"call_id": call_id, "last_event": ("!=", LIVE_EVENT)}))


def agent_tails(user: str) -> set[str]:
	"""The last 10 digits of the numbers one telecaller is reached on."""
	return {
		tail
		for row in agent_rows()
		if row.user == user
		for tail in (callerdesk.tail(row.mobile), callerdesk.tail(row.callerdesk_number))
		if tail
	}


# ---------- ending a call ----------


def end_call(reference_id: str) -> dict:
	"""End the session user's click-to-call from the call box ({ok}). Only the person who placed
	it may; CallerDesk only (MyOperator has no such command). CallerDesk's id of the call is the
	campid the click-to-call answered with, which is our reference. It can end a call only once
	the telecaller has picked up. The call's report still arrives the usual way and closes the box."""
	if pending_call(reference_id).get("user") != frappe.session.user:
		frappe.throw(_("This isn't your call."), frappe.PermissionError)
	if not telephony_enabled() or provider() != CALLERDESK:
		frappe.throw(_("Hang up on your phone to end this call."))
	callerdesk.disconnect(reference_id)
	return {"ok": True}


def unreported_call_status(reference_id: str, placed: dict) -> dict:
	"""`call_status` of a click-to-call no webhook event or report has come for yet. CallerDesk's
	calls in progress (`live_call_v2`) say where it is: listed from the moment the telecaller
	picks up, gone once it is over. So a call that was listed and has been gone for
	LIVE_GONE_SECONDS is over (answered if it was last seen with the customer on the line), and
	one never listed NO_PICKUP_SECONDS after it was placed was never picked up. The box then
	stops ringing at once; the report that follows fills in the rest."""
	status = {"state": "calling", "lead": placed.get("lead")}
	rows = live_call_rows() if provider() == CALLERDESK else None
	if rows is None:
		return status
	key = LIVE_SEEN_KEY.format(reference_id)
	seen = frappe.cache.get_value(key, expires=True) or {}
	mine = next((row for row in rows if str(row.get("sid_id") or "").strip() == reference_id), None)
	live = callerdesk.live_state(mine) if mine else None
	if live:
		state = ON_CALL if ON_CALL in (live, seen.get("state")) else live
		if seen != {"state": state}:
			frappe.cache.set_value(key, {"state": state}, expires_in_sec=REFERENCE_SECONDS)
		return {**status, "state": LIVE_STATES[state]}
	now = now_datetime()
	if seen:
		if not seen.get("gone_at"):
			frappe.cache.set_value(key, {**seen, "gone_at": str(now)}, expires_in_sec=REFERENCE_SECONDS)
		elif time_diff_in_seconds(now, seen["gone_at"]) >= LIVE_GONE_SECONDS:
			return {**status, "state": "ended", "answered": seen["state"] == ON_CALL}
		return {**status, "state": LIVE_STATES[seen["state"]]}
	if placed.get("at") and time_diff_in_seconds(now, placed["at"]) >= NO_PICKUP_SECONDS:
		return {**status, "state": "ended", "answered": False}
	return status


def live_call_rows() -> list | None:
	"""CallerDesk's calls in progress, the whole account's, read at most once every
	LIVE_CALLS_SECONDS whoever asks. None when it couldn't be read: no news, not an error."""
	rows = frappe.cache.get_value(LIVE_CALLS_KEY, expires=True)
	if rows is None:
		try:
			rows = callerdesk.live_calls()
		except callerdesk.CallerDeskError:
			rows = False
		frappe.cache.set_value(LIVE_CALLS_KEY, rows, expires_in_sec=LIVE_CALLS_SECONDS)
	return None if rows is False else rows


# ---------- click-to-call ----------


def click_to_call(lead: str, number: str | None = None) -> dict:
	"""Ask the provider (MyOperator, CallerDesk or Bonvoice) to ring the session user's phone, then the
	lead's number (one of the lead's own numbers; default its mobile)."""
	name = provider()
	if not telephony_enabled():
		frappe.throw(_("Calling through {0} is switched off.").format(name))
	frappe.has_permission("Lead", "read", lead, throw=True)
	user = frappe.session.user
	agent = agent_of(user)
	if not can_call(user):
		frappe.throw(
			_("You aren't set up for calling yet. Ask an admin to add you under Settings → Telephony.")
		)
	missing = {CALLERDESK: callerdesk, BONVOICE: bonvoice}.get(name, myoperator).missing_call_settings()
	if missing:
		frappe.throw(_("Telephony isn't set up yet: add {0}.").format(", ".join(missing)))
	customer = lead_number(lead, number)
	key = frappe.cache.make_key(DIAL_LOCK_KEY.format(user))
	if not frappe.cache.set(key, 1, nx=True, ex=DIAL_LOCK_SECONDS):  # site-prefixed via make_key - nosemgrep
		frappe.throw(_("A call is already being placed. Wait a few seconds."))
	try:
		if name == CALLERDESK:
			request_id = place_callerdesk_call(lead, user, customer, agent)
			reference_id = request_id
		elif name == BONVOICE:
			# our eventID is the reference: both legs' webhooks carry it
			reference_id = request_id = bonvoice.new_event_id()
			remember_call(reference_id, lead, user, customer)
			bonvoice.place_call(bonvoice.click_to_call_body(customer, agent.mobile, reference_id))
		else:
			reference_id = str(uuid4())
			remember_call(reference_id, lead, user)
			answer = myoperator.place_call(myoperator.click_to_call_body(customer, agent, reference_id))
			request_id = answer.get("unique_id")
	except Exception:
		# no call was placed: the person may try again at once, not after the lock runs out
		frappe.cache.delete(key)
		raise
	# a result recorded next is about this call, not an earlier one to the same lead
	frappe.cache.set_value(
		LAST_DIAL_KEY.format(user, lead), now_datetime(), expires_in_sec=SAME_CALL_MINUTES * 60
	)
	return {
		"ok": True,
		"message": _("{0} is calling your phone…").format(name),
		# the call box may offer End call (CallerDesk has a command for it)
		"can_end": name == CALLERDESK,
		"number": customer,
		"reference_id": reference_id,
		"request_id": request_id,
	}


def remember_call(reference_id: str, lead: str, user: str, number: str | None = None) -> None:
	"""The lead, agent and number a click-to-call was for, until its call report arrives."""
	frappe.cache.set_value(
		REFERENCE_KEY.format(reference_id),
		{"lead": lead, "user": user, "number": number, "at": str(now_datetime())},
		expires_in_sec=REFERENCE_SECONDS,
	)


def place_callerdesk_call(lead: str, user: str, customer: str, agent) -> str | None:
	"""CallerDesk rings the agent's CallerDesk number (else mobile), then the customer. Its campid
	comes back with the answer and is how the call report finds the lead: the campid, or None
	when CallerDesk sent none (the report then finds the lead by number)."""
	answer = callerdesk.place_call(
		callerdesk.click_to_call_params(customer, agent.callerdesk_number or agent.mobile)
	)
	if answer["campid"]:
		remember_call(answer["campid"], lead, user)
	return answer["campid"]


def lead_number(lead: str, number: str | None) -> str:
	own = [myoperator.e164(value) for value in numbers.typed_numbers(lead)]
	own = [value for value in own if value]
	if number:
		wanted = myoperator.e164(number)
		if wanted not in own:
			frappe.throw(_("Call one of the lead's own numbers."))
		return wanted
	if not own:
		frappe.throw(_("This lead has no phone number."))
	return own[0]


# ---------- reading ----------


def call_details(events: list[str]) -> dict:
	"""{event: {call, duration, direction, status, recording, recording_state, summary}} for the
	call Events that came through a provider. `recording` is the call's name when it has one (the
	player asks a permission-checked endpoint for it); `recording_state` says saved, pending (the
	provider has one, the download is still due) or none; the transcript never leaves the server."""
	if not events:
		return {}
	Call = frappe.qb.DocType(DOCTYPE)
	rows = (
		frappe.qb.from_(Call)
		.select(
			Call.name,
			Call.event,
			Call.duration,
			Call.talk_seconds,
			Call.direction,
			Call.status,
			Call.recording,
			Call.recording_filename,
			Call.creation,
			Call.summary,
		)
		.where(Call.event.isin(events))
	).run(as_dict=True)
	return {
		row.event: {
			"call": row.name,
			"duration": cint(row.talk_seconds or row.duration),
			"direction": row.direction.lower() if row.direction else None,
			"status": row.status.lower() if row.status else None,
			"recording": row.name if row.recording else None,
			"recording_state": recording_state(row),
			"summary": parse_summary(row.summary),
		}
		for row in rows
	}


def recording_state(row) -> str:
	"""saved, pending (the provider sent a recording that isn't downloaded yet, for up to an hour
	after the call) or none."""
	if row.recording:
		return "saved"
	recent = row.creation and row.creation > add_to_date(now_datetime(), seconds=-RECORDING_WAIT_SECONDS)
	return "pending" if row.recording_filename and recent else "none"


def parse_summary(value) -> dict | None:
	if not value:
		return None
	if isinstance(value, dict):
		return value
	try:
		parsed = json.loads(value)
	except ValueError:
		return None
	return parsed if isinstance(parsed, dict) else None


def calls_by_agent(start, end, owners: list | None) -> dict:
	"""{agent: {calls, talk_seconds}}: calls answered from `start` to before `end`, by the
	person who took them (only `owners` when given)."""
	Call = frappe.qb.DocType(DOCTYPE)
	query = (
		frappe.qb.from_(Call)
		.select(Call.agent, Count(Call.name), Sum(Call.talk_seconds))
		.where(
			Call.agent.isnotnull()
			& (Call.status == ANSWERED)
			& (Call.started_at >= start)
			& (Call.started_at < end)
		)
		.groupby(Call.agent)
	)
	if owners is not None:
		query = query.where(Call.agent.isin(owners or [""]))
	return {agent: {"calls": cint(count), "talk_seconds": cint(talk)} for agent, count, talk in query.run()}
