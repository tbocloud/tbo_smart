"""Password sign-in (v1): this site's email and password give the same OAuth tokens as the
Microsoft exchange (mobile.auth), plus a refresh token. Contract: docs/tbo-smart-api-ess-crm.md
§2.6; the hub (helpdesk.api.mobile_password) has the same.

The password is checked by Frappe's own login (LoginManager.authenticate), so the lockouts,
the Authentication Log and System Settings → "Disable Username/Password Login" all apply. An
account with two-factor login or an expired password is sent to Microsoft or the website: the
app has no OTP step. refresh_password_session re-checks the person every time (enabled, the
OAuth Client's Allowed Roles, password login still on), rotates the refresh token and refuses
one unused for REFRESH_IDLE_DAYS. A disabled User's tokens are revoked at once
(auth.revoke_tokens_of_disabled_user). The app never stores the password.
"""

import frappe
from frappe import _
from frappe.auth import LoginManager
from frappe.rate_limiter import rate_limit
from frappe.twofactor import should_run_2fa
from frappe.utils import add_days, now_datetime

from tbo_smart.api.mobile.auth import API_VERSION, BLOCKED_USERS, check_client_roles, issue_bearer_token

REFRESH_IDLE_DAYS = 30


# Guest by design: the caller has no session yet. POST only, rate-limited, and Frappe's own
# login checks the password (with its lockouts).
@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=10, seconds=60)
def login_with_password(email: str, password: str) -> dict:
	"""Email and this site's password in, access and refresh tokens out."""
	oauth_client = mobile_client()
	user = check_password(email, password)
	check_client_roles(user, oauth_client)
	return answer(user, oauth_client)


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=60, seconds=60)
def refresh_password_session(refresh_token: str) -> dict:
	"""A password session's refresh token in, new tokens out; the old pair is revoked."""
	oauth_client = mobile_client()
	ended = _("Your session ended. Sign in again.")
	row = frappe.db.get_value(
		"OAuth Bearer Token",
		{"refresh_token": refresh_token or "", "status": "Active", "client": oauth_client},
		["name", "user", "creation"],
		as_dict=True,
	)
	if not refresh_token or not row:
		frappe.throw(ended, frappe.AuthenticationError, title=_("Sign in again"))
	frappe.db.set_value("OAuth Bearer Token", row.name, "status", "Revoked")
	if row.creation < add_days(now_datetime(), -REFRESH_IDLE_DAYS) or password_login_off():
		frappe.throw(ended, frappe.AuthenticationError, title=_("Sign in again"))
	if not frappe.db.get_value("User", row.user, "enabled"):
		frappe.throw(
			_("Your account {0} is disabled on this site. Ask an administrator.").format(row.user),
			frappe.PermissionError,
			title=_("Account disabled"),
		)
	check_client_roles(row.user, oauth_client)
	return answer(row.user, oauth_client)


def answer(user: str, oauth_client: str) -> dict:
	token = issue_bearer_token(user, oauth_client, refresh=True)
	return {
		"v": API_VERSION,
		"data": {
			"access_token": token["access_token"],
			"refresh_token": token["refresh_token"],
			"expires_in": token["expires_in"],
			"token_type": "Bearer",
			"scope": token["scope"],
			"user": user,
			"full_name": frappe.db.get_value("User", user, "full_name") or user,
		},
	}


def mobile_client() -> str:
	"""TBO Smart Settings → OAuth Client: the app's client, needed with or without Microsoft."""
	oauth_client = frappe.db.get_single_value("TBO Smart Settings", "oauth_client")
	if not oauth_client:
		frappe.throw(
			_("Sign-in to TBO Smart is not set up on this site. Ask an administrator."),
			frappe.PermissionError,
			title=_("Sign-in is not set up"),
		)
	return oauth_client


def password_login_off() -> bool:
	return bool(frappe.get_system_settings("disable_user_pass_login"))


def check_password(email: str, password: str) -> str:
	"""The user, once Frappe's own login accepts the password (401 otherwise, counted
	towards the lockout)."""
	if password_login_off():
		frappe.throw(
			_("Password sign-in is turned off on this site. Sign in with Microsoft."),
			frappe.PermissionError,
			title=_("Password sign-in is off"),
		)
	# LoginManager() would start a web session; only its password check is wanted
	manager = LoginManager.__new__(LoginManager)
	manager.authenticate(user=(email or "").strip(), pwd=password or "")
	user = manager.user
	if user in BLOCKED_USERS:
		frappe.throw(
			_("This account can't sign in to TBO Smart."), frappe.PermissionError, title=_("Not allowed")
		)
	if should_run_2fa(user):
		frappe.throw(
			_("Your account uses two-factor sign-in. Sign in with Microsoft instead."),
			frappe.PermissionError,
			title=_("Use Microsoft"),
		)
	if manager.force_user_to_reset_password():
		frappe.throw(
			_("Your password has expired. Set a new one on the TBO website, then sign in."),
			frappe.PermissionError,
			title=_("Password expired"),
		)
	return user
