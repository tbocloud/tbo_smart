"""Microsoft 365 work accounts for employees (docs/microsoft-365.md).

HR creates an employee's Microsoft 365 account from the Employee form, or the hub's employee
page, and it gets Business Basic at once. Microsoft has no single "create a licensed user" call,
so this runs a short chain of Microsoft Graph calls as TBO's app registration (client
credentials): it checks first (the username is free, nobody deleted in the last 30 days had it,
a Business Basic seat is free), then creates the user, assigns the license and keeps the result
on the Employee. Once the user exists nothing raises: a license that can't be assigned leaves the
account "License pending" for IT to assign by hand, then Refresh status marks it Active.

Behind TBO Smart Settings → Microsoft 365 accounts (`enable_m365_accounts`), off by default.
The client secret never leaves this server and is never logged; the temporary password is
returned once to HR and never stored.
"""

import re
import secrets
import string
import time
from urllib.parse import quote

import frappe
import requests
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cint, date_diff, getdate, today
from frappe.utils.password import get_decrypted_password

from tbo_smart.api.mobile.auth import GUID
from tbo_smart.sales import erpnext_installed
from tbo_smart.telephony.setup import set_default_settings

SETTINGS = "TBO Smart Settings"
GRAPH_URL = "https://graph.microsoft.com/v1.0"
TOKEN_URL = "https://login.microsoftonline.com/{}/oauth2/v2.0/token"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
TIMEOUT = 30
# a token lasts about an hour: kept until 5 minutes before Microsoft's expiry
TOKEN_MARGIN = 300
TOKEN_CACHE_KEY = "tbo_m365_token"
# 429s waited out per call, each at most this long
MAX_THROTTLES = 4
MAX_RETRY_AFTER = 30
# a brand-new user can take a few seconds to be visible to assignLicense (about 30 s in all)
LICENSE_WAITS = (0, 2, 5, 10, 15)
# Microsoft 365 Business Basic, the only license HR assigns (IT's decision, docs §1)
LICENSE_SKU = "O365_BUSINESS_ESSENTIALS"
LICENSE_NAME = "Business Basic"
ACTIVE, LICENSE_PENDING = "Active", "License pending"
CREATE_ROLES = ("HR Manager",)
REFRESH_ROLES = ("HR Manager", "System Manager")
# a mailNickname / UPN local part Microsoft accepts: no dot first, last or twice in a row
USERNAME = re.compile(r"[a-z0-9][a-z0-9_-]*(?:\.[a-z0-9_-]+)*")
MAX_USERNAME = 64
DOMAIN = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")
USAGE_LOCATION = re.compile(r"[A-Z]{2}")
# a deleted user's userPrincipalName starts with its object ID without dashes
DELETED_PREFIX = re.compile(r"^[0-9a-f]{32}")
PASSWORD_LENGTH = 16
PASSWORD_SYMBOLS = "!@#$%*?"
# days before the client secret expires when System Managers are reminded
SECRET_REMINDER_DAYS = (30, 7, 0)
USER_ID_FIELD, STATUS_FIELD = "tbo_m365_user_id", "tbo_m365_status"
# a Single's field defaults apply only to a new document: written once to an existing one
DEFAULT_FIELDS = ("m365_domain", "m365_usage_location")
# Microsoft's sign-in error codes that mean the app registration's values are wrong
SIGN_IN_PROBLEMS = {
	"invalid_client": "The client secret is wrong or has expired.",
	"unauthorized_client": "The application (client) ID is not in this tenant.",
	"invalid_request": "The directory (tenant) ID or application (client) ID is wrong.",
}


class Microsoft365Error(frappe.ValidationError):
	"""Microsoft refused or couldn't be reached; the message is for HR."""


# ---------- setup ----------


def setup_microsoft365() -> None:
	"""The Employee fields the account is kept in and the settings' defaults, on install and
	every migrate."""
	if not erpnext_installed():
		return
	create_custom_fields(get_employee_fields(), ignore_validate=True)
	set_default_settings(DEFAULT_FIELDS)


