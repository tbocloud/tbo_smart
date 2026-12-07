"""Bonvoice's click-to-call (Auto Call) API and its call log webhooks (docs/telephony-bonvoice.md).

Everything Bonvoice-shaped lives here, as `callerdesk.py` does for CallerDesk: the request
(`click_to_call_body`), its answer (`place_call`), the webhook fields (`parse_report`,
`parse_live`) and the lookup of a click-to-call's legs (`fetch_call_legs`). A Call Hangup becomes
the same call shape `callerdesk.parse_report` makes, so `calls.py` handles all three providers
the same way.

Bonvoice reports each leg of a call on its own: on a click-to-call leg A is the telecaller's
phone and leg B the lead's; on an incoming call leg A is the caller's and leg B an agent's phone.
A click-to-call is one TBO Call under the eventID we gave it (both legs carry it), an incoming
call one under Bonvoice's callID.

Sources: Bonvoice's public API documentation (Postman, collection 21786347/2sAY52bJfR) and
Bonvoice support's answers of 2026-12-02: Status is ANSWERED, NOANSWER, CANCEL or BUSY; every
time is India time; DestinationNumber of an incoming call is the agent's number; autocallType is
always 3 and ringStrategy can be left out; the token is static; the webhook URL and a secret
header are set by Bonvoice support.
"""

from uuid import uuid4

import frappe
import requests
from frappe import _
from frappe.utils import cint, time_diff_in_seconds

from tbo_smart.smart_leads.utils import normalise_phone
from tbo_smart.telephony import (
	AGENT_PICKED,
	ANSWERED,
	INCOMING,
	MISSED,
	ON_CALL,
	OUTGOING,
	RINGING,
	secret,
	setting,
)
from tbo_smart.telephony.callerdesk import dial_number, local_time, tail

BASE_URL = "https://backend.pbx.bonvoice.com"
CLICK_TO_CALL_URL = f"{BASE_URL}/autoDialManagement/autoCallBridging/"
AUTOCALL_LOG_URL = BASE_URL + "/get-autocall-log/{}/"
ROUTE_LIST_URL = f"{BASE_URL}/external-route-list/"
TIMEOUT = 15
DATA_SOURCE = "bonvoice"
FINAL_EVENT = "call.summary"
AUTOCALL_TYPE = "3"
ANSWER = "ANSWERED"
LEG_A, LEG_B = "A", "B"
# Call Notification's callType: the call started (0), an agent's phone is being dialled (0.5,
# AgentStatus DIALLING, the agent in DestinationNumber: seen live 2026-12-07, not in the docs) or
# someone answered (1); 2, the hang-up, is left to the Call Hangup report that follows it
CALL_STARTED, CALL_DIALLING, CALL_ANSWERED = "0", "0.5", "1"
# a leg A Status that isn't ANSWERED on a click-to-call is the telecaller's own phone: stored as
# "agent-<status>", one of AGENT_SIDE_STATUSES, so it is not an attempt on the lead
AGENT_PREFIX = "agent-"
EVENT_ID_LENGTH = 16
# Bonvoice sends our API token as AccountID in every call log (seen on the first real call,
# 2026-12-04): it is dropped before anything is stored
SECRET_FIELDS = ("AccountID",)


class BonvoiceError(frappe.ValidationError):
	"""Bonvoice refused or couldn't be reached; the message is for people."""


def without_secrets(event: dict) -> dict:
	"""The event without the fields that carry our API token, so it is never stored or logged."""
	return {field: value for field, value in event.items() if field not in SECRET_FIELDS}


def is_event(event) -> bool:
	"""A Bonvoice call log webhook: DataSource "Bonvoice" and an id to keep it by."""
	return (
		isinstance(event, dict)
		and str(event.get("DataSource") or "").strip().lower() == DATA_SOURCE
		and bool(call_key(event))
	)


def is_report(event) -> bool:
	"""A Call Hangup (a leg has ended): only it carries EndTime."""
	return is_event(event) and bool(str(event.get("EndTime") or "").strip())


def is_outgoing(event: dict) -> bool:
	return str(event.get("Direction") or "").strip().lower().startswith("out")


def leg(event: dict) -> str:
	return str(event.get("Leg") or "").strip().upper()


def call_key(event: dict) -> str:
	"""A click-to-call is kept under its eventID (ours, on both legs), any other call under
	Bonvoice's callID."""
	event_id = str(event.get("eventID") or "").strip()
	if is_outgoing(event) and event_id:
		return event_id[:140]
	return str(event.get("callID") or "").strip()[:140]


