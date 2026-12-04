"""Telephony through MyOperator, CallerDesk or Bonvoice (docs/telephony-myoperator.md §4,
docs/telephony-callerdesk.md, docs/telephony-bonvoice.md).

- `myoperator_webhook`: MyOperator's Webhooks v2 (guest, rate limited, the shared secret in the
  X-Webhook-Token header is the only key).
- `callerdesk_webhook`: CallerDesk's Call Report (guest, rate limited, the long token in the
  webhook's address is the only key).
- `bonvoice_webhook`: Bonvoice's Call Notification and Call Hangup (guest, rate limited, the
  webhook secret in the X-Webhook-Token header is the only key, as MyOperator's).
- `click_to_call`, `call_recording`: for a salesperson, or for the hub's integration user acting
  for one (`acting_user`, as in tbo_smart.api.hub_leads).
- The settings (`get_settings`, `save_settings`, `test_connection`, `regenerate_webhook_secret`):
  System Managers, here or through the hub. Secrets never come back, except a new webhook
  secret once, right after it is made.
"""

import hmac
import json
import mimetypes
from contextlib import nullcontext

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit

from tbo_smart.api.hub_leads import acting_as
from tbo_smart.api.mobile.crm import get_crm_users
from tbo_smart.telephony import (
	BONVOICE,
	CALLERDESK,
	SETTINGS,
	bonvoice,
	callerdesk,
	calls,
	myoperator,
	provider,
	secret,
	telephony_enabled,
)

TOKEN_HEADER = "X-Webhook-Token"
WEBHOOK_METHOD = "tbo_smart.api.telephony.myoperator_webhook"
CALLERDESK_WEBHOOK_METHOD = "tbo_smart.api.telephony.callerdesk_webhook"
BONVOICE_WEBHOOK_METHOD = "tbo_smart.api.telephony.bonvoice_webhook"
BONVOICE_WEBHOOKS = ("Call Notification - JSON", "Call Hangup - JSON")
SECRET_FIELDS = (
	"myoperator_api_key",
	"myoperator_secret_token",
	"myoperator_api_token",
	"callerdesk_api_key",
	"bonvoice_api_token",
)
FIELDS = (
	"enable_telephony",
	"telephony_provider",
	"callerdesk_deskphone",
	"callerdesk_group",
	"myoperator_company_id",
	"myoperator_public_ivr_id",
	"myoperator_caller_id",
	"bonvoice_caller_id",
	"bonvoice_channel_id",
	"telephony_create_leads",
	"telephony_fallback_owner",
	"telephony_recording_days",
	"telephony_recording_notice",
	"enable_call_summary",
	"call_summary_min_seconds",
	"transcription_model",
	"transcription_price_per_minute",
)
AGENT_FIELDS = ("user", "myoperator_user_id", "extension", "mobile", "callerdesk_number")


# ---------- MyOperator's webhook ----------


@frappe.whitelist(allow_guest=True, methods=["POST"])  # the shared secret is the key - nosemgrep
@rate_limit(limit=600, seconds=60)
def myoperator_webhook() -> dict:
	"""A Webhooks v2 event. Only a request whose X-Webhook-Token header is the webhook secret is
	read; nothing in the payload decides who may call this. A finished call is stored once by
	its call ID and processed in the background."""
	if not telephony_enabled():
		frappe.throw(_("Telephony is switched off."), frappe.PermissionError)
	require_webhook_secret()
	try:
		event = json.loads(frappe.request.get_data(as_text=True) or "{}")
	except ValueError:
		frappe.throw(_("The body must be JSON."))
	return calls.receive(event)


