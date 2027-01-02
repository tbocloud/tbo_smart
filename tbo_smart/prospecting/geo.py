"""Districts to places, through OpenStreetMap's Nominatim: one polite lookup per district, then
remembered for a month (Nominatim's policy: at most one request a second, a real User-Agent, no
bulk geocoding).
"""

import re
import time

import frappe
import requests
from frappe import _

from tbo_smart.prospecting import USER_AGENT

NOMINATIM = "https://nominatim.openstreetmap.org/search"
CACHE_KEY = "tbo_prospect_geo:"
KEEP_SECONDS = 30 * 24 * 3600
# the Gulf "states" of the lead categories (lead_category.GCC_REGIONS): country and calling code
UAE, SAUDI = ("ae", "971"), ("sa", "966")
GULF = {
	"Abu Dhabi": UAE,
	"Dubai": UAE,
	"Sharjah": UAE,
	"Ajman": UAE,
	"Umm Al Quwain": UAE,
	"Ras Al Khaimah": UAE,
	"Fujairah": UAE,
	"Saudi Arabia": SAUDI,
	"Qatar": ("qa", "974"),
	"Oman": ("om", "968"),
	"Bahrain": ("bh", "973"),
	"Kuwait": ("kw", "965"),
}
# What to offer as the district there. Each name was looked up on Nominatim on 2 Jan 2027 and gave
# the place meant; a few well-known ones (Jebel Ali, Muscat alone) give a station or the old town,
# so they are left out.
GULF_DISTRICTS = {
	"Dubai": (
		"Dubai",
		"Al Barsha",
		"Al Karama",
		"Al Quoz",
		"Al Qusais",
		"Bur Dubai",
		"Business Bay",
		"Deira",
		"Dubai Investment Park 1",
		"Ras Al Khor",
		"Umm Ramool",
	),
	"Abu Dhabi": ("Abu Dhabi", "Al Ain", "Musaffah"),
	"Sharjah": ("Sharjah",),
	"Ajman": ("Ajman",),
	"Umm Al Quwain": ("Umm Al Quwain",),
	"Ras Al Khaimah": ("Ras Al Khaimah",),
	"Fujairah": ("Fujairah",),
	"Saudi Arabia": (
		"Riyadh",
		"Jeddah",
		"Dammam",
		"Khobar",
		"Jubail",
		"Makkah",
		"Madinah",
		"Abha",
		"Tabuk",
	),
	"Qatar": ("Doha", "Al Rayyan"),
	"Oman": ("Muscat Governorate", "Ruwi", "Seeb", "Sohar", "Salalah"),
	"Bahrain": ("Manama", "Muharraq"),
	"Kuwait": ("Kuwait City", "Farwaniya", "Hawally", "Shuwaikh Industrial"),
}
# short numbers that are only dialled inside the country (UAE toll free, KSA unified)
LOCAL_ONLY = ("800", "600", "920")
TIMEOUT = (5, 20)
PAUSE = 1.1


def locate(district: str, state: str) -> dict:
	"""{name, relation (OSM relation id or None), south, north, west, east, lat, lng} of a
	district. Throws in words when Nominatim does not know it."""
	key = f"{CACHE_KEY}{state}|{district}".lower()
	cached = frappe.cache.get_value(key)
	if cached:
		return cached
	time.sleep(PAUSE)
	try:
		response = requests.get(
			NOMINATIM,
			params={"q": f"{district}, {state}", "format": "jsonv2", "limit": 1},
			headers={"User-Agent": USER_AGENT},
			timeout=TIMEOUT,
		)
		response.raise_for_status()
		hits = response.json()
	except (requests.RequestException, ValueError):
		frappe.throw(
			_("Couldn't look up {0}, {1} on OpenStreetMap. Try again in a minute.").format(district, state)
		)
	if not hits:
		frappe.throw(_("OpenStreetMap does not know {0}, {1}. Check the spelling.").format(district, state))
	hit = hits[0]
	south, north, west, east = (float(value) for value in hit["boundingbox"])
	place = {
		"name": district,
		"relation": int(hit["osm_id"]) if hit.get("osm_type") == "relation" else None,
		"south": south,
		"north": north,
		"west": west,
		"east": east,
		"lat": float(hit["lat"]),
		"lng": float(hit["lon"]),
	}
	frappe.cache.set_value(key, place, expires_in_sec=KEEP_SECONDS)
	return place


def country_code(state: str | None) -> str:
	"""The state's country, two letters; India unless it is in the Gulf."""
	return GULF.get(state, ("in", "91"))[0]


def international(phone: str | None, state: str | None) -> str:
	"""A Gulf number with its country code, since it is called from India and the duplicate check
	compares last digits: "04 330 1234" in Dubai is "+971 4 330 1234". One that has a code, a
	short number and every other state's number stay as they are."""
	phone = (phone or "").strip()
	digits = "".join(ch for ch in phone if ch.isdigit())
	code = GULF.get(state, ("in", ""))[1]
	if not code or not digits or phone.startswith("+") or digits.startswith(("00", *LOCAL_ONLY)):
		return phone
	if digits.startswith(code) and len(digits) > 9:
		return f"+{phone}"
	local = " ".join(re.sub(r"[()]", " ", phone).split())
	return f"+{code} {local.lstrip('0').strip()}"


def inside(place: dict, latitude, longitude) -> bool:
	"""Whether a point is in the district's bounding box (a business without coordinates is kept)."""
	if latitude in (None, "") or longitude in (None, ""):
		return True
	return (
		place["south"] <= float(latitude) <= place["north"]
		and place["west"] <= float(longitude) <= place["east"]
	)
