"""Our Industry Types as each provider names them (docs/prospecting.md §3).

The built-in table below is the starting point. A row for the same industry in TBO Smart Settings
→ Prospecting → "Industry to provider categories" replaces it, field by field (a blank field keeps
the built-in value), so admins tune it without a deploy.
"""

import re

import frappe
from frappe import _

# OpenStreetMap tags, one per entry: "key=value", optionally ";name~word|word" to also require the
# name to match (OSM tags clinics and hospitals alike, so Ayurvedic ones are told by name).
BUILTIN = {
	"Builders & Developers": {
		"osm": (
			"office=construction_company",
			"craft=builder",
			"office=company;name~contracting|construction|builders",
		),
		"phrase": "builders and developers",
		"dfs": "building_construction_contractor",
	},
	"Real Estate Companies": {
		"osm": ("office=estate_agent",),
		"phrase": "real estate agents",
		"dfs": "real_estate_agency",
	},
	"Resorts": {
		"osm": (
			"tourism=resort",
			"tourism=chalet",
			"tourism=hotel;name~resort|retreat|villa|cottage|backwater",
			"tourism=guest_house;name~resort|retreat|villa|cottage|homestay",
		),
		"phrase": "resorts",
		"dfs": "resort",
	},
	"Hotels & Restaurants": {
		"osm": ("tourism=hotel", "amenity=restaurant"),
		"phrase": "hotels and restaurants",
		"dfs": "hotel",
	},
	"Ayurvedic Hospitals": {
		"osm": (
			"amenity=hospital;name~ayur|ayush|vaidya|panchakarma|vaidyasala",
			"amenity=clinic;name~ayur|ayush|vaidya|panchakarma|vaidyasala",
			"healthcare=alternative",
		),
		"phrase": "ayurvedic hospitals",
		"dfs": "ayurvedic_hospital",
	},
	"Hospitals & Clinics": {
		"osm": ("amenity=hospital", "amenity=clinic"),
		"phrase": "hospitals and clinics",
		"dfs": "hospital",
	},
	"Schools & Colleges": {
		"osm": ("amenity=school", "amenity=college", "amenity=university"),
		"phrase": "schools and colleges",
		"dfs": "school",
	},
	"Retail & Supermarkets": {
		"osm": ("shop=supermarket", "shop=department_store", "shop=mall"),
		"phrase": "supermarkets",
		"dfs": "supermarket",
	},
	"Manufacturing": {
		"osm": ("man_made=works", "industrial=factory"),
		"phrase": "manufacturers",
		"dfs": "manufacturer",
	},
	"Trading & Distribution": {
		"osm": ("shop=wholesale", "office=company;name~trading|traders|wholesale|distribut"),
		"phrase": "wholesale distributors",
		"dfs": "wholesaler",
	},
	"Logistics": {
		"osm": ("office=logistics", "amenity=courier"),
		"phrase": "logistics companies",
		"dfs": "logistics_service",
	},
	"IT & Software": {
		"osm": ("office=it",),
		"phrase": "software companies",
		"dfs": "software_company",
	},
	"Travel & Tourism": {
		"osm": ("shop=travel_agency", "office=travel_agent"),
		"phrase": "travel agencies",
		"dfs": "travel_agency",
	},
	"Automobile": {
		"osm": ("shop=car", "shop=car_repair"),
		"phrase": "car dealers",
		"dfs": "car_dealer",
	},
	"Jewellery": {"osm": ("shop=jewelry",), "phrase": "jewellery shops", "dfs": "jewelry_store"},
	"Textiles & Garments": {
		"osm": ("shop=fabric", "shop=clothes", "shop=shoes"),
		"phrase": "textile shops",
		"dfs": "textile_store",
	},
	"Construction Materials": {
		"osm": ("shop=trade;name~building|cement|tiles|hardware", "shop=doityourself", "shop=hardware"),
		"phrase": "building material suppliers",
		"dfs": "building_materials_store",
	},
	"Healthcare & Pharma": {
		"osm": ("amenity=pharmacy",),
		"phrase": "pharmacies",
		"dfs": "pharmacy",
	},
	"NGOs & Trusts": {
		"osm": ("office=ngo", "office=foundation"),
		"phrase": "trusts and NGOs",
		"dfs": "non_profit_organization",
	},
	"Government": {
		"osm": ("office=government",),
		"phrase": "government offices",
		"dfs": "government_office",
	},
	# retail
	"Electronics & Mobile Shops": {
		"osm": ("shop=electronics", "shop=mobile_phone", "shop=computer"),
		"phrase": "electronics and mobile phone shops",
		"dfs": "electronics_store",
	},
	"Furniture & Home": {
		"osm": ("shop=furniture", "shop=interior_decoration", "shop=kitchen", "shop=houseware"),
		"phrase": "furniture shops",
		"dfs": "furniture_store",
	},
	"Opticals, Books & Gifts": {
		"osm": ("shop=optician", "shop=books", "shop=gift", "shop=stationery"),
		"phrase": "opticians, book shops and gift shops",
		"dfs": "optician",
	},
	# wholesale and distribution: OSM rarely tags these, so office=company is told by its name
	"FMCG & Food Distribution": {
		"osm": ("shop=wholesale;name~food|fmcg|consumer", "office=company;name~foodstuff|food stuff|fmcg"),
		"phrase": "foodstuff distributors",
		"dfs": "food_products_supplier",
	},
	"Electrical & Plumbing Supplies": {
		"osm": ("shop=electrical", "shop=lighting", "shop=trade;name~electric|plumb|sanitary"),
		"phrase": "electrical and sanitary suppliers",
		"dfs": "electrical_supply_store",
	},
	"Medical & Pharma Distribution": {
		"osm": ("shop=medical_supply", "office=company;name~medical|pharma|surgical"),
		"phrase": "medical equipment suppliers",
		"dfs": "medical_supply_store",
	},
	"Auto Parts": {
		"osm": ("shop=car_parts", "shop=tyres"),
		"phrase": "auto spare parts dealers",
		"dfs": "auto_parts_store",
	},
	"Industrial & Safety Supplies": {
		"osm": ("shop=trade;name~industrial|safety|tools", "office=company;name~industrial|safety|equipment"),
		"phrase": "industrial and safety equipment suppliers",
		"dfs": "industrial_equipment_supplier",
	},
	"Packaging & Stationery Supplies": {
		"osm": ("shop=stationery", "office=company;name~packaging|packing|stationery"),
		"phrase": "packaging and office supplies companies",
		"dfs": "packaging_supply_store",
	},
	# manpower and business services
	"Manpower Supply": {
		"osm": (
			"office=employment_agency",
			"office=company;name~manpower|labour|labor supply|human resource",
		),
		"phrase": "manpower supply companies",
		"dfs": "",
	},
	"Recruitment Agencies": {
		"osm": ("office=employment_agency", "office=company;name~recruit|staffing|placement"),
		"phrase": "recruitment agencies",
		"dfs": "employment_agency",
	},
	"Facility Management & Cleaning": {
		"osm": ("craft=cleaning", "office=company;name~facilit|cleaning|maintenance"),
		"phrase": "facility management and cleaning companies",
		"dfs": "",
	},
	"Security Services": {
		"osm": ("office=security", "office=company;name~security|guard"),
		"phrase": "security guard companies",
		"dfs": "security_guard_service",
	},
	"Business Setup & Typing Centres": {
		"osm": ("shop=copyshop;name~typing", "office=company;name~typing|business setup|corporate services"),
		"phrase": "business setup and typing centres",
		"dfs": "",
	},
	"Accounting & Audit Firms": {
		"osm": ("office=accountant", "office=tax_advisor", "office=company;name~audit|accounting"),
		"phrase": "accounting and audit firms",
		"dfs": "accounting_firm",
	},
	# contracting
	"MEP Contractors": {
		"osm": ("craft=electrician", "craft=plumber", "craft=hvac", "office=company;name~electromechanical"),
		"phrase": "MEP electromechanical contractors",
		"dfs": "mechanical_contractor",
	},
	"Interior Fit-out": {
		"osm": ("craft=interior_work", "office=company;name~interior|fit out|decor"),
		"phrase": "interior fit out companies",
		"dfs": "interior_designer",
	},
	"Equipment Rental": {
		"osm": ("shop=rental", "shop=tool_hire", "office=company;name~equipment rental|scaffold|crane"),
		"phrase": "construction equipment rental companies",
		"dfs": "equipment_rental_agency",
	},
	# manufacturing
	"Food Factories": {
		"osm": (
			"man_made=works;name~food|bakery|dairy|beverage",
			"industrial=factory;name~food|dairy|beverage",
		),
		"phrase": "food factories",
		"dfs": "food_manufacturer",
	},
	"Metal & Steel Works": {
		"osm": ("craft=metal_construction", "craft=welder", "man_made=works;name~steel|metal|alumin"),
		"phrase": "steel fabrication companies",
		"dfs": "steel_fabricator",
	},
	"Furniture & Joinery Factories": {
		"osm": ("craft=carpenter", "craft=joiner", "man_made=works;name~furniture|wood|joinery"),
		"phrase": "joinery and furniture factories",
		"dfs": "furniture_manufacturer",
	},
	"Plastic & Packaging Factories": {
		"osm": ("man_made=works;name~plastic|packag|carton", "industrial=factory;name~plastic|packag|carton"),
		"phrase": "plastic and packaging factories",
		"dfs": "plastic_fabrication_company",
	},
	"Printing Presses": {
		"osm": ("craft=printer", "shop=copyshop", "craft=signmaker"),
		"phrase": "printing presses",
		"dfs": "print_shop",
	},
	# food, health, education
	"Restaurants & Cafes": {
		"osm": ("amenity=restaurant", "amenity=cafe", "amenity=fast_food"),
		"phrase": "restaurants and cafes",
		"dfs": "restaurant",
	},
	"Bakeries & Sweets": {
		"osm": ("shop=bakery", "shop=confectionery", "shop=pastry"),
		"phrase": "bakeries and sweet shops",
		"dfs": "bakery",
	},
	"Catering": {
		"osm": ("craft=caterer", "office=company;name~catering"),
		"phrase": "catering companies",
		"dfs": "caterer",
	},
	"Clinics & Dental": {
		"osm": ("amenity=clinic", "amenity=dentist", "amenity=doctors"),
		"phrase": "medical and dental clinics",
		"dfs": "dental_clinic",
	},
	"Training Centres": {
		"osm": ("amenity=training", "amenity=language_school", "amenity=driving_school"),
		"phrase": "training centres",
		"dfs": "training_centre",
	},
	# transport and personal services
	"Car Service & Garages": {
		"osm": ("shop=car_repair", "amenity=car_wash"),
		"phrase": "car service garages",
		"dfs": "auto_repair_shop",
	},
	"Car Rental": {
		"osm": ("amenity=car_rental",),
		"phrase": "car rental companies",
		"dfs": "car_rental_agency",
	},
	"Salons & Spas": {
		"osm": ("shop=hairdresser", "shop=beauty", "leisure=spa"),
		"phrase": "salons and spas",
		"dfs": "beauty_salon",
	},
	"Laundries": {
		"osm": ("shop=laundry", "shop=dry_cleaning"),
		"phrase": "laundries",
		"dfs": "laundry",
	},
}