@frappe.whitelist(allow_guest=True, methods=["POST"])  # the token in the address is the key - nosemgrep
@rate_limit(limit=600, seconds=60)
def callerdesk_webhook(token: str | None = None) -> dict:
	"""A CallerDesk Call Report or Live Call event (JSON). Only a request whose `token` in the address
	is the webhook token is read; nothing in the payload decides who may call this. A call is
	stored once by its CallSid and processed in the background."""
	if not telephony_enabled() or provider() != CALLERDESK:
		frappe.throw(_("Telephony is switched off."), frappe.PermissionError)
	expected = secret("callerdesk_webhook_token") or ""
	# with a JSON body Frappe builds the arguments from the body alone, so the address's
	# `token` never arrives as an argument: read it from the address itself
	token = frappe.request.args.get("token") or token or ""
	if not expected or not hmac.compare_digest(token.encode(), expected.encode()):
		frappe.throw(_("Not allowed."), frappe.PermissionError)
	report = webhook_body()
	if callerdesk.is_live(report):
		return calls.receive_live(report)
	if not callerdesk.is_report(report):
		# an "APP Call Report" (undocumented shape) without a CallSid: the reconcile finds the call
		calls.note_unknown_event(report)
		return {"ok": True, "ignored": True}
	return calls.receive(report)


@frappe.whitelist(allow_guest=True, methods=["POST"])  # the shared secret is the key - nosemgrep
@rate_limit(limit=600, seconds=60)
def bonvoice_webhook() -> dict:
	"""A Bonvoice Call Hangup (a leg ended) or Call Notification (a leg started or was answered),
	JSON or form-encoded. Only a request whose X-Webhook-Token header is the webhook secret is
	read; nothing in the payload decides who may call this. A call is stored once by its eventID
	(a click-to-call) or callID and processed in the background."""
	if not telephony_enabled() or provider() != BONVOICE:
		frappe.throw(_("Telephony is switched off."), frappe.PermissionError)
	require_webhook_secret()
	event = bonvoice.without_secrets(webhook_body())
	if bonvoice.is_report(event):
		return calls.receive(event)
	if bonvoice.is_event(event):
		return calls.receive_live(event)
	calls.note_unknown_event(event)
	return {"ok": True, "ignored": True}


def require_webhook_secret() -> None:
	"""The request's X-Webhook-Token header is the saved webhook secret, else "Not allowed"."""
	expected = secret("telephony_webhook_secret") or ""
	given = frappe.get_request_header(TOKEN_HEADER) or ""
	if not expected or not hmac.compare_digest(given.encode(), expected.encode()):
		frappe.throw(_("Not allowed."), frappe.PermissionError)


def webhook_body() -> dict:
	"""The webhook's fields: a JSON body, else the same fields form-encoded."""
	body = frappe.request.get_json(silent=True)
	if not isinstance(body, dict):
		body = frappe.request.form.to_dict() or None
	if not isinstance(body, dict):
		frappe.throw(_("The body must be JSON."))
	return body


# ---------- calling and listening ----------


@frappe.whitelist(methods=["POST"])
def click_to_call(lead: str, number: str | None = None, acting_user: str | None = None) -> dict:
	"""MyOperator rings the person's phone, then the lead (`number`: one of the lead's numbers,
	default its mobile). {ok, message, number, reference_id}."""
	with acting_as(acting_user):
		try:
			return calls.click_to_call(lead, number)
		except (myoperator.MyOperatorError, callerdesk.CallerDeskError, bonvoice.BonvoiceError) as e:
			# through frappe.throw, so the provider's reason reaches the hub and the app as a
			# message; a bare raise arrived there as "the ERP site ran into a problem (417)"
			frappe.throw(str(e), exc=type(e))


@frappe.whitelist()
def get_call_status(reference_id: str, acting_user: str | None = None) -> dict:
	"""Where the person's click-to-call is (the `reference_id` click_to_call returned), for the
	hub's call box: {state: calling | ringing | on_call | ended, call, lead, number, answered,
	duration, talk_seconds}. Only the person who placed the call may ask."""
	with acting_as(acting_user):
		return calls.call_status(reference_id)


@frappe.whitelist(methods=["POST"])
def refresh_call(reference_id: str, acting_user: str | None = None) -> dict:
	"""For the hub's call box when it can't see a call any more (its webhook may have been
	missed): look the person's own recent calls up in CallerDesk's call report and store the
	ones missing (Bonvoice: this call's legs). {stored}. Only the person who placed the call may
	ask; MyOperator: {stored: 0}."""
	with acting_as(acting_user):
		try:
			return calls.refresh_my_call(reference_id)
		except (callerdesk.CallerDeskError, bonvoice.BonvoiceError) as e:
			frappe.throw(str(e), exc=type(e))


