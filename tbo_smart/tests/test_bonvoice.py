import json
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_to_date, now_datetime

from tbo_smart.api import telephony as api
from tbo_smart.patches.v1 import reread_bonvoice_click_to_calls, scrub_bonvoice_account_id
from tbo_smart.telephony import bonvoice, calls
from tbo_smart.test_utils import (
	TEST_BONVOICE_TOKEN,
	bonvoice_hangup,
	bonvoice_notification,
	bonvoice_outgoing_hangup,
	clear_dial_locks,
	delete_sales_records,
	delete_telephony_records,
	disable_smart_leads,
	disable_telephony,
	enable_bonvoice,
	enable_callerdesk,
	make_lead,
	make_user,
	myoperator_response,
	post_bonvoice_webhook,
)

BDE = "bv.bde@tbosmart.test"
BDE2 = "bv.bde2@tbosmart.test"
ADMIN = "bv.admin@tbosmart.test"
NUMBER = "+919876543210"
UNKNOWN_NUMBER = "+919800011122"
NUMBERS = (NUMBER, UNKNOWN_NUMBER)
AUDIO = b"ID3\x03\x00\x00\x00\xff\xfb\x90"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt \xff\xfb\x90"
RECORDING_URL = "https://recordings.bonvoice.test/2026/12/02/BV-IN-1.mp3"
# the Auto Call API's documented success answer
CLICK_SUCCESS = {"responseCode": 200, "responseDescription": "Success", "responseType": "Success"}
AGENTS = [
	{"user": BDE, "mobile": "9000000001"},
	{"user": BDE2, "mobile": None, "myoperator_user_id": "MO-2"},
]


