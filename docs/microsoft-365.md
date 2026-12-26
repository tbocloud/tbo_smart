# Microsoft 365 accounts for employees (living spec, v1.0)

**Status:** built 2026-12-26, not yet live. Behind TBO Smart Settings → **Microsoft 365
accounts** (`enable_m365_accounts`), off by default. HR creates an employee's Microsoft 365 work
account from the Employee form with one button: the account gets **Business Basic** at once, and
its email and Microsoft user ID are kept on the Employee. The hub's employee page does the same
through `tbo_smart.api.microsoft365` (`docs/hub-leads-api.md` §2.40).

Code: `tbo_smart/microsoft365.py` (the Graph calls, the checks, the Employee fields, the secret's
expiry reminder), `tbo_smart/api/microsoft365.py` (the whitelisted methods),
`tbo_smart/public/js/employee_microsoft365.js` (the Employee form's buttons). Tests:
`tbo_smart/tests/test_microsoft365.py`, Graph faked by `test_utils.FakeGraph`.

Source: IT's integration spec "ERPNext Microsoft 365 provisioning" (2026-12) and Microsoft Graph
v1.0's documentation. IT's app registration was checked against the real tenant on 2026-12-26
with read-only calls: a token is issued, and it holds the three permissions below.

## 1. Decisions

| Topic | Decision |
| --- | --- |
| License | Business Basic only (`O365_BUSINESS_ESSENTIALS`). HR doesn't choose one (IT). |
| Domain | One email domain, teambackoffice.com, with usage location IN (IT). **Only employees of** (`m365_company`) can keep accounts on it to one company, since the ERP holds several. Other domains may follow later. |
| Who | Only **HR Manager** creates an account, for an **active** employee they may edit, once (an Employee with a Microsoft user ID can't get a second). HR Manager or System Manager refreshes the status. |
| Username | Pre-filled with the first name, the pattern most of TBO's accounts use; HR can change it. When it is taken the error suggests the first name plus the initials of the rest, such as `jane.ds`. Lower case letters, numbers, `.`, `-`, `_`, at most 64, no dot first, last or twice in a row (Microsoft refuses those): refused before any call. |
| Temporary password | 16 characters, generated here, shown **once** to HR in the result, never stored or logged; the employee changes it at first sign-in. |
| Out of licenses | HR is stopped before anything is created and clicks again once IT has added a seat. |
| Last seat taken during the call | The account is kept as **License pending**; IT assigns Business Basic in the admin center, then HR clicks **Refresh Microsoft 365 status**. |
| Seats in a grace period | Counted as free (they work until the subscription is renewed or lapses), but the result says so, for HR to tell IT. On 2026-12-26 60 of the tenant's 116 Business Basic seats were in a grace period and none was free. |
| Trigger | A button on the Employee form (and the hub's employee page), so HR confirms the username. Never automatic on a new Employee. |
| One web request | The whole chain runs in the request (at most about 30 s, step 5's waits), so the temporary password comes back in the answer. No background job. |
| Settings | A section of TBO Smart Settings (System Manager only), like every other integration's keys, not a separate "Microsoft 365 Settings" DocType as IT's spec drew it. Its own tenant ID field: the Microsoft single sign-in's (`microsoft_tenant_id`) is a different feature and may list several tenants. |
| Field names | `tbo_m365_user_id`, `tbo_m365_status` (this app's `tbo_` prefix) rather than IT's `m365_user_id`, `m365_status`. |

## 2. The calls

Every call runs on this server as the app registration (client credentials,
`POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token`, scope
`https://graph.microsoft.com/.default`). The token is cached (`tbo_m365_token:{tenant}:{client}`)
until 5 minutes before it expires. Every Graph call: a 429 waits `Retry-After` (at most 30 s, at
most 4 times), a 401 fetches a new token once. The browser never sees the secret.

| Step | Graph call | Stops when |
| --- | --- | --- |
| 1. Username free | `GET /users/{upn}?$select=id` | 200: taken (suggests initials). Anything but 404: Microsoft's message. |
| 2. Not a deleted account | `GET /directory/deletedItems/microsoft.graph.user?$select=id,userPrincipalName,mail,deletedDateTime`, every page | A deleted user's UPN (without the 32-character ID prefix) or mail is the UPN: IT restores that account, mail and files included, which a new one would block. |
| 3. A seat free | `GET /subscribedSkus` | No Business Basic subscription that is Enabled or Warning, or `enabled + warning − consumedUnits` below 1. |
| 4. Create the user | `POST /users` (§3) | Not 201: Microsoft's message (such as "another object with the same value"). |
| 5. Assign the license | `POST /users/{id}/assignLicense` with the Business Basic `skuId` | Never: a 404 (the new user not visible yet) is retried after 2, 5, 10 and 15 s; any other failure, or Microsoft unreachable, leaves the account License pending. |
| 6. Keep it | none | `company_email` = the UPN, `tbo_m365_user_id`, `tbo_m365_status` (`db_set`), and an Info comment on the Employee (without the password). |

Nothing after step 4 raises, so an account Microsoft made is always kept on the Employee.
**Refresh status** reads `GET /users/{id}?$select=assignedLicenses` and the Business Basic
`skuId` from `/subscribedSkus`: Active when assigned, else License pending.

Errors HR sees: a 403 says to ask IT about the app's permissions and admin consent; a sign-in
failure names a wrong or expired secret (`invalid_client`) or a wrong client or tenant ID;
Microsoft unreachable says to try again in a minute.

## 3. Employee to Microsoft user

| Employee | Graph user | Notes |
| --- | --- | --- |
| `employee_name` | `displayName` | |
| `first_name` | `givenName` | |
| `last_name` | `surname` | Left out when blank |
| Username from HR | `mailNickname` | |
| Username + `@` + domain | `userPrincipalName` | Also the email address |
| Settings: usage location | `usageLocation` | Microsoft assigns no license without it |
| `designation` | `jobTitle` | Left out when blank |
| `department` | `department` | Without ERPNext's " - ABC" company suffix |
| `name` | `employeeId` | |
| | `accountEnabled` true, `passwordProfile` (the temporary password, `forceChangePasswordNextSignIn` true) | |
| `company_email` (written back) | `userPrincipalName` | Replaces what was there |
| `tbo_m365_user_id` (written back) | `id` | Needed for any later change or offboarding |

## 4. Setup

**IT, once, in Entra (entra.microsoft.com):** App registrations → New registration ("ERPNext
provisioning", single tenant, no redirect URI) → API permissions → Microsoft Graph → Application
permissions: `User.ReadWrite.All` (steps 1, 2, 4), `LicenseAssignment.ReadWrite.All` (step 5),
`Organization.Read.All` (step 3) → Grant admin consent → Certificates & secrets → a client
secret, at most 24 months. IT hands over the values through a password manager, never by email
or chat; a secret sent any other way is replaced once it is in the settings.

**TBO Smart Settings → Microsoft 365 accounts** (System Manager): HR creates Microsoft 365
accounts; Directory (tenant) ID and Application (client) ID (GUIDs); Client secret (encrypted);
Secret expires on; Email domain (default teambackoffice.com); Usage location (default IN); Only
employees of (optional). Saving refuses a tenant or client ID that isn't a GUID, a missing secret,
a domain with `@` or no dot, and a usage location that isn't two letters.

**Employee fields** (made on install and every migrate, `setup_microsoft365`): Microsoft 365
user ID (Data) and Microsoft 365 status (Select: Active, License pending), both read only, no
copy, after Company Email, shown once there is an account.

**Secret expiry:** a daily job (`remind_secret_expiry`) sends every System Manager a Notification
Log 30 and 7 days before **Secret expires on**, and on the day.

## 5. The Employee form

When the feature is on and the user may act (`get_m365_account` answers), the form shows
**Create Microsoft 365 account** (no account yet, HR Manager, active employee, the company limit
met) or **Refresh Microsoft 365 status** (License pending). Create asks for the username, with
`username@domain` and the license below it, then shows the UPN, the temporary password (once),
whether Business Basic was assigned (else the error and what IT does), and a grace-period seat's
warning.

## 6. Later: offboarding

Out of scope for now; the stored user ID makes it straightforward: block sign-in
(`PATCH /users/{id}` `{"accountEnabled": false}`), end sessions
(`POST /users/{id}/revokeSignInSessions`), IT converts the mailbox to a shared mailbox if the mail
is kept (Graph can't), then free the seat (`assignLicense` with the `skuId` in `removeLicenses`).
Removing a license deletes the mailbox 30 days later unless it was converted first.

## Changelog

- **v1.0 (2026-12-26):** built: create the account with Business Basic, refresh its status, the
  settings, the Employee fields, the expiry reminder and the hub methods.