@frappe.whitelist(methods=["POST"])
def end_call(reference_id: str, acting_user: str | None = None) -> dict:
	"""End the person's own click-to-call (the `reference_id` click_to_call returned), for the
	hub's call box: {ok}. CallerDesk only; a refusal says to hang up on the phone."""
	with acting_as(acting_user):
		try:
			return calls.end_call(reference_id)
		except callerdesk.CallerDeskError as e:
			frappe.throw(str(e), exc=type(e))


@frappe.whitelist()
def get_incoming_call(acting_user: str | None = None) -> dict:
	"""{enabled, call: {call, number, lead, lead_name, state} | None}: the call coming in to the
	person now (CallerDesk's Live Call events), for the hub's "Incoming call" notice. `enabled`
	is whether the person is set up for calling at all: when it is false the hub stops asking."""
	with acting_as(acting_user):
		enabled = calls.can_call()
		return {"enabled": enabled, "call": calls.incoming_call() if enabled else None}


@frappe.whitelist()
def call_recording(call: str, acting_user: str | None = None) -> None:
	"""The call's recording, to a person who may read its lead."""
	with acting_as(acting_user):
		recording = calls.recording_file(call)
		content = recording.get_content()
	frappe.local.response.filename = recording.file_name
	frappe.local.response.filecontent = content
	frappe.local.response.content_type = mimetypes.guess_type(recording.file_name)[0] or "audio/mpeg"
	frappe.local.response.display_content_as = "inline"
	frappe.local.response.type = "download"


# ---------- settings ----------


def settings_caller(acting_user: str | None):
	"""The settings actions run for the hub's person when the hub names one (acting_user), else
	for whoever is signed in on this site's desk form, as require_manager checks. Without this a
	System Manager who also holds the hub integration role (Administrator) was refused on the
	desk form with "Name the hub user this call is for"."""
	return acting_as(acting_user) if acting_user else nullcontext()


def require_manager() -> None:
	if frappe.session.user != "Administrator" and "System Manager" not in frappe.get_roles():
		frappe.throw(_("Only a System Manager can change the telephony settings."), frappe.PermissionError)


def webhook_url() -> str:
	"""Where MyOperator (or Bonvoice, when it is chosen) sends its webhooks with the secret header."""
	method = BONVOICE_WEBHOOK_METHOD if provider() == BONVOICE else WEBHOOK_METHOD
	return frappe.utils.get_url(f"/api/method/{method}")


def callerdesk_webhook_url() -> str | None:
	"""The address to paste into CallerDesk's webhook: it carries the token."""
	token = secret("callerdesk_webhook_token")
	return frappe.utils.get_url(f"/api/method/{CALLERDESK_WEBHOOK_METHOD}?token={token}") if token else None


def masked(value: str | None) -> dict:
	"""{set, masked}: enough of a secret to tell which one is saved, never the secret."""
	if not value:
		return {"set": False, "masked": None}
	return {"set": True, "masked": f"…{value[-4:]}" if len(value) >= 16 else "…"}


def settings_payload() -> dict:
	doc = frappe.get_single(SETTINGS)
	return {
		"settings": {field: doc.get(field) for field in FIELDS},
		"agents": [{field: row.get(field) for field in AGENT_FIELDS} for row in doc.telephony_agents],
		"secrets": {
			field: masked(secret(field))
			for field in (*SECRET_FIELDS, "telephony_webhook_secret", "callerdesk_webhook_token")
		},
		"webhook": {
			"url": webhook_url(),
			"header": TOKEN_HEADER,
			"events": list(BONVOICE_WEBHOOKS if provider() == BONVOICE else myoperator.CALL_EVENTS),
		},
		"users": [{"email": row.user, "full_name": row.full_name} for row in get_crm_users(None)],
	}


@frappe.whitelist()
def get_settings(acting_user: str | None = None) -> dict:
	"""{settings, agents, secrets: {field: {set, masked}}, webhook: {url, header, events}, users}."""
	with acting_as(acting_user):
		require_manager()
		return settings_payload()