def get_employee_fields() -> dict:
	read_only = {"read_only": 1, "no_copy": 1, "depends_on": USER_ID_FIELD}
	return {
		"Employee": [
			{
				"fieldname": USER_ID_FIELD,
				"fieldtype": "Data",
				"label": "Microsoft 365 user ID",
				"insert_after": "company_email",
				"description": "Made by Create Microsoft 365 account; needed for any later change or offboarding.",
				**read_only,
			},
			{
				"fieldname": STATUS_FIELD,
				"fieldtype": "Select",
				"label": "Microsoft 365 status",
				"options": f"\n{ACTIVE}\n{LICENSE_PENDING}",
				"insert_after": USER_ID_FIELD,
				**read_only,
			},
		]
	}


# ---------- settings ----------


def settings() -> frappe._dict:
	values = frappe._dict(frappe.db.get_singles_dict(SETTINGS))
	return frappe._dict(
		enabled=erpnext_installed() and bool(cint(values.enable_m365_accounts)),
		tenant_id=(values.m365_tenant_id or "").strip().lower(),
		client_id=(values.m365_client_id or "").strip().lower(),
		domain=(values.m365_domain or "").strip().lower(),
		usage_location=(values.m365_usage_location or "").strip().upper(),
		company=values.m365_company,
		secret_expires_on=values.m365_secret_expires_on,
	)


def settings_problem(doc) -> str | None:
	"""What is wrong with the Microsoft 365 values on TBO Smart Settings, for its validate."""
	if not cint(doc.enable_m365_accounts):
		return None
	for fieldname in ("m365_tenant_id", "m365_client_id"):
		if not GUID.match((doc.get(fieldname) or "").strip().lower()):
			return _("{0} must be a GUID from the app registration's Overview.").format(
				_(doc.meta.get_label(fieldname))
			)
	if not (doc.m365_client_secret or doc.get_password("m365_client_secret", raise_exception=False)):
		return _("Microsoft 365 accounts need the client secret.")
	if not DOMAIN.fullmatch((doc.m365_domain or "").strip().lower()):
		return _("The email domain is the part after @, such as teambackoffice.com.")
	if not USAGE_LOCATION.fullmatch((doc.m365_usage_location or "").strip().upper()):
		return _("The usage location is a two-letter country code, such as IN.")
	return None


def require_enabled() -> frappe._dict:
	conf = settings()
	if not conf.enabled:
		frappe.throw(_("Microsoft 365 accounts are off in TBO Smart Settings."))
	return conf


# ---------- Microsoft Graph ----------


class Graph:
	"""Microsoft Graph as TBO's app registration. The token is kept in the cache until shortly
	before it expires; a 429 is waited out (Retry-After) and a 401 gets a new token, once."""

	def __init__(self, conf: frappe._dict):
		self.conf = conf
		self.token = frappe.cache.get_value(self.cache_key()) or self.new_token()

	def cache_key(self) -> str:
		return f"{TOKEN_CACHE_KEY}:{self.conf.tenant_id}:{self.conf.client_id}"

	def new_token(self) -> str:
		secret = get_decrypted_password(SETTINGS, SETTINGS, "m365_client_secret", raise_exception=False)
		try:
			response = requests.post(
				TOKEN_URL.format(self.conf.tenant_id),
				data={
					"grant_type": "client_credentials",
					"client_id": self.conf.client_id,
					"client_secret": secret,
					"scope": GRAPH_SCOPE,
				},
				timeout=TIMEOUT,
			)
		except requests.RequestException:
			raise_unreachable()
		body = json_of(response)
		if not response.ok or not body.get("access_token"):
			code = body.get("error") or ""
			frappe.throw(
				_(
					"Microsoft 365 sign-in failed: {0} Check TBO Smart Settings → Microsoft 365 accounts."
				).format(_(SIGN_IN_PROBLEMS.get(code, "")) or error_message(response)),
				Microsoft365Error,
			)
		frappe.cache.set_value(
			self.cache_key(),
			body["access_token"],
			expires_in_sec=max(cint(body.get("expires_in")) - TOKEN_MARGIN, 60),
		)
		return body["access_token"]

	def request(self, method: str, url: str, **kwargs) -> requests.Response:
		"""The response, whatever its status; RequestException when Microsoft can't be reached."""
		if url.startswith("/"):
			url = GRAPH_URL + url
		renewed = False
		throttles = 0
		while True:
			response = requests.request(
				method, url, headers={"Authorization": f"Bearer {self.token}"}, timeout=TIMEOUT, **kwargs
			)
			if response.status_code == 401 and not renewed:
				frappe.cache.delete_value(self.cache_key())
				self.token = self.new_token()
				renewed = True
				continue
			if response.status_code == 429 and throttles < MAX_THROTTLES:
				throttles += 1
				time.sleep(min(cint(response.headers.get("Retry-After")) or 5, MAX_RETRY_AFTER))
				continue
			return response

	def get(self, url: str) -> requests.Response:
		try:
			return self.request("GET", url)
		except requests.RequestException:
			raise_unreachable()

	def get_all(self, url: str) -> list[dict]:
		"""Every page of a list (@odata.nextLink); a refusal throws Microsoft's message."""
		items = []
		while url:
			response = self.get(url)
			if not response.ok:
				raise_graph_error(response)
			body = json_of(response)
			items += body.get("value") or []
			url = body.get("@odata.nextLink")
		return items


