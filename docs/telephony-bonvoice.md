# Telephony through Bonvoice (living spec, v1.4)

**Status:** built 2026-12-02; the first real incoming call landed on its lead with its recording on
2026-12-04, and the first click-to-calls the same day (one the lead didn't answer, one the
telecaller didn't pick up). Behind TBO Smart Settings →
**Telephony → Telephony provider = Bonvoice**, off by default (MyOperator stays the default
provider). Telecallers' calls through Bonvoice (pbx.bonvoice.com) land on the lead by themselves,
with their recordings, exactly as MyOperator and CallerDesk calls do (`telephony-myoperator.md`
§3, §5, §6): the same TBO Call, call Event, "Call back" task for a missed incoming call, AI
summary, retention and call batches. **Call** on the hub's lead page and in the TBO Smart app
rings the telecaller's mobile first, then the lead. No screen changed; the hub's call box works
as with MyOperator (no End call).

Code: `tbo_smart/telephony/bonvoice.py` (everything shaped like Bonvoice: `parse_report`,
`parse_live`, `click_to_call_body`, `place_call`, `fetch_call_legs`, `check_token`), the provider
switch in `tbo_smart/telephony/calls.py` (`parse_call`, `receive_live`, `click_to_call`,
`can_call`, `refresh_my_call`, `reconcile_bonvoice`) and the webhook
`tbo_smart.api.telephony.bonvoice_webhook`. Tests: `tbo_smart/tests/test_bonvoice.py`.

## 1. What Bonvoice says

Sources: Bonvoice's public API documentation (Postman, <https://documenter.getpostman.com/view/21786347/2sAY52bJfR>,
read in full on 2026-12-02) and Bonvoice support's answers of 2026-12-02. Bonvoice pointed to
*Call Log → Call Hangup - JSON* for incoming calls and *Auto Call → Click2Call API* for outgoing.

### 1.1 Confirmed