def status_of(event: dict, field: str = "Status") -> str:
	"""A status field in upper case; Bonvoice writes an empty one as "None"."""
	value = str(event.get(field) or "").strip().upper()
	return "" if value == "NONE" else value


def agent_status(event: dict) -> str:
	"""The telecaller's answer on a click-to-call's leg A: AgentStatus (the first real calls,
	2026-12-04, sent Status "None" with AgentStatus NOANSWER), else Status."""
	return status_of(event, "AgentStatus") or status_of(event)


def outgoing_numbers(event: dict, agent_numbers: set[str]) -> tuple:
	"""(customer, telecaller) of a click-to-call report. The first real calls (2026-12-04) sent
	the lead in SourceNumber and the telecaller in DestinationNumber on both legs, the other way
	round from Bonvoice's documentation; whichever is a mapped telecaller's number is theirs."""
	source, destination = event.get("SourceNumber"), event.get("DestinationNumber")
	if tail(source) in agent_numbers and tail(destination) not in agent_numbers:
		return destination, source
	return source, destination


def e164(number) -> str | None:
	digits = normalise_phone(str(number or ""))
	return f"+{digits}" if digits else None


def parse_report(event: dict, agent_numbers: set[str] | None = None) -> dict | None:
	"""The call in a Call Hangup, in this site's terms (as `callerdesk.parse_report`); None for a
	leg that doesn't settle the call:
	- a click-to-call: leg B (the lead) is the call; leg A (the telecaller) settles it only when
	  they didn't pick up, since then the lead was never rung;
	- an incoming call: leg A (the caller) is the call; an agent's leg B only when that agent
	  answered, since another agent may still take a call one of them missed.
	A report without a Leg settles the call. `agent_numbers`: the last 10 digits of every mapped
	telecaller's number, to tell the lead's number from theirs."""
	if not is_report(event):
		return None
	outgoing = is_outgoing(event)
	side = leg(event)
	agent_side = outgoing and side == LEG_A
	result = agent_status(event) if agent_side else status_of(event)
	if agent_side and result == ANSWER:
		return None
	if not outgoing and side == LEG_B and result != ANSWER:
		return None
	answered = result == ANSWER and not agent_side
	started, ended = local_time(event.get("StartTime")), local_time(event.get("EndTime"))
	duration = cint(event.get("CallDuration")) or (
		cint(time_diff_in_seconds(ended, started)) if started and ended else 0
	)
	duration = max(duration, 0)
	recording = str(event.get("ResourceURL") or "").strip()
	if outgoing:
		customer = outgoing_numbers(event, agent_numbers or set())[0]
		agent = None
	else:
		customer = event.get("SourceNumber")
		number = str(event.get("DestinationNumber") or "").strip()
		agent = {"contact": number} if number else None
	return {
		"call_id": call_key(event),
		"event_type": FINAL_EVENT,
		"direction": OUTGOING if outgoing else INCOMING,
		"status": ANSWERED if answered else MISSED,
		"provider_status": (f"{AGENT_PREFIX}{(result or 'noanswer').lower()}" if agent_side else result)[
			:140
		],
		"customer_number": e164(customer),
		"started_at": started,
		"ended_at": ended,
		"duration": duration,
		"talk_seconds": duration if answered else 0,
		"recording_filename": recording if answered and recording else None,
		"reference_id": call_key(event) if outgoing else None,
		"agent": agent,
	}


def parse_live(event: dict) -> dict | None:
	"""A Call Notification in this site's terms (as `callerdesk.parse_live`); None for anything
	else. On a click-to-call leg A ringing is the telecaller's phone (Ringing), their answer or
	leg B ringing means the lead's phone rings (Agent picked), and leg B answered is On call. On
	an incoming call the start is Ringing and an answer On call."""
	if not is_event(event) or is_report(event):
		return None
	kind = str(event.get("callType") if event.get("callType") is not None else "").strip()
	if kind not in (CALL_STARTED, CALL_DIALLING, CALL_ANSWERED):
		return None
	outgoing, side = is_outgoing(event), leg(event)
	if outgoing and side == LEG_B:
		state = ON_CALL if kind == CALL_ANSWERED else AGENT_PICKED
	elif outgoing:
		state = AGENT_PICKED if kind == CALL_ANSWERED else RINGING
	else:
		state = ON_CALL if kind == CALL_ANSWERED else RINGING
	number = str(event.get("DestinationNumber") or "").strip()
	return {
		"call_id": call_key(event),
		"direction": OUTGOING if outgoing else INCOMING,
		"live_status": state,
		"customer_number": None if outgoing else e164(event.get("SourceNumber")),
		"reference_id": call_key(event) if outgoing else None,
		"agent": {"contact": number} if number and not outgoing else None,
		"started_at": local_time(event.get("StartTime")),
	}


