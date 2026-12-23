"""Customer visits from the app: check in at a lead's or customer's place with the location and a
photo, check out with the outcome. Managers see where their team's visits happened that day.

Times are the server's. The photo is private (attached to the visit). The phone's location
is what the phone reports; an Android mock-location flag is kept on the visit. Checking
out logs a meeting on a lead (crm.log_activity), so the visit shows on its timeline and
the next follow-up becomes a task. Visits still open at midnight close themselves
(close_forgotten_visits).
"""

import base64
import binascii

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, getdate, now_datetime, time_diff_in_seconds
from hrms.hr.utils import get_distance_between_coordinates

from tbo_smart.api.mobile.capabilities import get_capabilities, require, scope_users
from tbo_smart.api.mobile.manager import approver_companies
from tbo_smart.api.mobile.utils import page_envelope, page_window
from tbo_smart.checkin.place import clean_device_place

VISIT = "TBO Customer Visit"
PARTY_TYPES = ("Lead", "Customer")
PURPOSES = ("Demo", "Follow-up", "Collection", "Support", "Other")
OUTCOMES = ("Interested", "Needs a quote", "Call back later", "Not interested", "Other")
PHOTO_TYPES = {"jpg": "jpg", "jpeg": "jpg", "png": "png", "heic": "heic", "webp": "webp"}
PHOTO_MAX_BYTES = 8 * 1024 * 1024
SEARCH_LIMIT = 20
LIST_FIELDS = [
	"name",
	"employee_name",
	"user",
	"party_type",
	"party",
	"party_name",
	"purpose",
	"status",
	"check_in_time",
	"check_in_latitude",
	"check_in_longitude",
	"check_in_place",
	"distance_from_party",
	"mocked_location",
	"check_out_time",
	"check_out_latitude",
	"check_out_longitude",
	"check_out_place",
	"duration_minutes",
	"outcome",
	"notes",
	"next_follow_up",
]


@frappe.whitelist()
def search_parties(query: str) -> list[dict]:
	"""Leads and customers I may read whose name matches."""
	require("visits", _("Customer visits are for sales staff."))
	query = (query or "").strip()
	if len(query) < 2:
		return []
	like = f"%{query}%"
	leads = frappe.get_list(
		"Lead",
		or_filters={"lead_name": ("like", like), "company_name": ("like", like)},
		filters={"status": ("not in", ["Converted", "Do Not Contact"])},
		fields=["name", "lead_name", "company_name", "city"],
		limit_page_length=SEARCH_LIMIT,
		order_by="modified desc",
	)
	customers = frappe.get_list(
		"Customer",
		filters={"customer_name": ("like", like), "disabled": 0},
		fields=["name", "customer_name"],
		limit_page_length=SEARCH_LIMIT,
		order_by="modified desc",
	)
	return [
		{
			"party_type": "Lead",
			"party": row.name,
			"name": row.company_name or row.lead_name,
			"detail": " · ".join(
				part for part in (row.lead_name if row.company_name else None, row.city) if part
			),
		}
		for row in leads
	] + [
		{"party_type": "Customer", "party": row.name, "name": row.customer_name, "detail": None}
		for row in customers
	]


@frappe.whitelist()
def get_active_visit() -> dict | None:
	"""My visit still in progress, if any."""
	require("visits", _("Customer visits are for sales staff."))
	name = frappe.db.get_value(VISIT, {"user": frappe.session.user, "status": "In Progress"}, "name")
	return serialize(frappe.get_doc(VISIT, name)) if name else None


@frappe.whitelist(methods=["POST"])
def check_in_visit(
	party_type: str,
	party: str,
	purpose: str,
	photo_filename: str,
	photo_base64: str,
	latitude: float | None = None,
	longitude: float | None = None,
	accuracy: float | None = None,
	place_name: str | None = None,
	mocked: bool = False,
) -> dict:
	"""Start a visit now, at the phone's location, with a photo taken there (required)."""
	require("visits", _("Customer visits are for sales staff."))
	if party_type not in PARTY_TYPES:
		frappe.throw(_("Pick a lead or a customer."))
	if purpose not in PURPOSES:
		frappe.throw(_("Pick the purpose of the visit."))
	if latitude in (None, "") or longitude in (None, ""):
		frappe.throw(_("Your location is needed to check in. Turn on location for TBO Smart."))
	frappe.has_permission(party_type, "read", party, throw=True)
	if frappe.db.exists(VISIT, {"user": frappe.session.user, "status": "In Progress"}):
		frappe.throw(_("Check out of your current visit first."))
	content, extension = read_photo(photo_filename, photo_base64)

	employee = (
		frappe.db.get_value(
			"Employee",
			{"user_id": frappe.session.user, "status": "Active"},
			["name", "employee_name", "company"],
			as_dict=True,
		)
		or frappe._dict()
	)
	visit = frappe.get_doc(
		{
			"doctype": VISIT,
			"employee": employee.name,
			"employee_name": employee.employee_name or frappe.utils.get_fullname(frappe.session.user),
			"user": frappe.session.user,
			"company": employee.company or frappe.defaults.get_user_default("company"),
			"party_type": party_type,
			"party": party,
			"party_name": party_name(party_type, party),
			"purpose": purpose,
			"status": "In Progress",
			"check_in_time": now_datetime(),
			"check_in_latitude": flt(latitude),
			"check_in_longitude": flt(longitude),
			"check_in_accuracy": flt(accuracy) if accuracy is not None else None,
			"check_in_place": clean_device_place(place_name),
			"distance_from_party": distance_from_party(party_type, party, latitude, longitude),
			"mocked_location": 1 if cint(mocked) else 0,
		}
	)
	visit.insert(ignore_permissions=True)
	file = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": f"visit-{visit.name}-{frappe.generate_hash(length=6)}.{extension}",
			"content": content,
			"is_private": 1,
			"attached_to_doctype": VISIT,
			"attached_to_name": visit.name,
			"attached_to_field": "check_in_photo",
		}
	)
	file.save(ignore_permissions=True)
	visit.db_set("check_in_photo", file.file_url)
	return serialize(visit)


