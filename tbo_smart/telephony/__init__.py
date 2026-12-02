"""Telephony through MyOperator, CallerDesk or Bonvoice (docs/telephony-myoperator.md,
docs/telephony-callerdesk.md, docs/telephony-bonvoice.md).

Behind TBO Smart Settings → Telephony (`enable_telephony`), off by default; the provider is
`telephony_provider` (MyOperator unless CallerDesk or Bonvoice is chosen). All land calls the same way.
MyOperator's Webhooks v2 tell this site about every call; the call lands on the lead as a call
Event with its recording, a missed call becomes a "Call back" task, and with the AI call
summary on, the recording is transcribed and summed up on the lead. Click-to-call asks
MyOperator to ring the salesperson's phone first, then the lead.
"""

import frappe
from frappe.utils import cint

from tbo_smart.sales import erpnext_installed

SETTINGS = "TBO Smart Settings"
LEAD_SOURCE = "Phone call"
MYOPERATOR, CALLERDESK, BONVOICE = "MyOperator", "CallerDesk", "Bonvoice"
INCOMING, OUTGOING = "Incoming", "Outgoing"
ANSWERED, MISSED, VOICEMAIL = "Answered", "Missed", "Voicemail"
# what a salesperson can say about a call they logged by hand, and the status it is stored as
MANUAL_OUTCOMES = {
	"Connected": ANSWERED,
	"No answer": MISSED,
	"Not answered": MISSED,
	"Busy": MISSED,
	"Voicemail": VOICEMAIL,
	"Call back": ANSWERED,
	"Not interested": ANSWERED,
	"Wrong number": MISSED,
}
# CallerDesk and Bonvoice `Status` values (lower case): the customer's line was engaged, and the
# telecaller's own side failed (so the customer was never really tried); Bonvoice's are its leg A
# Status with "agent-" in front (bonvoice.parse_report)
BUSY_STATUSES = ("busy", "agentengaged")
AGENT_SIDE_STATUSES = (
	"cancel-agent",
	"agent-unregistered",
	"agent-noanswer",
	"agent-busy",
	"agent-cancel",
)
# a TBO Call's live_status, for the call box
RINGING, AGENT_PICKED, ON_CALL, ENDED = "Ringing", "Agent picked", "On call", "Ended"
LIVE_EVENT = "live"
DEFAULT_MIN_SUMMARY_SECONDS = 30
DEFAULT_TRANSCRIPTION_MODEL = "gpt-4o-transcribe"
DEFAULT_RECORDING_DAYS = 180


def setting(fieldname: str):
	return frappe.db.get_single_value(SETTINGS, fieldname)


def telephony_enabled() -> bool:
	return erpnext_installed() and bool(cint(setting("enable_telephony")))


def provider() -> str:
	chosen = setting("telephony_provider")
	return chosen if chosen in (CALLERDESK, BONVOICE) else MYOPERATOR


def summary_enabled() -> bool:
	return telephony_enabled() and bool(cint(setting("enable_call_summary")))


def min_summary_seconds() -> int:
	return cint(setting("call_summary_min_seconds")) or DEFAULT_MIN_SUMMARY_SECONDS


def recording_days() -> int:
	return cint(setting("telephony_recording_days")) or DEFAULT_RECORDING_DAYS


def secret(fieldname: str) -> str | None:
	from frappe.utils.password import get_decrypted_password

	return get_decrypted_password(SETTINGS, SETTINGS, fieldname, raise_exception=False)
