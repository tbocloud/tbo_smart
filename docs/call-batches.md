# Daily call batches

**Status:** built 2026-10-30. Salespeople used to see all their leads at once and cherry-picked.
Now each person is handed a **batch** per time slot and must call it within the slot. The hub's
**Today's calls** tab (tbocloud/helpdesk) shows it through `docs/hub-leads-api.md` §2.13.

## 1. Rules, per TBO Lead Department

Set on the department (hub: Settings, CRM, Lead departments):

| Field | Default | Meaning |
| --- | --- | --- |
| `call_batches_enabled` | off | Hand out batches. Off until the owner switches a department on. |
| `call_slots` | Morning 10:00-13:00 (40), Afternoon 14:00-16:00 (30), Evening 16:00-18:00 (30) | Rows of label, start, end, size. Blank table: these three (100 a day, the daily cap). No overlaps. |
| `daily_call_cap` | 100 | Leads handed to one person in a day, retries not counted. A member's own `daily_call_cap` (Members table) replaces it. |
| `pull_unassigned` | on | When the batch has room, pull the department's unassigned open leads. |
| `overdue_block_limit` | 10 | Overdue calls above this block the next batch and, at slot end, tell the heads. |
| `auto_assign` | on | At `auto_assign_at`, top up the planned members nobody handed leads to by hand today (§14). |
| `auto_assign_at` | 11:00 | The time of the auto-assign (site time); blank reads as 11:00. |
| `auto_assign_skip_sunday` | on | No auto-assign on Sundays. |
| `auto_assign_skip_saturdays` | 2nd | Saturdays of the month without auto-assign: None, 2nd, 2nd and 4th or All. |
| `campaign_industry/state/district/product` | blank | Narrow new leads (priority 3-5, not follow-ups) to this industry, state, district or product (`lead-departments.md` §10; the product must be one of the department's active products). A column Lead does not have yet (`tbo_district` arrives with lead categories) is skipped. |

## 2. Doctypes

- **TBO Call Batch**: `user`, `department`, `batch_date`, `slot`, `starts_at`, `ends_at`, `status`
  (Active / Closed), `items`.
- **TBO Call Batch Item**: `lead`, `priority` (1-5), `priority_reason`, `outcome`, `called_at`,
  `retry_at`, `attempts`, `note`, `is_repeat` (a retry or call back row of a lead already in the
  batch; it does not count towards the batch size).
- **TBO Call Slot**: the department's `call_slots` rows.
- Lead fields (made on install and migrate, `sales/call_batches/setup.py`): `tbo_callback_at`
  (the agreed call-back time) and `tbo_wrong_number`.

## 3. Filling a batch (`sales/call_batches/fill.py`)

**Only new leads nobody has called** (TASK-2026-01848): leads of the department at **New Lead**,
never called, with a phone, that are not a newer duplicate of another lead. In order, up to the
slot size and what is left of the day's cap:

1. The person's own (never called: no call Event), hot first, then the newest. Reason *Never
   called*, priority 3.
2. If `pull_unassigned`: unassigned ones of the department (`tbo_last_call_on` empty), hot then
   newest. They are given to the person (owner and a ToDo assignment). The rows are read
   `FOR UPDATE SKIP LOCKED`, so two people being handed batches at once never get the same lead.
   Reason *New lead for you*, priority 5.

Follow-ups due, yesterday's Not answered and Busy, and leads gone quiet are no longer handed out
(they were steps 1, 2 and 4, priorities 1, 2 and 4, which items made before still carry): they
are worked from the hub's Follow-up list and the lead pages.

**Duplicates** (`duplicates.newer_duplicates`): a lead with a number (the last 10 digits, on any
of its number rows whatever their status) that a lead created before it has too is a copy of that
older lead, made before one lead per number (`lead-numbers.md`). Only the oldest is handed out, so
the client is called once; the older lead counts whatever its stage or department. A shared
number (TBO Smart Settings) does not make a duplicate. Merging the leads (`hub-leads-api.md` §2.26)
ends it.

The ToDo assignment a pulled or handed-out lead gets (§12) has **no date**. Frappe dates an
assignment today by default, and the follow-ups step batches had then read any dated open ToDo as
a follow-up due: every handed lead would have jumped all later batches from the next day on,
ahead of the campaign filter. The patch `undated_lead_assignments` cleared the date on the open assignments made before
("Pulled into your daily calls", "Assigned to you on Assign leads"); real follow-ups keep theirs.
Passing no date to the assignment is not enough (the ToDo's `date` defaults to Today on insert), so
`assign_undated` (`call_batches/__init__.py`) clears it right after; the patch runs again for the
ToDos dated before that fix.

Both steps follow the campaign filter (the department's campaign, a limit that
always wins, then the person's focus, §10). A lead is never in two active
batches and never twice on one day. A lead owned by the person but outside any department is not
batched.

`build_batch` first locks the person (their User row, `lock_batches`) and gives up when another
request made one of their batches for the day after this one started reading: a double tap on
Next batch, or the clock's tick at the same moment, could otherwise make two batches with the
same leads. Next batch then says "A batch was just handed out to you. Refresh to see it."

## 4. The clock (`sales/call_batches/clock.py`)

`run_call_batch_clock` runs every 5 minutes. It closes active batches whose slot is over (their
unfinished items become **overdue**) and, when a department's overdue count for a person is above
`overdue_block_limit`, notifies the heads. Then for every slot that is running it creates the batch
of every member who has none for that slot yet (one per person, slot and day, so a missed tick only
makes it late; a batch made after the slot began is not shortened). People are skipped on a
holiday (their Employee's holiday list), on approved leave (HRMS Leave Application, whole days) and
on weekly offs. Without an Employee record or holiday list only Sundays are off.

## 5. Outcomes (`outcomes.py`)

`record_call_outcome` logs the call exactly as `log_call` does (`log_manual_call`: a TBO Call and
its Event) and sets the item's outcome, which removes it from the queue:

| Outcome | Logged as | Then |
| --- | --- | --- |
| Connected | Connected | Due follow-ups of the lead close. A `callback_at` sets the next follow-up. The hub asks for a note and stage. |
| Not answered / Busy | No answer / Busy | One more try 2 hours later in the same batch, if the batch is still running then. It is listed only while the lead is still at New Lead (below): No answer and Busy move it to Not Responding, so with the lead pipeline on it is not. The lead is not handed out again on a later day. |
| Call back | Connected | `callback_at` (required) becomes `tbo_callback_at` and a follow-up ToDo (unless a person's follow-up is already due that day; the AI's do not count); inside this batch an item comes back at that time, listed only while the lead is at New Lead (a call back moves it to Follow-up Required). |
| Not interested | Connected | Due follow-ups close. The lead becomes Not Interested (lost reason "Not interested"). |
| Wrong number | No answer | `tbo_wrong_number` is set, a note added and the lead becomes Wrong Number. |

A call logged on the lead by any other route (MyOperator, the Log call dialog, the app, the
customer calling back) counts too: `sync_calls` gives the person's open items (a retry or a call
back included) the outcome of their next later call (Answered: Connected; Missed or Voicemail: Not
answered). An incoming call counts only when it was answered. When the lead's last call of the day
was Not answered or Busy and nothing of it is left to call (no retry, e.g. the slot ended first),
a later answered call that day adds a "Called back" item with Connected. A move by hand to a stage that means they spoke (Contacted, Follow-up Required, Positive /
Interested, Meeting Scheduled, Not Interested, Small Business: `REACHED_STAGES`), by the person
after the call, counts as an answered call the same way, for example Not answered in the batch and
then Move stage to Contacted on the lead page, or a new lead phoned from the person's own phone and
moved to Small Business (only a conversation tells a lead is too small for TBO). A move by hand to
Not Responding or Wrong Number counts as a **Not answered** or **Wrong number** call
(`UNREACHED_STAGES`): called, not contacted. The
stage move a logged call makes itself (within 2 minutes, `SAME_CONTACT`; an answered call, for a
stage that means they spoke) is that call's, so it is counted once. A stage move is not a call: the
item counts it Connected (Not answered or Wrong number for those stages), but the lead's last call result and time are left as they were
(`apply(..., call=False)`), so a lead nobody phoned does not read as called. It runs whenever the
queue is read or a batch asked for.

**Only new leads are listed** (and those given by hand, §12). A call not made yet is listed (due now, coming back, overdue) only
while its lead is at **New Lead** and is not a newer duplicate (§3) (`CallQueue.dropped_leads`).
A lead moved on by a call (No answer and Busy: Not Responding, a call back: Follow-up Required,
Connected: Contacted) or by anyone from any page (On Hold, a meeting, …) leaves Today's calls, and
so does a duplicate handed out before this rule. The call still counts in the day's size.

**Counts** (Today's calls and the report): `size` and `called` are the batch's own items (retries,
call backs and called-back items are not counted again); a lead is `connected` when **any** call of
it in the batch was answered, so Not answered followed by a Connected retry, call back or the
customer calling back counts connected (`state.reached_leads`). The same goes for the day's total on Today's calls (*Today: 99 of 100 called, 50 contacted*): it is counted over the day's items with their retries and call backs (`CallQueue.today(repeats=True)`), as the report is. `counts` and `today` on Today's calls also bring `stages`: where the called
leads stand now, `[{stage, count}]` in pipeline order (`state.stage_counts`). `slots` is the
day by slot (`reads.slot_totals`): `[{slot, department, planned, handed, called, connected,
stages}]` in slot order, a slot's later batches (*Morning +2*) counted with it, `planned` the
calls the person's plan hands them in it (`plans.slot_size`; what was handed when the slot was
renamed since). The slots of the person's plans (departments where they have one) not handed
out yet are listed too, with nothing handed (*Afternoon: 0 of 50*), but not on their day off; so
the card can say *Morning: 36 of 50 called · 20 Contacted, 8 Not Responding,
5 Small Business, 3 Wrong Number*.

## 6. Reading and the next batch

`get_my_calls`: the running batches' counts, the pending, scheduled and overdue calls with a lead
summary, time left and whether the next batch is allowed. Every call also carries the lead's
`product`, its `intro_line` and `calling_for` (the product, else the department): "Calling for: PhoebiX". Overdue calls stay for 7 days and are
never removed; a lead is listed overdue once (its latest missed call), and not at all while it is
back in a running batch or once it was called on that day or later. The overdue count and the
`overdue_block_limit` count leads, not missed days.

`get_next_batch` hands out another batch of the current slot (labelled `<slot> +2`, ...) or, between
slots, the next slot early, only when: no call is pending (retries and call backs that are not yet
due do not count), overdue calls are within the limit, the day's cap is not reached, it is a working
day, a slot is open and there is a lead to call. Otherwise it returns `{created: false, reason}`.

`get_call_batches_report(date)`: per person and batch, size, called, connected (answered), overdue.
Overdue follows the queue's rule for that day (`reads.missed_rows`): a lead once per person (on its
latest missed row), and not at all when it was called that day or is still waiting in a running
batch, so a missed retry of a lead already reached is not overdue.
Sales Managers, System Managers and department heads (their departments).

## 10. Calling for: the BD's switch (`sales/call_batches/focus.py`)

A salesperson in more than one department, or in one with products (GrowthX: PhoebiX, BillaX),
chooses what they are calling for: a department, optionally one of its products and one
district. It is kept per person in a **TBO BD Focus** (named by the user: one row each).

- **Who may pick what:** only departments they are a member of that have call batches on, and
  that department's *active* products. A department's `campaign_product` / `campaign_district`
  (a manager's limit) is the only choice and always wins over the person's. Districts offered
  are those of the leads they could be handed.
- **What it changes:** the clock opens each slot's batch only for the focus department (no
  focus: every department, as before); new leads in a batch (steps 3 to 5, never follow-ups or
  retries) follow the focus product and district. Calls already handed out stay on the list until
  done.
- **Switching** (`set_calling_focus`) saves the choice and starts the next batch for it when the
  rules allow (nothing pending, overdue within the limit, under the daily cap, a slot open).
  When they do not, the answer says so in plain words and the next batch follows the switch.
- A choice that no longer holds (batches switched off, the person left the department, the
  product switched off) is ignored, part by part.

### Staff how to use (BDs)

1. Open **Leads**. You land on **Today's calls**: only your own calls, nobody else's.
2. At the top, **Calling for** shows what you call now (for example *Hotels (StayVeX)*). Tap it to
   switch to another department or product, and pick a district if you want. Tap **Start calling**.
3. Tap **Call** on a lead. When you come back, a sheet asks **how did it go?** Tap one big button:
   Connected, Not answered, Busy, Call back, Not interested, Wrong number.
4. If you forget, a banner says *You have N calls without a result*. Tap it to finish them one by
   one. If you did not really call, choose *I didn't call*.

Manager hint: turn on **daily call batches** for a department (Settings, CRM, Lead departments)
so its members can call from Today's calls and see it in the switch.

## 11. Call plans: assign leads per person (`sales/call_batches/plans.py`)

The department's slots hand every member the same number. A manager or a department head can
instead plan each member (hub: Leads, **Assign leads**): the **product** they are handed and the
**calls per slot** (for example PhoebiX, Morning 40, Afternoon 30, Evening 30). It is kept on the member's row
(`call_product`, `slot_sizes`: `{"Morning": 40, "Afternoon": 30, "Evening": 30}`).

- **The batches:** the clock and the next batch use the member's number for the slot (a slot
  left out uses its size; 0 hands out nothing in it). The day's cap is at least the plan's total.
- **The product:** new leads (steps 3 to 5) are only the plan's product. The department's
  campaign product still wins (a plan cannot name another one). The person's focus offers only
  the plan's product in that department, and the clock opens the department's batches for a
  planned member even when they focus on another department.
- **Who:** Sales Managers and System Managers for every department with batches on, heads for
  theirs. Only members can be planned. `save_call_plan` saves the department as the planner
  without needing write access to it.
- **Viewers:** a department's **Viewers** (a table next to Heads) open Assign leads for it
  read-only: `get_call_plans` lists it with `can_edit: false` and `get_department_leads` answers
  them, but saving a plan, assigning and unassigning refuse (PermissionError). A Sales Manager
  listed as a viewer only watches that department (a head listed in both still plans it).
  `plans.department_access` decides; the batches report (§6) also covers the departments a person
  views. `active_departments_for` gives `is_viewer`, so the hub shows them the page.
- **A member's Today's calls:** `get_member_calls(user)` (`reads.get_member_calls`) gives the
  planners and viewers of a department `user` is a member of that person's queue as
  `get_my_calls` builds it (`queue_view`, synced first), with nothing to act on (`can_call`
  false, no next batch, no focus choices), plus `member` and `called`: the day's calls made,
  newest first, with their outcome, time and note. Anyone else gets PermissionError.
- **A member's past days:** `get_member_call_history(user, department, from_date, to_date,
  with_calls)` gives the same planners and viewers, per day (newest first, at most
  `MAX_HISTORY_DAYS` = 92 days), the leads handed to the person in that department, how many they
  called and how many answered, counted by the day handed out as the batches report counts them
  (§6), and the totals. `with_calls` adds each lead handed out, called or not, and the retries made,
  with the outcome, time and note. A lead taken back before it was called is not there: taking it
  back deletes the call (`handout.drop_from_batches`, §12).
- **When:** from the next slot or the next batch asked for; batches already handed out stay.
  Clearing a plan hands the department's sizes again.
- **Not enough leads:** a batch takes what there is (the person's own leads first, then
  unassigned ones of the product). `get_call_plans` counts the unassigned open leads per product
  so the planner sees it before saving.
- **By industry:** a department without products (TBO) plans by **industry** instead: the
  member's `call_industry` (an Industry Type; blank: any). New leads (steps 3 to 5) are only
  that industry (`fill.campaign_of`: the department's campaign industry still wins), hand-out by
  number (`assign_leads` with `industry`) and the auto-assign (§14) take that industry's
  unassigned leads, and `department_leads` filters and counts by industry. `get_call_plans`
  gives each member `industry` and the department `industries` (those its open leads are in)
  and `unassigned_industries` (unassigned open leads with a phone, per industry).
- **By district:** any plan may also call for one **district**: the member's `call_district`
  (any text, as leads carry `tbo_district`; blank: any). New leads (steps 3 to 5) are only that
  district (`fill.campaign_of`: the department's campaign district still wins, and `save_call_plan`
  refuses another one), the person's *Calling for* offers only that district (`focus.option_of`
  `locked_district`), hand-out by number (`assign_leads` with `district`) and the auto-assign (§14)
  take that district's unassigned leads, and `department_leads` filters by district (`-` for
  none), counts per district and gives each row its `district`. `get_call_plans` gives each member
  `district`, the department `campaign_district`, `districts` (those its open leads are in, by
  name) and `unassigned_districts` (`{district: {products: {product: leads}, industries:
  {industry: leads}}}`, unassigned open leads with a phone; `plans.department_districts`).
  Districts that differ only in case or spacing are one district. Saving a department's members in
  Settings keeps each member's whole plan (product, industry, district, sizes, slot districts).
- **Each slot by district:** a plan can instead split each slot into districts, for example
  Morning: Ernakulam 50; Afternoon: Idukki 20 + Mixed 10. It is the member's `slot_districts`
  (`{"Morning": [{"district": "Ernakulam", "calls": 50}], "Afternoon": [{"district": "Idukki",
  "calls": 20}, {"district": "", "calls": 10}]}`; a blank district is **Mixed**, any district).
  `save_call_plan` takes it as `slot_districts`: each slot of the department's own, each district
  once a slot (Mixed too; case and spacing ignored), only the campaign district when the department
  has one, 0 to 500 calls a slot in all, rows of 0 dropped. `slot_sizes` then holds each slot's
  total (the cap, `plan_total` and older readers keep working) and `call_district` is cleared: the
  rows decide. A slot left out keeps its size and the plan's district.
  - **The batches** (`fill.fill_items`, from the clock and the next batch): the slot's shares in
    order, named districts first and Mixed last (so Mixed never takes what a named district
    waits for); each share takes up to its calls of its district, the person's own leads first,
    then unassigned ones, until the slot's room is used. Mixed takes any district, or the one the
    request or the person's *Calling for* narrows to. The campaign district still wins. A lead is
    never in two shares.
  - **The auto-assign** (§14) tops up district by district (`plans.day_shares`: the day's calls
    per district over every slot), then Mixed.
  - **Calling for** locks a district only for a plan with one `call_district`; with a split the
    named rows decide and the person may narrow Mixed.
  - `get_call_plans` gives each member `slot_districts` for every slot: a slot not split is one
    share (the plan's district, or Mixed) of its size, so the hub draws every plan the same way.
    No patch: a plan saved before reads as that one share.

## 12. Handing leads by hand (`sales/call_batches/handout.py`)

On the same page a planner sees each member's open leads (and how many: `leads` in
`get_call_plans`) and the department's unassigned ones, by product, and moves them:

- **Assign:** picked leads go to a member (a lead someone else owned moves), or the next N
  unassigned open leads with a phone, of one product if chosen, hot first, then newest. Those rows
  are read `FOR UPDATE SKIP LOCKED`, as the batches pull them, so both never take the same lead.
- **Unassign:** picked leads go back to the department's unassigned pool, where the batches
  (`pull_unassigned`) or a planner hand them out again.
- **What moves with the lead:** the owner, the ToDo assignment (the previous owner's open one
  closes, the new owner gets one), and the previous owner's calls of it that were never made
  (waiting in a running batch, or overdue from an ended one). Calls already made stay.
- **Today's calls** (`queue_handed`): the leads given are in the person's queue at once, first,
  with the reason *Assigned to you* (priority 6), at whatever open stage they are, so a Contacted
  or Interested lead is called too. They get a batch of their own, slot *Assigned* (then
  *Assigned +2*), that runs to the end of the day's last slot, or of the day when that is over.
  Like any call, one not made becomes overdue. They count towards the day's limit, so the later
  slots hand out fewer. A given lead leaves the queue when it is called, taken back, or its stage
  changes after it was given (`CallQueue.still_handed`). Not queued: no phone, On Hold or closed,
  a newer duplicate, already waiting there. `assign_leads` answers how many were `queued`. The
  automatic hand-out (§14) does not do this: its leads come with the slots.
- **Product:** the hub sets a lead's product with `bulk_set_lead_category` (`values.product`),
  which a head may already do for their department.
- **Who:** the planners (§11). At most 500 leads a call. Only leads of the department, and only to
  its members.

## 14. The daily auto-assign (`sales/call_batches/auto_assign.py`)

Managers hand leads out by hand on Assign leads (§12). Whoever they did not reach by the
department's time gets leads automatically.

- **When:** `run_auto_assign`, every 5 minutes with the clock (hooks). A department with
  `auto_assign` on runs once a day, on the first run at or after `auto_assign_at`, unless the day
  is a Sunday (`auto_assign_skip_sunday`) or a skipped Saturday (`auto_assign_skip_saturdays`; the
  2nd Saturday is the 8th to the 14th). `auto_assigned_on` records the day before it starts, so a
  failure is logged (Error Log "Auto-assign failed for …") and not retried every 5 minutes.
- **Who:** each enabled member with a call plan of more than 0 calls (§11) who is at work (`is_off_today`:
  not on approved leave or a holiday of their list) and was not handed a lead of the department
  by hand today (a ToDo "Assigned to you on Assign leads" created today).
- **How many:** their plan's calls for the day minus the open leads of the plan's product,
  industry and district they own, with a phone, never called (`tbo_last_call_on` empty). Nothing
  when that is 0 or less. A plan split by district (§11) counts each named district's calls
  against their uncalled leads there, then Mixed against the rest of their uncalled leads (those
  no named district used): `auto_assign.missing` gives `[(district, short)]`.
- **Which leads:** the next unassigned ones of the plan's product, industry and district (each
  district short, then any district for Mixed), as Assign leads picks them
  (`handout.next_unassigned`: hot, then newest, rows locked). Handed with `handout.hand` and the
  note "Assigned to you automatically: nobody handed you leads by the set time".
- **Settings:** with the other call rules (`settings.py`, the hub's Lead departments dialog); the
  Assign leads page shows them (`get_call_plans` → `auto_assign`).

## 7. Files

`tbo_smart/sales/call_batches/` (`__init__` rules, `fill`, `outcomes`, `state`, `next_batch`,
`reads`, `clock`, `settings`, `setup`, `focus`, `plans`, `handout`, `auto_assign`); doctypes under `tbo_smart/tbo_smart/doctype/tbo_call_*` and `tbo_bd_focus`;
endpoints in `api/hub_leads.py`; tests `tests/test_call_batches.py`, `test_bd_focus.py` and `test_call_plans.py`, helpers in `test_utils.py`.

## 8. Decisions

- Batches are off until a department switches them on, so deploying changes nothing by itself.
- The follow-up field in use is the lead's open ToDo (`next_follow_ups`); call-back time-of-day is
  kept in `tbo_callback_at` because a ToDo only has a date.
- The department's campaign is a limit, not a default: a request or a person's focus only fills
  what it leaves open (before, a request replaced it).
- Closing due follow-ups on a conversation keeps yesterday's finished work from coming back.
- Today's calls is for new leads and those a manager gives by hand (§12), nothing else
  (TASK-2026-01848, the owner's call; by hand added 2026-12-29): follow-ups, retries and
  quiet leads are followed up from the Follow-up list, so a batch is first calls. A duplicate is
  left out rather than refused: it was made before one lead per number, and the oldest lead keeps
  the client's history.

Every outcome also sets the lead's last call result and may move its stage
(`lead-pipeline.md` §2.3), through `apply_call_outcome`.

## 13. A lead with more than one number (`lead-numbers.md`)

An item shows the lead's main number (`summary.phone`) and its other usable numbers
(`summary.other_numbers`). `record_call_outcome` takes the `number` that was called; a Wrong number
marks that number, and only when none is usable the lead gets the `tbo_wrong_number` flag and the
Wrong Number stage.