@frappe.whitelist(methods=["POST"])
def check_out_visit(
	name: str,
	outcome: str,
	notes: str | None = None,
	next_follow_up: str | None = None,
	latitude: float | None = None,
	longitude: float | None = None,
	accuracy: float | None = None,
	place_name: str | None = None,
) -> dict:
	"""End my visit now: where, how it went, and when to follow up."""
	require("visits", _("Customer visits are for sales staff."))
	if outcome not in OUTCOMES:
		frappe.throw(_("Pick how the visit went."))
	if next_follow_up and getdate(next_follow_up) < getdate():
		frappe.throw(_("The next follow-up can't be in the past."))
	visit = own_visit(name)
	if visit.status != "In Progress":
		frappe.throw(_("This visit is already closed."))
	now = now_datetime()
	# a check-out without a location (GPS off) is allowed; Float columns can't be NULL, so
	# 0 stands for "none" and serialize() sends null for a 0,0 point
	visit.db_set(
		{
			"status": "Completed",
			"check_out_time": now,
			"check_out_latitude": flt(latitude),
			"check_out_longitude": flt(longitude),
			"check_out_accuracy": flt(accuracy),
			"check_out_place": clean_device_place(place_name),
			"duration_minutes": max(round(time_diff_in_seconds(now, visit.check_in_time) / 60), 0),
			"outcome": outcome,
			"notes": (notes or "").strip() or None,
			"next_follow_up": getdate(next_follow_up) if next_follow_up else None,
		}
	)
	log_on_party(visit)
	return serialize(visit)


@frappe.whitelist()
def get_my_visits(page: int = 1, page_length: int = 20) -> dict:
	"""My visits, newest first."""
	require("visits", _("Customer visits are for sales staff."))
	start, length = page_window(page, page_length)
	rows = frappe.get_all(
		VISIT,
		filters={"user": frappe.session.user},
		fields=LIST_FIELDS,
		order_by="check_in_time desc",
		start=start,
		page_length=length + 1,
	)
	return page_envelope([serialize(row) for row in rows], page, page_length)


@frappe.whitelist()
def get_team_visits(date: str | None = None) -> list[dict]:
	"""Visits of the people I lead on one day (default today), for the map: sales managers see
	their team (or everyone, with all-sales scope) of the companies they work in."""
	capabilities = require("visits_team", _("Only sales managers see their team's visits."))
	day = getdate(date)
	filters = {"check_in_time": ("between", [f"{day} 00:00:00", f"{day} 23:59:59"])}
	scope = "team" if capabilities.crm_scope == "team" else "all"
	users = scope_users(scope)
	if users is not None:
		filters["user"] = ("in", users or [""])
	companies = approver_companies()
	if companies is not None:
		filters["company"] = ("in", list(companies) or [""])
	rows = frappe.get_all(VISIT, filters=filters, fields=LIST_FIELDS, order_by="check_in_time asc")
	return [serialize(row) for row in rows]


@frappe.whitelist()
def get_visit(name: str) -> dict:
	"""One visit, with its photo: mine, or one a manager may see."""
	require("visits", _("Customer visits are for sales staff."))
	visit = readable_visit(name)
	row = serialize(visit)
	row["photo"] = visit.check_in_photo or None
	return row


def own_visit(name: str):
	if not frappe.db.exists(VISIT, {"name": name, "user": frappe.session.user}):
		frappe.throw(_("Visit {0} not found.").format(name), frappe.DoesNotExistError)
	return frappe.get_doc(VISIT, name)