def json_of(response) -> dict:
	try:
		body = response.json()
	except ValueError:
		return {}
	return body if isinstance(body, dict) else {}


def error_message(response) -> str:
	body = json_of(response)
	error = body.get("error")
	if isinstance(error, dict) and error.get("message"):
		return error["message"]
	return body.get("error_description") or f"HTTP {response.status_code}"


def raise_graph_error(response):
	if response.status_code == 403:
		frappe.throw(
			_("Microsoft refused: {0} Ask IT to check the app's permissions and admin consent.").format(
				error_message(response)
			),
			Microsoft365Error,
		)
	frappe.throw(_("Microsoft Graph error: {0}").format(error_message(response)), Microsoft365Error)


def raise_unreachable():
	frappe.throw(_("Microsoft 365 could not be reached. Try again in a minute."), Microsoft365Error)


# ---------- the account ----------


def account(employee) -> dict:
	"""What the Employee form and the hub show: the account, or what creating one would use."""
	conf = settings()
	user_id = employee.get(USER_ID_FIELD)
	return {
		"user_id": user_id,
		"status": employee.get(STATUS_FIELD) if user_id else None,
		"email": employee.company_email if user_id else None,
		"suggestion": None if user_id else suggested_username(employee),
		"domain": conf.domain,
		"license": LICENSE_NAME,
		"can_create": not user_id and may_create_for(employee, conf),
		"can_refresh": bool(user_id) and has_role(REFRESH_ROLES),
	}


def may_create_for(employee, conf: frappe._dict) -> bool:
	return (
		has_role(CREATE_ROLES)
		and employee.status == "Active"
		and (not conf.company or employee.company == conf.company)
		and bool(frappe.has_permission("Employee", "write", employee))
	)


def has_role(roles) -> bool:
	return bool(set(roles) & set(frappe.get_roles()))


def suggested_username(employee) -> str:
	"""The first name, the pattern most of TBO's accounts use."""
	return re.sub(r"[^a-z0-9]", "", (employee.first_name or "").lower())


def alternative_username(employee) -> str | None:
	"""First name and the initials of the rest, such as jane.d, offered when the first is taken."""
	first = suggested_username(employee)
	initials = "".join(word[0] for word in (employee.last_name or "").lower().split() if word[0].isalnum())
	return f"{first}.{initials}" if first and initials else None


def clean_username(username: str | None) -> str:
	username = (username or "").strip().lower()
	if len(username) > MAX_USERNAME or not USERNAME.fullmatch(username):
		frappe.throw(
			_(
				"Use only letters, numbers, dots, hyphens and underscores, at most {0}, with no dot first, last or twice in a row."
			).format(MAX_USERNAME)
		)
	return username


def create_account(employee_name: str, username: str) -> dict:
	"""Steps 1-6 of docs/microsoft-365.md §2 for one employee. Returns {upn, user_id, status,
	licensed, license_error, temporary_password, grace_seat}; the password is shown once."""
	frappe.only_for(CREATE_ROLES)
	conf = require_enabled()
	employee = frappe.get_doc("Employee", employee_name)
	employee.check_permission("write")
	if employee.get(USER_ID_FIELD):
		frappe.throw(_("{0} already has a Microsoft 365 account.").format(employee.employee_name))
	if employee.status != "Active":
		frappe.throw(_("Only an active employee gets a Microsoft 365 account."))
	if conf.company and employee.company != conf.company:
		frappe.throw(
			_("Microsoft 365 accounts on {0} are for {1}'s employees only.").format(conf.domain, conf.company)
		)
	upn = f"{clean_username(username)}@{conf.domain}"
	graph = Graph(conf)

	check_username_free(graph, upn, employee)
	check_not_deleted(graph, upn)
	sku, grace_seat = free_seat(graph)
	password = temporary_password()
	user_id = create_user(graph, employee, upn, password, conf)
	license_error = assign_license(graph, user_id, sku["skuId"])

	status = LICENSE_PENDING if license_error else ACTIVE
	employee.db_set({"company_email": upn, USER_ID_FIELD: user_id, STATUS_FIELD: status})
	employee.add_comment(
		"Info",
		_("Microsoft 365 account {0} created, {1}.").format(
			upn, _("Business Basic assigned") if not license_error else _("license pending")
		),
	)
	return {
		"upn": upn,
		"user_id": user_id,
		"status": status,
		"licensed": not license_error,
		"license_error": license_error,
		"temporary_password": password,
		"grace_seat": grace_seat,
	}