class TestBonvoice(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		frappe.set_user("Administrator")
		make_user(BDE, ["Sales User"])
		make_user(BDE2, ["Sales User"])
		make_user(ADMIN, ["System Manager"])

	def setUp(self):
		frappe.set_user("Administrator")
		delete_telephony_records(NUMBERS)
		clear_dial_locks((BDE, BDE2))
		delete_sales_records((BDE, BDE2))
		disable_smart_leads()
		enable_bonvoice(AGENTS)
		self.lead = make_lead(BDE, "Caller Known", mobile_no="098765 43210")

	def tearDown(self):
		frappe.set_user("Administrator")
		disable_telephony()
		disable_smart_leads()

	def call_of(self, call_id: str):
		return frappe.get_doc("TBO Call", {"call_id": call_id})

	def place_click_to_call(self, answer=None):
		frappe.set_user(BDE)
		response = answer or myoperator_response(200, CLICK_SUCCESS)
		with patch("tbo_smart.telephony.bonvoice.requests.post", return_value=response) as post:
			result = api.click_to_call(self.lead)
		frappe.set_user("Administrator")
		return result, post

	def status_of(self, reference_id: str, user: str = BDE) -> dict:
		frappe.set_user(user)
		try:
			return api.get_call_status(reference_id)
		finally:
			frappe.set_user("Administrator")


class TestIncoming(TestBonvoice):
	def test_an_answered_call_lands_on_the_lead_as_the_agent(self):
		self.assertEqual(post_bonvoice_webhook(bonvoice_hangup()), {"ok": True})
		call = self.call_of("BV-IN-1")
		self.assertEqual(
			(call.lead, call.agent, call.status, call.direction, call.customer_number),
			(self.lead, BDE, "Answered", "Incoming", NUMBER),
		)
		# the Call Hangup has no duration: its start and end times give it
		self.assertEqual((call.duration, call.talk_seconds), (82, 82))
		self.assertEqual(frappe.db.get_value("Event", call.event, "owner"), BDE)

	def test_a_wrong_or_missing_secret_is_refused(self):
		for token in ("wrong", None):
			with self.assertRaises(frappe.PermissionError):
				post_bonvoice_webhook(bonvoice_hangup(), token=token)
		self.assertEqual(frappe.db.count("TBO Call"), 0)

	def test_it_is_refused_while_another_provider_is_chosen(self):
		enable_callerdesk(AGENTS)
		with self.assertRaises(frappe.PermissionError):
			post_bonvoice_webhook(bonvoice_hangup())

	def test_a_missed_call_is_missed_with_a_call_back(self):
		post_bonvoice_webhook(bonvoice_hangup(callID="BV-MISS", Status="NOANSWER"))
		call = self.call_of("BV-MISS")
		self.assertEqual((call.status, call.provider_status, call.talk_seconds), ("Missed", "NOANSWER", 0))
		self.assertTrue(call.call_back)

	def test_an_agent_who_missed_it_waits_for_the_callers_leg(self):
		# ringing all agents: one agent's missed leg says nothing about the call
		missed = bonvoice_hangup(Leg="B", Status="NOANSWER", DestinationNumber="9000000009")
		self.assertEqual(post_bonvoice_webhook(missed), {"ok": True, "ignored": True})
		self.assertEqual(post_bonvoice_webhook(bonvoice_hangup()), {"ok": True})
		self.assertEqual(self.call_of("BV-IN-1").status, "Answered")

	def test_an_agents_answered_leg_settles_the_call_and_the_callers_leg_is_a_duplicate(self):
		self.assertEqual(post_bonvoice_webhook(bonvoice_hangup(Leg="B")), {"ok": True})
		self.assertEqual(post_bonvoice_webhook(bonvoice_hangup()), {"ok": True, "duplicate": True})
		self.assertEqual(frappe.db.count("TBO Call", {"call_id": "BV-IN-1"}), 1)

	def test_an_unknown_caller_becomes_a_lead_of_the_agent(self):
		post_bonvoice_webhook(bonvoice_hangup(callID="BV-NEW", SourceNumber="9800011122"))
		call = self.call_of("BV-NEW")
		self.assertTrue(call.lead)
		self.assertEqual(frappe.db.get_value("Lead", call.lead, "lead_owner"), BDE)

	def test_a_telecaller_trying_our_number_is_not_made_a_lead(self):
		# seen live: a telecaller rang the IVR from their own mobile, nobody answered
		post_bonvoice_webhook(
			bonvoice_hangup(
				callID="BV-SELF", SourceNumber="9000000001", DestinationNumber=None, Status="NOANSWER"
			)
		)
		call = self.call_of("BV-SELF")
		self.assertEqual((call.status, call.lead, call.call_back), ("Missed", None, None))
		self.assertFalse(frappe.db.exists("Lead", {"mobile_no": ["like", "%9000000001"]}))

	def test_the_recording_is_downloaded_into_a_private_file(self):
		with patch(
			"tbo_smart.telephony.calls.requests.get", return_value=myoperator_response(200, {}, content=AUDIO)
		) as get:
			post_bonvoice_webhook(bonvoice_hangup(ResourceURL=RECORDING_URL))
		self.assertEqual(get.call_args.args[0], RECORDING_URL)
		recording = calls.recording_file(self.call_of("BV-IN-1").name)
		self.assertTrue(recording.is_private)
		self.assertEqual(recording.get_content(), AUDIO)

	def test_the_api_token_bonvoice_sends_is_never_stored(self):
		post_bonvoice_webhook(bonvoice_hangup())
		payload = self.call_of("BV-IN-1").payload
		self.assertNotIn(TEST_BONVOICE_TOKEN, payload)
		self.assertNotIn("AccountID", json.loads(payload))

	def test_calls_stored_with_the_token_lose_it(self):
		post_bonvoice_webhook(bonvoice_hangup())
		name = self.call_of("BV-IN-1").name
		frappe.db.set_value("TBO Call", name, "payload", json.dumps(bonvoice_hangup()))
		scrub_bonvoice_account_id.execute()
		payload = json.loads(frappe.db.get_value("TBO Call", name, "payload"))
		self.assertNotIn("AccountID", payload)
		self.assertEqual(payload["callID"], "BV-IN-1")

	def test_the_first_real_incoming_call_is_read(self):
		# shaped as the first real Call Hangup (2026-12-04): no Leg, the agent's number with a
		# trunk 0, the talk time in CallDuration, and a WAV recording behind a link without an
		# extension
		link = "https://backend.pbx.bonvoice.test/externalapi/v1/1/downloadvoice/2026-12-04_1.2-48-98/"
		event = bonvoice_hangup(
			Leg="",
			callID="1.2-48-98",
			DestinationNumber="09000000001",
			CallDuration="20",
			DTMF="1",
			ResourceURL=link,
			Network="gsm",
			TransferAgent="None",
			HangupBy="customer",
			callerCountryCode="91",
		)
		with patch(
			"tbo_smart.telephony.calls.requests.get", return_value=myoperator_response(200, {}, content=WAV)
		):
			self.assertEqual(post_bonvoice_webhook(event), {"ok": True})
		call = self.call_of("1.2-48-98")
		self.assertEqual(
			(call.lead, call.agent, call.status, call.duration, call.talk_seconds),
			(self.lead, BDE, "Answered", 20, 20),
		)
		recording = calls.recording_file(call.name)
		self.assertTrue(recording.file_name.endswith(".wav"))
		self.assertEqual(recording.get_content(), WAV)

	def test_the_ringing_call_shows_to_the_agent_it_rings(self):
		self.assertEqual(post_bonvoice_webhook(bonvoice_notification()), {"ok": True})
		frappe.set_user(BDE)
		incoming = api.get_incoming_call()
		self.assertEqual(
			(incoming["enabled"], incoming["call"]["lead"], incoming["call"]["state"]),
			(True, self.lead, "ringing"),
		)
		frappe.set_user("Administrator")
		post_bonvoice_webhook(bonvoice_notification(callType="1"))
		self.assertEqual(self.call_of("BV-IN-1").live_status, "On call")
		post_bonvoice_webhook(bonvoice_hangup())
		frappe.set_user(BDE)
		self.assertIsNone(api.get_incoming_call()["call"])

	def test_the_agent_being_dialled_sees_the_call(self):
		# as Bonvoice sent it live on 2026-12-07: callType 0.5, AgentStatus DIALLING
		dialling = bonvoice_notification(callType="0.5", AgentStatus="DIALLING", DepartmentName="SALES")
		self.assertEqual(post_bonvoice_webhook(dialling), {"ok": True})
		self.assertEqual(
			(self.call_of("BV-IN-1").live_status, self.call_of("BV-IN-1").agent), ("Ringing", BDE)
		)
		frappe.set_user(BDE)
		self.assertEqual(api.get_incoming_call()["call"]["lead"], self.lead)

	def test_a_start_naming_no_agent_then_the_agent_dialled(self):
		post_bonvoice_webhook(bonvoice_notification(DestinationNumber=""))
		self.assertIsNone(self.call_of("BV-IN-1").agent)
		dialling = bonvoice_notification(callType="0.5", AgentStatus="DIALLING")
		self.assertEqual(post_bonvoice_webhook(dialling), {"ok": True})
		self.assertEqual(self.call_of("BV-IN-1").agent, BDE)
		self.assertEqual(post_bonvoice_webhook(dialling), {"ok": True, "duplicate": True})

	def test_a_form_encoded_hangup_is_read_too(self):
		event = {k: v for k, v in bonvoice_hangup(callID="BV-FORM").items() if isinstance(v, str)}
		with patch("tbo_smart.api.telephony.frappe.request", new=MagicMock()) as request:
			request.get_json.return_value = None
			request.form.to_dict.return_value = event
			self.assertEqual(api.webhook_body(), event)


class TestClickToCall(TestBonvoice):
	def test_the_request_rings_the_agent_first_then_the_lead(self):
		result, post = self.place_click_to_call()
		self.assertEqual(result["message"], "Bonvoice is calling your phone…")
		self.assertFalse(result["can_end"])
		self.assertEqual(result["number"], NUMBER)
		self.assertEqual(post.call_args.args[0], bonvoice.CLICK_TO_CALL_URL)
		self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": f"Token {TEST_BONVOICE_TOKEN}"})
		event_id = result["reference_id"]
		self.assertTrue(event_id.isalnum() and len(event_id) == 16)
		self.assertEqual(
			post.call_args.kwargs["json"],
			{
				"autocallType": "3",
				"destination": "9000000001",
				"legACallerID": "8000000000",
				"legAChannelID": "11",
				"legADialAttempts": "1",
				"legBDestination": "9876543210",
				"legBCallerID": "8000000000",
				"legBChannelID": "11",
				"legBDialAttempts": "1",
				"eventID": event_id,
			},
		)

	def test_refusals_are_in_plain_words_and_never_show_the_token(self):
		for answer, expected in (
			(myoperator_response(401, {}), "refused the API token"),
			(
				myoperator_response(200, {"responseType": "Failed", "responseDescription": "Invalid number"}),
				"Invalid number",
			),
		):
			clear_dial_locks((BDE,))
			with self.assertRaises(bonvoice.BonvoiceError) as raised:
				self.place_click_to_call(answer)
			self.assertIn(expected, str(raised.exception))
		clear_dial_locks((BDE,))
		frappe.set_user(BDE)
		with patch(
			"tbo_smart.telephony.bonvoice.requests.post",
			side_effect=requests.ConnectionError(TEST_BONVOICE_TOKEN),
		):
			with self.assertRaises(bonvoice.BonvoiceError) as raised:
				api.click_to_call(self.lead)
		self.assertNotIn(TEST_BONVOICE_TOKEN, str(raised.exception))

	def test_a_person_needs_a_mobile_and_the_settings_need_their_fields(self):
		self.assertTrue(calls.can_call(BDE))
		# a MyOperator user ID rings nothing at Bonvoice
		self.assertFalse(calls.can_call(BDE2))
		enable_bonvoice(AGENTS, bonvoice_channel_id=None)
		frappe.set_user(BDE)
		with self.assertRaises(frappe.ValidationError) as raised:
			api.click_to_call(self.lead)
		self.assertIn("Outgoing channel ID", str(raised.exception))

	def test_the_lead_leg_closes_the_call_on_its_lead(self):
		event_id = self.place_click_to_call()[0]["reference_id"]
		self.assertEqual(self.status_of(event_id)["state"], "calling")
		post_bonvoice_webhook(bonvoice_notification(Direction="OutBound", Leg="A", eventID=event_id))
		self.assertEqual(self.status_of(event_id)["state"], "ringing")
		post_bonvoice_webhook(
			bonvoice_notification(Direction="OutBound", Leg="A", callType="1", eventID=event_id)
		)
		self.assertEqual(self.status_of(event_id)["state"], "ringing_lead")
		post_bonvoice_webhook(
			bonvoice_notification(Direction="OutBound", Leg="B", callType="1", eventID=event_id)
		)
		self.assertEqual(self.status_of(event_id)["state"], "on_call")
		# the telecaller hanging up their answered leg leaves the call to the lead's leg
		agent_leg = bonvoice_outgoing_hangup(event_id, Leg="A")
		self.assertEqual(post_bonvoice_webhook(agent_leg), {"ok": True, "ignored": True})
		self.assertEqual(post_bonvoice_webhook(bonvoice_outgoing_hangup(event_id)), {"ok": True})
		status = self.status_of(event_id)
		self.assertEqual((status["state"], status["answered"], status["talk_seconds"]), ("ended", True, 82))
		call = self.call_of(event_id)
		self.assertEqual(
			(call.lead, call.agent, call.direction, call.customer_number, call.reference_id),
			(self.lead, BDE, "Outgoing", NUMBER, event_id),
		)

	def test_a_telecaller_who_never_picked_up_is_not_an_attempt_on_the_lead(self):
		event_id = self.place_click_to_call()[0]["reference_id"]
		# as the first real one (2026-12-04): Status "None", the telecaller's answer in AgentStatus
		post_bonvoice_webhook(
			bonvoice_outgoing_hangup(event_id, Leg="A", Status="None", AgentStatus="NOANSWER")
		)
		call = self.call_of(event_id)
		self.assertEqual(
			(call.status, call.provider_status, call.customer_number, call.lead),
			("Missed", "agent-noanswer", NUMBER, self.lead),
		)
		self.assertIsNone(calls.call_outcome(call.status, call.provider_status))
		self.assertEqual(self.status_of(event_id)["answered"], False)

	def test_the_lead_is_the_number_that_isnt_a_telecallers(self):
		# the first real calls put the lead in SourceNumber; the documentation, in DestinationNumber
		for call_id, source, destination in (
			("BV-REAL", "9876543210", "9000000001"),
			("BV-DOCS", "9000000001", "9876543210"),
		):
			post_bonvoice_webhook(
				bonvoice_outgoing_hangup(call_id, SourceNumber=source, DestinationNumber=destination)
			)
			self.assertEqual(self.call_of(call_id).customer_number, NUMBER)

	def test_click_to_calls_stored_before_are_read_again(self):
		event_id = self.place_click_to_call()[0]["reference_id"]
		report = bonvoice_outgoing_hangup(event_id, Leg="A", Status="None", AgentStatus="NOANSWER")
		post_bonvoice_webhook(report)
		call = self.call_of(event_id)
		# as the first version stored it
		frappe.db.set_value(
			"TBO Call", call.name, {"customer_number": "+919000000001", "provider_status": "agent-none"}
		)
		frappe.db.set_value("Event", call.event, "subject", "Unanswered call to +919000000001")
		reread_bonvoice_click_to_calls.execute()
		call = self.call_of(event_id)
		self.assertEqual((call.customer_number, call.provider_status), (NUMBER, "agent-noanswer"))
		self.assertIn(NUMBER, frappe.db.get_value("Event", call.event, "subject"))

	def test_a_busy_lead_is_a_busy_attempt(self):
		event_id = self.place_click_to_call()[0]["reference_id"]
		post_bonvoice_webhook(bonvoice_outgoing_hangup(event_id, Status="BUSY"))
		call = self.call_of(event_id)
		self.assertEqual(calls.call_outcome(call.status, call.provider_status), "Busy")


class TestMissedReports(TestBonvoice):
	def autocall_log(self, event_id: str, **fields):
		row = {
			k: v
			for k, v in bonvoice_outgoing_hangup(event_id, **fields).items()
			if k not in ("DataSource", "callType")
		}
		return myoperator_response(200, {"status": "1", "data": [{**row, "CallDuration": 40}]})

	def test_the_box_looks_its_call_up_by_the_event_id(self):
		event_id = self.place_click_to_call()[0]["reference_id"]
		frappe.set_user(BDE)
		with patch(
			"tbo_smart.telephony.bonvoice.requests.get", return_value=self.autocall_log(event_id)
		) as get:
			self.assertEqual(api.refresh_call(event_id), {"stored": 1})
		self.assertEqual(get.call_args.args[0], bonvoice.AUTOCALL_LOG_URL.format(event_id))
		frappe.set_user("Administrator")
		call = self.call_of(event_id)
		self.assertEqual((call.status, call.duration, call.lead), ("Answered", 40, self.lead))

	def test_a_call_left_open_is_closed_every_ten_minutes(self):
		event_id = self.place_click_to_call()[0]["reference_id"]
		post_bonvoice_webhook(bonvoice_notification(Direction="OutBound", Leg="A", eventID=event_id))
		name = self.call_of(event_id).name
		frappe.db.set_value(
			"TBO Call", name, "modified", add_to_date(now_datetime(), minutes=-10), update_modified=False
		)
		frappe.cache.delete_value(calls.RECONCILE_LOCK_KEY)
		with patch("tbo_smart.telephony.bonvoice.requests.get", return_value=self.autocall_log(event_id)):
			calls.reconcile_bonvoice()
		self.assertEqual(frappe.db.get_value("TBO Call", name, "live_status"), "Ended")


class TestSettings(TestBonvoice):
	def setUp(self):
		super().setUp()
		frappe.set_user(ADMIN)

	def test_the_webhook_address_is_bonvoices_and_the_token_never_comes_back(self):
		settings = api.get_settings()
		self.assertTrue(
			settings["webhook"]["url"].endswith("/api/method/tbo_smart.api.telephony.bonvoice_webhook")
		)
		self.assertEqual(settings["webhook"]["header"], "X-Webhook-Token")
		self.assertNotIn(TEST_BONVOICE_TOKEN, frappe.as_json(settings))
		self.assertTrue(settings["secrets"]["bonvoice_api_token"]["set"])

	def test_test_connection_reads_the_route_list(self):
		with patch(
			"tbo_smart.telephony.bonvoice.requests.get",
			return_value=myoperator_response(200, {"status": "1", "data": []}),
		) as get:
			self.assertTrue(api.test_connection()["ok"])
		self.assertEqual(get.call_args.args[0], bonvoice.ROUTE_LIST_URL)
		with patch("tbo_smart.telephony.bonvoice.requests.get", return_value=myoperator_response(401, {})):
			answer = api.test_connection()
		self.assertFalse(answer["ok"])
		self.assertIn("refused the API token", answer["message"])