| Topic | What Bonvoice says (source) |
| --- | --- |
| Auth | Header `Authorization: Token <token>` (docs). The token is static: it doesn't expire, and a new one comes from Bonvoice support (support). |
| Click-to-call | `POST https://backend.pbx.bonvoice.com/autoDialManagement/autoCallBridging/`, JSON: `autocallType` (always `"3"`, support), `destination` (leg A, rung first), `legACallerID`, `legAChannelID`, `legADialAttempts`, `legBDestination`, `legBCallerID`, `legBChannelID`, `legBDialAttempts`, `eventID` (unique, alphanumeric, 8–16 characters), optional `callBackParams` (sent back with the call log). `ringStrategy` can be left out (support). Indian numbers only. Success: `{"responseCode": 200, "responseDescription": "Success", "responseType": "Success"}` (docs). |
| Webhooks | Bonvoice POSTs to one address of ours: *Call Notification* (`callType` 0 the call started, 1 answered, 2 hung up; live also 0.5, see below) and *Call Hangup* (adds `EndTime`, `ResourceURL` the recording, `DTMF` the IVR keys). Both: `SourceNumber`, `DestinationNumber`, `DisplayNumber`, `StartTime`, `DataSource` "Bonvoice", `AccountID`, `callID`, `Direction` (Inbound / OutBound), `Leg` (A caller, B callee), `Status`, `AgentStatus`, `eventID`, `callBackParentID`, `callBackParams`. JSON or form-encoded (docs). |
| Setting the webhook | Not in Bonvoice's panel: Bonvoice support sets the URL, and can add a fixed secret header (support). |
| Status | `ANSWERED`, `NOANSWER`, `CANCEL`, `BUSY` (support). |
| Times | India time (support). |
| Agent of an incoming call | `DestinationNumber` (support). |
| Recordings | Kept in Bonvoice's cloud for about 3–6 months (support), so they are downloaded here. |
| AccountID | Carries **our API token** in every call log (seen on the first real call, 2026-12-04): `bonvoice.without_secrets` drops it before anything is stored, and the patch `scrub_bonvoice_account_id` drops it from calls stored before. |
| First real incoming call (2026-12-04) | No `Leg`; `DestinationNumber` the agent with a trunk 0 (`09…`); `CallDuration` the talk time (20 s of a 49 s StartTime–EndTime); `ResourceURL` an `https://` link with no extension that downloads **without the token** and serves **WAV**; times `yyyy-mm-dd hh:mm:ss`. Extra fields: `Network`, `TransferAgent`, `HangupBy`, `callerCountryCode`. |
| First real click-to-calls (2026-12-04) | Both legs carry the **lead in `SourceNumber` and the telecaller in `DestinationNumber`** (the documentation has it the other way round), `DisplayNumber` our caller ID, `CallDuration` empty. Leg B: `Status` the lead's answer (`CANCEL` when unanswered), `AgentStatus` the telecaller's (`ANSWERED`). Leg A of a call the telecaller didn't pick up: `Status` `"None"`, `AgentStatus` `NOANSWER`. `callID` differs per leg, `eventID` is ours on both. No Call Notification arrived for them. |
| Lookups | `GET get-autocall-log/<eventID>/` (a click-to-call's legs), `GET get-call-record/<callID>/`, `GET external-route-list/` (docs). There is **no list of calls by date** and **no hang-up API**. |
| Calls of 2026-12-05 | A connected click-to-call reports leg B `ANSWERED` with a `ResourceURL` (recording and AI summary stored). Incoming missed calls carry no `DestinationNumber`; IVR timeouts come as `NOINPUT` (a missed call). A telecaller rang `04843506380` from their own mobile and became a lead: a caller whose number is a mapped telecaller's is now **never made a lead** (`calls.is_telecaller_number`); the call is still stored, without a lead or Call back task. |
| First Call Notifications (2026-12-07) | Turned on by Bonvoice support. While an incoming call rings an agent they send **`callType` `"0.5"`** with `AgentStatus` `DIALLING` and the agent in `DestinationNumber` (no Leg, no Status; extra field `DepartmentName`). Not in the docs: until v1.4 these were ignored, so no *Incoming call* notice showed. |

### 1.2 Still assumed

- Which `callType` values a click-to-call's notifications carry (only an incoming 0.5 seen so far).
- With ring-all, each agent rung on an incoming call may also send a leg B (the first real
  incoming call sent one report, without a Leg).

The first real calls' payloads are kept on each TBO Call (`payload`) to check these.

## 2. Settings (TBO Smart Settings → Telephony)

| Field | Use |
| --- | --- |
| Telephony provider = **Bonvoice** | Chooses Bonvoice; the MyOperator and CallerDesk fields hide. |
| Outgoing number (caller ID) (`bonvoice_caller_id`) | The number both phones see, without +91 or 0 (ours: the outgoing number Bonvoice gave). |
| Outgoing channel ID (`bonvoice_channel_id`) | The channel Bonvoice gave for that number (ours: 11). |
| API token (`bonvoice_api_token`, Password) | Sent as `Authorization: Token …`. |
| Webhook secret (`telephony_webhook_secret`, shared with MyOperator) | Bonvoice sends it in the `X-Webhook-Token` header. **Regenerate webhook secret** shows the address and the secret once, with the words to send Bonvoice support. |
| Telephony users | Each telecaller's **Mobile**: click-to-call rings it, and an incoming call's agent is found by it. |

`test_connection` checks the three calling fields and reads Bonvoice's route list with the token
(places no call). `get_settings` gives Bonvoice's webhook address and the two webhook names when
Bonvoice is chosen. Secrets never come back.

## 3. A call arriving (`bonvoice_webhook`)

Guest, POST, rate limited (600 a minute), refused unless telephony is on, Bonvoice is the
provider and the `X-Webhook-Token` header is the webhook secret. The body is JSON, or the same
fields form-encoded.

- With `EndTime` it is a **Call Hangup** → `calls.receive` (stored once, processed in the
  background as every provider's call).
- Without it, a **Call Notification** → `calls.receive_live` (the call box's live state and the
  "Incoming call" notice).
- Anything else (no `DataSource` "Bonvoice", or no id) is logged once a day by field names.
- `AccountID` (our API token) is dropped first, so it is never stored in a call's `payload`.
- The recording is saved with the extension its first bytes say (`RIFF` WAV, `ID3` MP3, `OggS`,
  `ftyp` M4A), else the link's, else mp3: Bonvoice's links have none and serve WAV.

**Which TBO Call.** A click-to-call (`Direction` OutBound with an `eventID`) is one TBO Call under
its eventID (`call_id` and `reference_id`), whichever leg reports. Any other call is one under
Bonvoice's `callID`.

**Whose number is whose** (`bonvoice.outgoing_numbers`): on a click-to-call, whichever of
`SourceNumber` and `DestinationNumber` is a mapped telecaller's number is theirs and the other is
the lead's; when neither is, `SourceNumber` is the lead (as Bonvoice sends it). A status written
`"None"` counts as empty.

**Which leg settles the call** (`bonvoice.parse_report`):

| Call | Leg | Result |
| --- | --- | --- |
| Click-to-call | B (the lead) | The call: answered when `ANSWERED`, else missed with Bonvoice's status (`BUSY` counts as a Busy attempt). |
| Click-to-call | A, the telecaller's answer (`AgentStatus`, else `Status`) not `ANSWERED` | The call, missed, `provider_status` `agent-<status>` (`agent-noanswer` when empty): the telecaller never picked up, so it is **not** an attempt on the lead (`AGENT_SIDE_STATUSES`). |
| Click-to-call | A, the telecaller answered | Ignored: the lead's leg reports the call. |
| Incoming | A (the caller) | The call. |
| Incoming | B, `ANSWERED` | The call (that agent took it); the caller's leg is then a duplicate. |
| Incoming | B, not answered | Ignored: with ring-all another agent may still take it, and leg A says if nobody did. |
| Any | none | The call. |

Length: `CallDuration` when sent, else `EndTime − StartTime`; on an answered call it is also the
talk time. The recording (`ResourceURL`) is kept only for an answered call and downloaded into a
private File in the background, as every provider's.

**Live state** (`bonvoice.parse_live`, Call Notification `callType` 0, 0.5 (an agent being
dialled) or 1; 2 is left to the hang-up report):

| Call | Leg | callType 0 / 0.5 | callType 1 |
| --- | --- | --- | --- |
| Click-to-call | A (telecaller) | Ringing | Agent picked (the lead's phone rings) |
| Click-to-call | B (lead) | Agent picked | On call |
| Incoming | any | Ringing (the agent in `DestinationNumber` sees *Incoming call*) | On call |

The first event makes the TBO Call. A later ringing event naming another agent (a start that
named nobody, then the agent dialled; or the next agent in a hunt) moves the call to that agent
(`calls.ring_next_agent`), so the notice follows the phone ringing now. With ring-all, the last
agent dialled sees it.

## 4. Click-to-call (`calls.click_to_call`)

The person needs a **Mobile** in Telephony users; Bonvoice needs the token, caller ID and channel.
We make the eventID (16 hex characters), remember the lead, person and number under it for 6 hours,
and POST the Auto Call body: `destination` the person's mobile (leg A, rung first),
`legBDestination` the lead, both legs from the caller ID and channel, one attempt each, no
`ringStrategy`, no `callBackParams`. The answer gives `can_end: false` (Bonvoice can't hang up a
call): the box says to hang up on the phone. A refusal is in plain words (a refused token: ask an
admin; else Bonvoice's `responseDescription`); the token never appears in a message or the log.

## 5. Missed webhooks

Bonvoice has no list of calls, so only click-to-calls can be looked up, by eventID
(`get-autocall-log`):

- **The call box** (`refresh_call` → `calls.refresh_my_call`), when it can't see the call any
  more, looks its legs up once (at most once every 20 seconds a person) and stores them through
  `receive`.
- **Every 10 minutes** (`calls.reconcile_bonvoice`, hooks), each outgoing call of the last day
  that live events opened and nothing has touched for 5 minutes is looked up the same way.

An incoming call whose Call Hangup never arrives is not recovered.

## 6. What the owner does

1. In TBO Smart Settings → Telephony: **Enable telephony**, provider **Bonvoice**, the outgoing
   number and its channel ID, the API token; each telecaller's **Mobile** under Telephony users.
2. **Regenerate webhook secret**, and send Bonvoice support the address and header it shows, for
   *Call Notification* and *Call Hangup* (JSON).
3. **Test connection** (checks the token without a call).
4. Place one click-to-call and take one incoming call; check that each lands on the lead with its
   recording, and compare its `payload` with §1.2.
5. Set the recording notice (Settings → Telephony) as the greeting of Bonvoice's IVR.
6. Forwarding the incoming number to the main published number is set in Bonvoice, not here.

## 7. Tests (`tbo_smart/tests/test_bonvoice.py`)

Incoming calls (answered, missed with a call back, an agent's missed leg, an agent's answered leg,
an unknown caller's lead, the recording, the live notice, a form-encoded body), the webhook
secret and the provider check, click-to-call (the body and header, refusals without the token, a
person without a mobile, missing settings), the call's legs and live states, a telecaller who
never picked up, a busy lead, the box's look-up and the 10-minute reconcile, and the settings
(Bonvoice's webhook address, no token returned, Test connection), and the first real incoming
call's shape: the token never stored (nor kept by old calls, the patch) and its WAV recording.

## Changelog

- v1.0 (2026-12-02): built from Bonvoice's documentation and support's answers.
- v1.1 (2026-12-04): from the first real incoming call: `AccountID` (our token) is no longer
  stored, and old calls lose it (patch); recordings are saved as the format they are (Bonvoice's
  are WAV).
- v1.2 (2026-12-04): from the first real click-to-calls: the lead's number is whichever isn't a
  telecaller's (Bonvoice sends it in `SourceNumber`), the telecaller's answer on leg A is
  `AgentStatus`; the patch `reread_bonvoice_click_to_calls` reads the click-to-calls stored before
  again (number, result, Event subject). A lead's last call result already set by such a call
  stays as it was.