def check_username_free(graph: Graph, upn: str, employee) -> None:
	"""Step 1: no active account has the username."""
	response = graph.get(f"/users/{quote(upn, safe='@')}?$select=id")
	if response.status_code == 200:
		message = _("{0} is already in use.").format(upn)
		alternative = alternative_username(employee)
		if alternative and f"{alternative}@{graph.conf.domain}" != upn:
			message += " " + _("Try {0}.").format(alternative)
		frappe.throw(message, Microsoft365Error)
	if response.status_code != 404:
		raise_graph_error(response)


def check_not_deleted(graph: Graph, upn: str) -> None:
	"""Step 2: nobody deleted in the last 30 days had the username; IT restores that account,
	mail and files included, which a new one with the same name would block."""
	deleted = graph.get_all(
		"/directory/deletedItems/microsoft.graph.user?$select=id,userPrincipalName,mail,deletedDateTime"
	)
	for user in deleted:
		old_upn = DELETED_PREFIX.sub("", (user.get("userPrincipalName") or "").lower())
		if upn in (old_upn, (user.get("mail") or "").lower()):
			frappe.throw(
				_(
					"A deleted account for {0} exists (deleted {1}). Ask IT to restore it instead of creating a new one."
				).format(upn, (user.get("deletedDateTime") or "")[:10]),
				Microsoft365Error,
			)


def free_seat(graph: Graph) -> tuple[dict, bool]:
	"""Step 3: the Business Basic subscription and whether the free seat is one in a grace
	period (`warning`: expired or unpaid, works until IT renews or it lapses). Throws when no
	seat is free, before anything is created."""
	skus = [
		sku
		for sku in graph.get_all("/subscribedSkus")
		if sku.get("skuPartNumber") == LICENSE_SKU and sku.get("capabilityStatus") in ("Enabled", "Warning")
	]
	if not skus:
		frappe.throw(_("The company has no active {0} subscription.").format(LICENSE_NAME), Microsoft365Error)
	enabled = sum(cint((sku.get("prepaidUnits") or {}).get("enabled")) for sku in skus)
	warning = sum(cint((sku.get("prepaidUnits") or {}).get("warning")) for sku in skus)
	used = sum(cint(sku.get("consumedUnits")) for sku in skus)
	if enabled + warning - used < 1:
		frappe.throw(
			_(
				"No free {0} license. Ask IT to add one, then click Create Microsoft 365 account again."
			).format(LICENSE_NAME),
			Microsoft365Error,
			title=_("Out of licenses"),
		)
	return skus[0], enabled - used < 1


def temporary_password() -> str:
	"""16 characters with a lower, an upper case letter and a digit, changed at first sign-in."""
	pool = string.ascii_letters + string.digits + PASSWORD_SYMBOLS
	while True:
		password = "".join(secrets.choice(pool) for _ in range(PASSWORD_LENGTH))
		if (
			any(c.islower() for c in password)
			and any(c.isupper() for c in password)
			and any(c.isdigit() for c in password)
		):
			return password


def user_body(employee, upn: str, password: str, conf: frappe._dict) -> dict:
	"""The Graph user for an Employee (docs §3); empty optional values are left out."""
	body = {
		"accountEnabled": True,
		"displayName": employee.employee_name,
		"givenName": employee.first_name,
		"surname": employee.last_name,
		"mailNickname": upn.split("@")[0],
		"userPrincipalName": upn,
		"usageLocation": conf.usage_location,
		"jobTitle": employee.designation,
		# ERPNext names a department "Accounts - TBO": Microsoft gets "Accounts"
		"department": (employee.department or "").rsplit(" - ", 1)[0],
		"employeeId": employee.name,
		"passwordProfile": {"password": password, "forceChangePasswordNextSignIn": True},
	}
	return {key: value for key, value in body.items() if value}