# The business types as the hub lists them, by group. Every name is an Industry Type with a row in
# BUILTIN; what no group names is listed last under "Other".
GROUPS = {
	"Retail": (
		"Retail & Supermarkets",
		"Electronics & Mobile Shops",
		"Textiles & Garments",
		"Furniture & Home",
		"Jewellery",
		"Opticals, Books & Gifts",
	),
	"Wholesale and distribution": (
		"Trading & Distribution",
		"FMCG & Food Distribution",
		"Construction Materials",
		"Electrical & Plumbing Supplies",
		"Medical & Pharma Distribution",
		"Auto Parts",
		"Industrial & Safety Supplies",
		"Packaging & Stationery Supplies",
	),
	"Manpower and business services": (
		"Manpower Supply",
		"Recruitment Agencies",
		"Facility Management & Cleaning",
		"Security Services",
		"Business Setup & Typing Centres",
		"Accounting & Audit Firms",
		"IT & Software",
	),
	"Contracting and property": (
		"Builders & Developers",
		"MEP Contractors",
		"Interior Fit-out",
		"Real Estate Companies",
		"Equipment Rental",
	),
	"Manufacturing": (
		"Manufacturing",
		"Food Factories",
		"Metal & Steel Works",
		"Furniture & Joinery Factories",
		"Plastic & Packaging Factories",
		"Printing Presses",
	),
	"Food and hospitality": (
		"Restaurants & Cafes",
		"Bakeries & Sweets",
		"Catering",
		"Hotels & Restaurants",
		"Resorts",
	),
	"Health and education": (
		"Clinics & Dental",
		"Hospitals & Clinics",
		"Ayurvedic Hospitals",
		"Healthcare & Pharma",
		"Schools & Colleges",
		"Training Centres",
	),
	"Transport and personal services": (
		"Logistics",
		"Automobile",
		"Car Service & Garages",
		"Car Rental",
		"Travel & Tourism",
		"Salons & Spas",
		"Laundries",
	),
}

