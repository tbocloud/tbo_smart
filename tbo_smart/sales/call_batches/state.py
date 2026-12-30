"""One person's calls queue: what to call now, what is due later and what is overdue."""

import frappe
from frappe.utils import add_to_date, get_datetime, getdate, now_datetime

from tbo_smart.lead_pipeline.statuses import NEW_LEAD, STATUS_NAMES
from tbo_smart.sales.call_batches import ACTIVE, ANSWERED, BATCH, HANDED, ITEM, OVERDUE_DAYS
from tbo_smart.sales.duplicates import newer_duplicates

ITEM_FIELDS = (
	"name",
	"lead",
	"priority",
	"priority_reason",
	"is_repeat",
	"outcome",
	"called_at",
	"retry_at",
	"attempts",
	"note",
)


def reached_leads(rows: list) -> set[tuple[str, str]]:
	"""(batch, lead) of the rows whose call was answered."""
	return {(row.batch, row.lead) for row in rows if row.outcome in ANSWERED}


def item_rows(batch_filters: dict, since=None, until=None) -> list[frappe._dict]:
	"""The items of the batches matching `batch_filters` (and dated `since` or later, `until` or
	earlier), each with its batch's name, slot, department, user, status and window, in batch then
	list order."""
	Batch, Item = frappe.qb.DocType(BATCH), frappe.qb.DocType(ITEM)
	query = (
		frappe.qb.from_(Item)
		.join(Batch)
		.on(Batch.name == Item.parent)
		.select(
			*(Item[field] for field in ITEM_FIELDS),
			Batch.name.as_("batch"),
			Batch.slot,
			Batch.department,
			Batch.user,
			Batch.status,
			Batch.batch_date,
			Batch.starts_at,
			Batch.ends_at,
		)
		.orderby(Batch.starts_at)
		.orderby(Item.idx)
	)
	for field, value in batch_filters.items():
		many = isinstance(value, list | tuple | set)
		query = query.where(Batch[field].isin(list(value)) if many else Batch[field] == value)
	if since:
		query = query.where(Batch.batch_date >= getdate(since))
	if until:
		query = query.where(Batch.batch_date <= getdate(until))
	return query.run(as_dict=True)


def stage_counts(leads: list[str]) -> list[dict]:
	"""[{stage, count}] of `leads` (one per call: a lead in two batches counts twice), by the
	stage each is at now, in pipeline order."""
	if not leads:
		return []
	stage_of = dict(
		frappe.get_all(
			"Lead", filters={"name": ("in", list(set(leads)))}, fields=["name", "tbo_stage"], as_list=True
		)
	)
	counts = {}
	for lead in leads:
		stage = stage_of.get(lead) or NEW_LEAD
		counts[stage] = counts.get(stage, 0) + 1
	order = {name: index for index, name in enumerate(STATUS_NAMES)}
	return [
		{"stage": stage, "count": count}
		for stage, count in sorted(counts.items(), key=lambda item: order.get(item[0], len(order)))
	]