def readable_visit(name: str):
	if not frappe.db.exists(VISIT, name):
		frappe.throw(_("Visit {0} not found.").format(name), frappe.DoesNotExistError)
	visit = frappe.get_doc(VISIT, name)
	if visit.user == frappe.session.user:
		return visit
	capabilities = get_capabilities()
	if capabilities.get("visits_team"):
		users = scope_users("team" if capabilities.crm_scope == "team" else "all")
		companies = approver_companies()
		if (users is None or visit.user in users) and (companies is None or visit.company in companies):
			return visit
	frappe.throw(_("Visit {0} not found.").format(name), frappe.DoesNotExistError)


def read_photo(filename: str, content_base64: str) -> tuple[bytes, str]:
	extension = (filename or "").rsplit(".", 1)[-1].lower()
	if extension not in PHOTO_TYPES:
		frappe.throw(_("Take a photo at the customer's place to check in."))
	try:
		content = base64.b64decode(content_base64 or "", validate=True)
	except (binascii.Error, ValueError):
		frappe.throw(_("The photo couldn't be read. Take it again."))
	if not content:
		frappe.throw(_("Take a photo at the customer's place to check in."))
	if len(content) > PHOTO_MAX_BYTES:
		frappe.throw(_("The photo is too large."))
	return content, PHOTO_TYPES[extension]


def party_name(party_type: str, party: str) -> str:
	if party_type == "Lead":
		lead = frappe.db.get_value("Lead", party, ["company_name", "lead_name"], as_dict=True) or {}
		return lead.get("company_name") or lead.get("lead_name") or party
	return frappe.db.get_value("Customer", party, "customer_name") or party


def distance_from_party(party_type: str, party: str, latitude, longitude) -> float | None:
	"""Metres from the lead's saved location (Lead tbo_latitude / tbo_longitude), when it has one."""
	if party_type != "Lead" or not frappe.get_meta("Lead").has_field("tbo_latitude"):
		return None
	saved = frappe.db.get_value("Lead", party, ["tbo_latitude", "tbo_longitude"], as_dict=True)
	if not saved or not flt(saved.tbo_latitude) or not flt(saved.tbo_longitude):
		return None
	return round(
		get_distance_between_coordinates(
			flt(saved.tbo_latitude), flt(saved.tbo_longitude), flt(latitude), flt(longitude)
		)
	)


def log_on_party(visit) -> None:
	"""The visit on the lead's timeline (a meeting) and the next follow-up as my task; a note on a
	customer. Never blocks the check-out."""
	text = _("Visit ({0}) · {1}{2}").format(
		visit.purpose,
		visit.outcome,
		f" — {visit.notes}" if visit.notes else "",
	)
	try:
		if visit.party_type == "Lead":
			from tbo_smart.api.mobile.crm import log_activity

			log_activity(
				"lead",
				visit.party,
				"meeting",
				text,
				next_follow_up=str(visit.next_follow_up) if visit.next_follow_up else None,
			)
		else:
			frappe.get_doc("Customer", visit.party).add_comment("Comment", text=text)
	except Exception:
		frappe.log_error(title=f"TBO Smart visit: log on {visit.party} failed")


def close_forgotten_visits() -> None:
	"""Daily, just after midnight: visits checked in before today and never checked out."""
	start_of_today = get_datetime(f"{getdate()} 00:00:00")
	for name in frappe.get_all(
		VISIT, filters={"status": "In Progress", "check_in_time": ("<", start_of_today)}, pluck="name"
	):
		frappe.db.set_value(VISIT, name, "status", "Auto-closed")


def has_point(visit) -> bool:
	"""Whether the check-out has a location (0,0 means none: Float columns can't be NULL)."""
	return bool(flt(visit.check_out_latitude) or flt(visit.check_out_longitude))


def serialize(visit) -> dict:
	return {
		"id": visit.name,
		"who": visit.employee_name,
		"user": visit.user,
		"party_type": visit.party_type,
		"party": visit.party,
		"party_name": visit.party_name,
		"purpose": visit.purpose,
		"status": visit.status,
		"check_in": {
			"time": visit.check_in_time,
			"latitude": visit.check_in_latitude,
			"longitude": visit.check_in_longitude,
			"place": visit.check_in_place,
		},
		"check_out": {
			"time": visit.check_out_time,
			"latitude": visit.check_out_latitude if has_point(visit) else None,
			"longitude": visit.check_out_longitude if has_point(visit) else None,
			"place": visit.check_out_place,
		}
		if visit.check_out_time
		else None,
		"distance_from_party": visit.distance_from_party,
		"mocked_location": bool(cint(visit.mocked_location)),
		"duration_minutes": visit.duration_minutes,
		"outcome": visit.outcome or None,
		"notes": visit.notes or None,
		"next_follow_up": visit.next_follow_up or None,
	}
