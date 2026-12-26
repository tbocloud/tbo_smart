// Employee form: Create Microsoft 365 account (HR Manager), and Refresh Microsoft 365 status
// while the license is pending. The server (tbo_smart.api.microsoft365) decides who may do
// what and makes every Microsoft call; the browser never sees the app's secret.

const M365_API = "tbo_smart.api.microsoft365.";

frappe.ui.form.on("Employee", {
	refresh(frm) {
		m365_buttons(frm);
	},
});

function m365_buttons(frm) {
	if (frm.is_new()) return;
	frappe
		.call({ method: M365_API + "get_m365_account", args: { employee: frm.doc.name } })
		.then(({ message: account }) => {
			// off, or nothing this user may do
			if (!account) return;
			if (account.can_create) {
				frm.add_custom_button(__("Create Microsoft 365 account"), () =>
					m365_create(frm, account)
				);
			} else if (account.can_refresh && account.status === "License pending") {
				frm.add_custom_button(__("Refresh Microsoft 365 status"), () => m365_refresh(frm));
			}
		});
}

function m365_create(frm, account) {
	frappe.prompt(
		[
			{
				fieldname: "username",
				label: __("Username"),
				fieldtype: "Data",
				reqd: 1,
				default: account.suggestion,
				description: __("Signs in as username@{0}. License: {1}.", [
					account.domain,
					account.license,
				]),
			},
		],
		(values) => {
			frappe
				.call({
					method: M365_API + "create_m365_account",
					args: { employee: frm.doc.name, username: values.username },
					freeze: true,
					freeze_message: __("Creating the Microsoft 365 account…"),
				})
				.then(({ message }) => {
					m365_show_created(message);
					frm.reload_doc();
				});
		},
		__("Create Microsoft 365 account"),
		__("Create")
	);
}

function m365_show_created(result) {
	const esc = frappe.utils.escape_html;
	const license = result.licensed
		? __("The mailbox is usually ready within an hour.")
		: __(
				"Business Basic was not assigned: {0} IT assigns it in the Microsoft 365 admin center, then click Refresh Microsoft 365 status.",
				[esc(result.license_error || "")]
		  );
	const grace = result.grace_seat
		? `<p>${__(
				"This account uses a seat whose subscription has expired or is unpaid. Tell IT: it stops working unless the subscription is renewed."
		  )}</p>`
		: "";
	frappe.msgprint({
		title: __("Microsoft 365 account created"),
		indicator: result.licensed ? "green" : "orange",
		message: `<p>${__("Username")}: <b>${esc(result.upn)}</b></p>
			<p>${__("Temporary password")}: <b class="text-monospace">${esc(result.temporary_password)}</b></p>
			<p>${license}</p>
			${grace}
			<p>${__(
				"This password is shown only once. Give it to the employee, who changes it at first sign-in."
			)}</p>`,
	});
}

function m365_refresh(frm) {
	frappe
		.call({
			method: M365_API + "refresh_m365_status",
			args: { employee: frm.doc.name },
			freeze: true,
		})
		.then(({ message: status }) => {
			frappe.show_alert({
				message: __("Microsoft 365 status: {0}", [__(status)]),
				indicator: status === "Active" ? "green" : "orange",
			});
			frm.reload_doc();
		});
}
