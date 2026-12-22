// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.ui.form.on("TBO HR Policy", {
	refresh(frm) {
		frm.get_field("acknowledgement_status").$wrapper.empty();
		if (frm.doc.docstatus !== 1) return;
		if (frm.doc.notified_on && frm.doc.acknowledgement_required && frm.doc.pending_count) {
			frm.add_custom_button(__("Send reminder to pending"), () =>
				frappe
					.call({
						method: "tbo_smart.hr_policy.send_reminder",
						args: { policy: frm.doc.name },
					})
					.then(() =>
						frappe.show_alert({ message: __("Reminder queued"), indicator: "green" })
					)
			);
		}
		if (!frm.doc.acknowledgement_required) return;
		frappe
			.call({
				method: "tbo_smart.hr_policy.get_acknowledgement_status",
				args: { policy: frm.doc.name },
			})
			.then((r) => render_status(frm, r.message || { acknowledged: [], pending: [] }));
	},
});

function render_status(frm, status) {
	const esc = frappe.utils.escape_html;
	const rows = (list, done) =>
		list
			.map(
				(row) => `<tr>
					<td>${esc(row.employee)} · ${esc(row.employee_name || "")}</td>
					<td>${esc(row.department || "")}</td>
					<td>${
						done
							? esc(frappe.datetime.str_to_user(row.acknowledged_on))
							: row.has_app
							? __("Has the app")
							: __("No app (email only)")
					}</td>
				</tr>`
			)
			.join("");
	const table = (title, list, done) => `
		<div style="margin-top: 12px">
			<div class="text-muted" style="margin-bottom: 6px">${title} (${list.length})</div>
			${
				list.length
					? `<table class="table table-bordered table-sm"><tbody>${rows(
							list,
							done
					  )}</tbody></table>`
					: `<div class="text-muted">${__("None")}</div>`
			}
		</div>`;
	frm.get_field("acknowledgement_status").$wrapper.html(
		table(__("Pending"), status.pending, false) +
			table(__("Acknowledged"), status.acknowledged, true)
	);
}