def create_user(graph: Graph, employee, upn: str, password: str, conf: frappe._dict) -> str:
	"""Step 4: the user, with the temporary password. Returns its object ID."""
	try:
		response = graph.request("POST", "/users", json=user_body(employee, upn, password, conf))
	except requests.RequestException:
		raise_unreachable()
	if response.status_code != 201:
		if response.status_code == 403:
			raise_graph_error(response)
		frappe.throw(
			_("Microsoft refused to create the account: {0}").format(error_message(response)),
			Microsoft365Error,
		)
	return json_of(response)["id"]


def assign_license(graph: Graph, user_id: str, sku_id: str) -> str | None:
	"""Step 5: Business Basic for the new user. Never raises, since the account exists by now:
	returns None when assigned, else why not (the account stays License pending)."""
	body = {"addLicenses": [{"skuId": sku_id, "disabledPlans": []}], "removeLicenses": []}
	problem = None
	for wait in LICENSE_WAITS:
		time.sleep(wait)
		try:
			response = graph.request("POST", f"/users/{user_id}/assignLicense", json=body)
		except Exception:
			# Microsoft unreachable or the token couldn't be renewed: IT assigns it by hand, and
			# HR doesn't see the failed renewal's message as if creating the account had failed
			frappe.log_error(title="Microsoft 365: assign license failed")
			frappe.clear_messages()
			return _("Microsoft 365 could not be reached.")
		if response.ok:
			return None
		problem = error_message(response)
		if response.status_code != 404:
			break
	return problem


def refresh_status(employee_name: str) -> str:
	"""Active once the employee's account has Business Basic (IT assigned it by hand), else
	License pending. Returns the status."""
	frappe.only_for(REFRESH_ROLES)
	conf = require_enabled()
	employee = frappe.get_doc("Employee", employee_name)
	employee.check_permission("write")
	user_id = employee.get(USER_ID_FIELD)
	if not user_id:
		frappe.throw(_("{0} has no Microsoft 365 account yet.").format(employee.employee_name))
	graph = Graph(conf)
	sku_ids = {
		sku.get("skuId")
		for sku in graph.get_all("/subscribedSkus")
		if sku.get("skuPartNumber") == LICENSE_SKU
	}
	response = graph.get(f"/users/{user_id}?$select=assignedLicenses")
	if not response.ok:
		raise_graph_error(response)
	licensed = any(
		license.get("skuId") in sku_ids for license in json_of(response).get("assignedLicenses") or []
	)
	status = ACTIVE if licensed else LICENSE_PENDING
	if status != employee.get(STATUS_FIELD):
		employee.db_set(STATUS_FIELD, status)
	return status


# ---------- the client secret's expiry ----------


def remind_secret_expiry() -> None:
	"""Daily: System Managers hear 30 and 7 days before the client secret expires, and on the day."""
	conf = settings()
	if not conf.enabled or not conf.secret_expires_on:
		return
	days_left = date_diff(getdate(conf.secret_expires_on), today())
	if days_left not in SECRET_REMINDER_DAYS:
		return
	subject = (
		_(
			"The Microsoft 365 client secret expires today. Ask IT for a new one and enter it in TBO Smart Settings."
		)
		if days_left == 0
		else _(
			"The Microsoft 365 client secret expires in {0} days. Ask IT for a new one and enter it in TBO Smart Settings."
		).format(days_left)
	)
	for user in system_managers():
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"for_user": user,
				"type": "Alert",
				"document_type": SETTINGS,
				"document_name": SETTINGS,
				"subject": subject,
			}
		).insert(ignore_permissions=True)


def system_managers() -> list[str]:
	HasRole = frappe.qb.DocType("Has Role")
	User = frappe.qb.DocType("User")
	return (
		frappe.qb.from_(HasRole)
		.join(User)
		.on(User.name == HasRole.parent)
		.select(User.name)
		.distinct()
		.where(
			(HasRole.parenttype == "User")
			& (HasRole.role == "System Manager")
			& (User.enabled == 1)
			& (User.user_type == "System User")
			& User.name.notin(("Administrator", "Guest"))
		)
		.run(pluck=True)
	)