# ---------- click-to-call ----------


def missing_call_settings() -> list[str]:
	"""Labels of the settings click-to-call can't do without."""
	return [
		label
		for label, value in (
			(_("Bonvoice API token"), secret("bonvoice_api_token")),
			(_("Outgoing number (caller ID)"), setting("bonvoice_caller_id")),
			(_("Outgoing channel ID"), setting("bonvoice_channel_id")),
		)
		if not str(value or "").strip()
	]


def new_event_id() -> str:
	"""Bonvoice's eventID: unique, alphanumeric, 8 to 16 characters."""
	return uuid4().hex[:EVENT_ID_LENGTH]


def click_to_call_body(customer: str, agent_number: str, event_id: str) -> dict:
	"""The Auto Call request: the telecaller's phone (destination, leg A) rings first, then the
	lead (legBDestination), both from the outgoing number and channel; once each."""
	caller_id = dial_number(setting("bonvoice_caller_id"))
	channel = str(setting("bonvoice_channel_id") or "").strip()
	return {
		"autocallType": AUTOCALL_TYPE,
		"destination": dial_number(agent_number),
		"legACallerID": caller_id,
		"legAChannelID": channel,
		"legADialAttempts": "1",
		"legBDestination": dial_number(customer),
		"legBCallerID": caller_id,
		"legBChannelID": channel,
		"legBDialAttempts": "1",
		"eventID": event_id,
	}


def auth_headers() -> dict:
	return {"Authorization": f"Token {secret('bonvoice_api_token') or ''}"}


def place_call(body: dict) -> None:
	"""POST the Auto Call request. Bonvoice answers {"responseCode": 200, "responseDescription":
	"Success", "responseType": "Success"}; anything else is a BonvoiceError with its reason."""
	try:
		response = requests.post(CLICK_TO_CALL_URL, json=body, headers=auth_headers(), timeout=TIMEOUT)
	except requests.RequestException:
		# the request's headers carry the token, so nothing of the exception is shown or logged
		raise BonvoiceError(_("Couldn't reach Bonvoice. Try again in a minute.")) from None
	try:
		answer = response.json()
	except ValueError:
		answer = {}
	answer = answer if isinstance(answer, dict) else {}
	if response.ok and str(answer.get("responseType") or "").strip().lower() == "success":
		return
	reason = str(answer.get("responseDescription") or answer.get("message") or "")[:200]
	raise BonvoiceError(call_refused(response.status_code, reason))


def call_refused(status: int, reason: str | None) -> str:
	"""A refusal people can act on."""
	if status in (401, 403):
		return _(
			"Bonvoice didn't accept the call: it refused the API token. Ask an admin to check Settings → Telephony."
		)
	if reason:
		return _("Bonvoice didn't accept the call: {0}").format(reason)
	return _("Bonvoice didn't accept the call ({0}). Try again in a minute.").format(status)


# ---------- checking the token, looking a call up ----------


def get_json(url: str) -> dict:
	"""GET a Bonvoice API with the token: its JSON answer, or a BonvoiceError."""
	try:
		response = requests.get(url, headers=auth_headers(), timeout=TIMEOUT)
	except requests.RequestException:
		raise BonvoiceError(_("Couldn't reach Bonvoice. Try again in a minute.")) from None
	if response.status_code in (401, 403):
		raise BonvoiceError(_("Bonvoice refused the API token."))
	try:
		answer = response.json()
	except ValueError:
		answer = None
	if not response.ok or not isinstance(answer, dict):
		raise BonvoiceError(_("Bonvoice answered with an error ({0}).").format(response.status_code))
	return answer


def check_token() -> None:
	"""Read Bonvoice's route list, which places no call: a BonvoiceError when the token is refused."""
	answer = get_json(ROUTE_LIST_URL)
	if str(answer.get("status")) == "0":
		raise BonvoiceError(
			_("Bonvoice refused the API token: {0}").format(str(answer.get("message") or "")[:200])
		)


def fetch_call_legs(event_id: str) -> list[dict]:
	"""A click-to-call's ended legs (`get-autocall-log/<eventID>`), each shaped as the Call
	Hangup the webhook would have sent, so `parse_report` and the normal receive path take them."""
	answer = get_json(AUTOCALL_LOG_URL.format(event_id))
	rows = answer.get("data")
	rows = rows if isinstance(rows, list) else [rows] if isinstance(rows, dict) else []
	return [
		{**without_secrets(row), "DataSource": "Bonvoice", "eventID": row.get("eventID") or event_id}
		for row in rows
		if isinstance(row, dict) and str(row.get("EndTime") or "").strip()
	]