@frappe.whitelist(methods=["POST"])
def save_settings(values: dict | str, acting_user: str | None = None) -> dict:
	"""Save the fields sent; `agents` replaces the mapping. A secret that isn't sent is kept;
	"" removes it."""
	with acting_as(acting_user):
		require_manager()
		values = frappe.parse_json(values) if isinstance(values, str) else values
		if not isinstance(values, dict):
			frappe.throw(_("values must be an object."))
		doc = frappe.get_single(SETTINGS)
		for field in FIELDS:
			if field in values:
				doc.set(field, values[field])
		for field in SECRET_FIELDS:
			if field in values:
				doc.set(field, (values[field] or "").strip())
		if "agents" in values:
			doc.set("telephony_agents", [])
			for row in values["agents"] or []:
				doc.append("telephony_agents", {field: (row or {}).get(field) for field in AGENT_FIELDS})
		doc.save(ignore_permissions=True)
		return settings_payload()


@frappe.whitelist(methods=["POST"])
def regenerate_webhook_secret(acting_user: str | None = None) -> dict:
	"""A new webhook secret: {secret, header, url}. Shown this once; the old one stops working."""
	with settings_caller(acting_user):
		require_manager()
		value = frappe.generate_hash(length=40)
		doc = frappe.get_single(SETTINGS)
		doc.telephony_webhook_secret = value
		doc.save(ignore_permissions=True)
		return {"secret": value, "header": TOKEN_HEADER, "url": webhook_url()}


@frappe.whitelist()
def get_callerdesk_webhook_url(acting_user: str | None = None) -> dict:
	"""{url}: the full address to paste into CallerDesk, token included (System Managers only)."""
	with settings_caller(acting_user):
		require_manager()
		return {"url": callerdesk_webhook_url()}


@frappe.whitelist(methods=["POST"])
def regenerate_callerdesk_token(acting_user: str | None = None) -> dict:
	"""A new CallerDesk webhook token: {url}. The old address stops working."""
	with settings_caller(acting_user):
		require_manager()
		doc = frappe.get_single(SETTINGS)
		doc.callerdesk_webhook_token = frappe.generate_hash(length=40)
		doc.save(ignore_permissions=True)
		return {"url": callerdesk_webhook_url()}


@frappe.whitelist(methods=["POST"])
def test_connection(acting_user: str | None = None) -> dict:
	"""Checks the saved settings without placing a call: the calling fields are there and, for
	MyOperator, the API token lists its users (returned, to fill the mapping). CallerDesk has no
	call that checks the key without placing a call, so it only checks the fields; Bonvoice's
	token reads its route list. {ok, message, missing, users}."""
	with settings_caller(acting_user):
		require_manager()
		if provider() == BONVOICE:
			return test_bonvoice()
		if provider() == CALLERDESK:
			missing = callerdesk.missing_call_settings()
			message = (
				_("CallerDesk still needs: {0}.").format(", ".join(missing))
				if missing
				else _("CallerDesk is set up. Place a test call to check the key.")
			)
			return {"ok": not missing, "message": message, "missing": missing, "users": []}
		missing = myoperator.missing_call_settings()
		try:
			users = myoperator.list_users()
		except myoperator.MyOperatorError as e:
			return {"ok": False, "message": str(e), "missing": missing, "users": []}
		message = (
			_("MyOperator answered with {0} users. Click-to-call still needs: {1}.").format(
				len(users), ", ".join(missing)
			)
			if missing
			else _("MyOperator answered with {0} users. Click-to-call is set up.").format(len(users))
		)
		return {"ok": not missing, "message": message, "missing": missing, "users": users}


def test_bonvoice() -> dict:
	"""The calling fields are there and Bonvoice accepts the token (its route list places no call)."""
	missing = bonvoice.missing_call_settings()
	if secret("bonvoice_api_token"):
		try:
			bonvoice.check_token()
		except bonvoice.BonvoiceError as e:
			return {"ok": False, "message": str(e), "missing": missing, "users": []}
	message = (
		_("Bonvoice still needs: {0}.").format(", ".join(missing))
		if missing
		else _("Bonvoice accepted the token. Place a test call to check the numbers.")
	)
	return {"ok": not missing, "message": message, "missing": missing, "users": []}