KEY = re.compile(r"^[a-z][a-z0-9_:]{0,40}$")
VALUE = re.compile(r"^[A-Za-z0-9_:-]{1,60}$")
# Overpass regex: words, spaces, | and a few separators; nothing that can close the quoted string.
NAME_REGEX = re.compile(r"^[\w |.-]{1,120}$")


def parse_tag(line: str) -> tuple[str, str, str | None]:
	"""(key, value, name regex or None) from "key=value" or "key=value;name~a|b". Anything that
	could alter the Overpass query is refused."""
	main, _sep, rest = line.strip().partition(";")
	key, _eq, value = main.partition("=")
	key, value = key.strip(), value.strip()
	if not (KEY.match(key) and VALUE.match(value)):
		frappe.throw(_("{0} is not an OpenStreetMap tag like shop=jewelry.").format(line))
	regex = None
	if rest.strip():
		field, _tilde, regex = rest.strip().partition("~")
		regex = regex.strip()
		if field.strip() != "name" or not NAME_REGEX.match(regex):
			frappe.throw(_("{0}: after the tag use only ;name~word|word.").format(line))
	return key, value, regex


def grouped_industries() -> list[dict]:
	"""[{group, industries}] of the Industry Types there are, for the hub's list: GROUPS first, then
	every other one (added by an admin or by ERPNext) that a settings row or BUILTIN makes
	searchable, under "Other"."""
	there = frappe.get_all("Industry Type", pluck="name", order_by="name asc")
	groups = [
		{"group": group, "industries": [name for name in names if name in there]}
		for group, names in GROUPS.items()
	]
	listed = {name for names in GROUPS.values() for name in names}
	mapped = set(BUILTIN) | set(
		frappe.get_all("TBO Prospect Category", filters={"parent": "TBO Smart Settings"}, pluck="industry")
	)
	groups.append({"group": "Other", "industries": [n for n in there if n in mapped and n not in listed]})
	return [group for group in groups if group["industries"]]


def category_for(industry: str) -> dict:
	"""{osm: [tag lines], phrase, dfs} for an Industry Type: the settings row over the built-in
	one; empty osm and phrase when neither knows the industry."""
	spec = dict(BUILTIN.get(industry) or {"osm": (), "phrase": "", "dfs": ""})
	rows = frappe.get_all(
		"TBO Prospect Category",
		filters={"parent": "TBO Smart Settings", "industry": industry},
		fields=["osm_tags", "dataforseo_category", "search_phrase"],
		order_by="idx desc",
		limit=1,
	)
	if rows:
		row = rows[0]
		lines = [line.strip() for line in (row.osm_tags or "").splitlines() if line.strip()]
		spec["osm"] = tuple(lines) or spec["osm"]
		spec["dfs"] = (row.dataforseo_category or "").strip() or spec["dfs"]
		spec["phrase"] = (row.search_phrase or "").strip() or spec["phrase"]
	if not spec["phrase"]:
		spec["phrase"] = industry.lower()
	return {"osm": list(spec["osm"]), "phrase": spec["phrase"], "dfs": spec["dfs"]}