class CallQueue:
	"""`pending` are due now, `scheduled` come back later in a running batch, `overdue` belong to a
	batch whose slot is over. Overdue lasts OVERDUE_DAYS days and lists a lead once (its latest
	missed call); a lead that is in the queue again, or was called since, is not listed overdue. A
	call is listed only while its lead is a new lead to call, or was given by hand (see
	`dropped_leads`)."""

	def __init__(self, user: str, now=None):
		self.user, self.now = user, get_datetime(now) if now else now_datetime()
		since = add_to_date(getdate(self.now), days=-OVERDUE_DAYS)
		self.rows = item_rows({"user": user}, since=since)
		self.dropped = self.dropped_leads()
		# a dropped lead's calls already made stay: they still count in the day's size
		self.running = [
			row for row in self.rows if self.is_running(row) and (row.outcome or row.lead not in self.dropped)
		]
		self.pending = self.due_now()
		self.scheduled = self.coming_back()
		queued = {row.lead for row in self.pending + self.scheduled}
		self.overdue = self.missed(queued)

	def missed(self, queued: set) -> list:
		"""The calls of ended slots nobody made, the latest one per lead (a lead missed on five days
		is one call to make, not five)."""
		called = {}
		for row in self.rows:
			if row.outcome:
				called[row.lead] = max(
					getdate(row.batch_date), called.get(row.lead) or getdate(row.batch_date)
				)
		latest = {}
		for row in self.rows:  # by batch start, so the last row of a lead is its latest
			if row.outcome or self.is_running(row) or row.lead in queued or row.lead in self.dropped:
				continue
			if row.lead in called and called[row.lead] >= getdate(row.batch_date):
				continue
			latest[row.lead] = row
		keep = {row.name for row in latest.values()}
		return [row for row in self.rows if row.name in keep]

	def due_now(self) -> list:
		rows = [row for row in self.running if not row.outcome and not self.waits(row)]
		return sorted(rows, key=self.queue_order)

	def coming_back(self) -> list:
		rows = [row for row in self.running if not row.outcome and self.waits(row)]
		return sorted(rows, key=self.retry_order)

	def dropped_leads(self) -> set[str]:
		"""The leads of the calls not made yet that are no longer new leads to call: moved past New
		Lead (by a call, which moves No answer and Busy to Not Responding too, or by anyone from any
		page), or a newer duplicate of another lead (`newer_duplicates`). A lead given by hand is
		listed at the stage it had then, until that stage changes."""
		waiting = list({row.lead for row in self.rows if not row.outcome})
		if not waiting:
			return set()
		moved = frappe.get_all(
			"Lead", filters={"name": ("in", waiting), "tbo_stage": ("!=", NEW_LEAD)}, pluck="name"
		)
		return (set(moved) - self.still_handed(moved)) | newer_duplicates(waiting)

	def still_handed(self, leads: list[str]) -> set[str]:
		"""The leads of `leads` given to the person by hand whose stage is the one they had then."""
		moved = set(leads)
		handed = {}
		for row in self.rows:  # by batch start, so the last time it was given counts
			if row.priority == HANDED and not row.outcome and row.lead in moved:
				handed[row.lead] = get_datetime(row.starts_at)
		if not handed:
			return set()
		changes = frappe.get_all(
			"TBO Stage Change",
			filters={
				"parenttype": "Lead",
				"parent": ("in", list(handed)),
				"changed_on": (">", min(handed.values())),
			},
			fields=["parent", "changed_on"],
		)
		return set(handed) - {
			change.parent for change in changes if get_datetime(change.changed_on) > handed[change.parent]
		}

	@staticmethod
	def queue_order(row) -> tuple:
		# what a manager gave by hand is called first
		rank = 0 if row.priority == HANDED else row.priority or 9
		return (rank, get_datetime(row.retry_at or row.starts_at))

	@staticmethod
	def retry_order(row):
		return get_datetime(row.retry_at)

	def is_running(self, row) -> bool:
		return row.status == ACTIVE and get_datetime(row.ends_at) > self.now

	def waits(self, row) -> bool:
		return bool(row.retry_at) and get_datetime(row.retry_at) > self.now

	@property
	def running_batches(self) -> list[str]:
		return list(dict.fromkeys(row.batch for row in self.running))

	def today(self, repeats: bool = False) -> list[frappe._dict]:
		"""The day's own calls; with `repeats` its retries, call backs and called-back items too,
		which `totals` needs to see a lead reached on a later call."""
		today = getdate(self.now)
		return [
			row for row in self.rows if getdate(row.batch_date) == today and (repeats or not row.is_repeat)
		]

	def totals(self, rows: list) -> dict:
		"""{size, called, connected, stages} of the non-retry rows; a lead is connected when any call
		of it in the batch was answered (a retry, a call back, or the customer calling back).
		`stages` is where the called leads stand now: [{stage, count}] in pipeline order."""
		own = [row for row in rows if not row.is_repeat]
		reached = reached_leads(rows)
		called = [row for row in own if row.outcome]
		return {
			"size": len(own),
			"called": len(called),
			"connected": sum(1 for row in own if (row.batch, row.lead) in reached),
			"stages": stage_counts([row.lead for row in called]),
		}
