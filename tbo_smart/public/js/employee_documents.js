// Employee form: the employee's documents from the TBO Smart app (Aadhaar, education,
// experience) and a profile photo waiting for approval, with Verify / Reject for HR and the
// admin. The server (tbo_smart.api.mobile.documents) checks who may see and decide; the
// files themselves are also in this Employee's attachments.

const ED_API = "tbo_smart.api.mobile.documents.";
const ED_DECIDE = "tbo_smart.api.mobile.manager.decide_approval";
const ED_COLORS = { Pending: "orange", Verified: "green", Rejected: "red" };

frappe.ui.form.on("Employee", {
	refresh(frm) {
		ed_show(frm);
	},
});

function ed_show(frm) {
	if (frm.is_new()) return;
	frappe
		.call({ method: ED_API + "get_employee_documents", args: { employee: frm.doc.name } })
		.then(({ message }) => {
			// nothing for anyone but HR and the admin of the employee's company
			if (!message) return;
			const section = frm.dashboard.add_section(ed_html(message), __("Documents"));
			section.on("click", "[data-ed-decide]", function () {
				const button = $(this);
				ed_decide(
					frm,
					button.data("kind"),
					button.data("name"),
					button.data("ed-decide") === 1
				);
			});
			frm.dashboard.show();
		});
}

function ed_html(data) {
	const esc = frappe.utils.escape_html;
	const rows = data.documents.map((d) => {
		const label = d.title ? `${__(d.type)}: ${esc(d.title)}` : __(d.type);
		const file = d.file
			? `<a href="${esc(d.file)}" target="_blank" rel="noopener">${__("Open")}</a>`
			: "";
		const reason =
			d.status === "Rejected" && d.reason
				? `<div class="text-muted small">${esc(d.reason)}</div>`
				: "";
		return `<tr>
			<td>${label}${reason}</td>
			<td><span class="indicator-pill ${ED_COLORS[d.status] || "gray"}">${__(d.status)}</span></td>
			<td class="text-muted">${d.uploaded_on ? frappe.datetime.comment_when(d.uploaded_on) : ""}</td>
			<td>${file}</td>
			<td class="text-right">${
				d.status === "Pending" && data.can_decide
					? ed_buttons("document", d.id, __("Verify"))
					: ""
			}</td>
		</tr>`;
	});
	const missing = data.missing.length
		? `<p class="text-warning">${__("Not uploaded yet: {0}", [
				data.missing.map((m) => __(m)).join(", "),
		  ])}</p>`
		: "";
	const table = rows.length
		? `<table class="table table-sm"><tbody>${rows.join("")}</tbody></table>`
		: `<p class="text-muted">${__("No documents uploaded from the app yet.")}</p>`;
	const photo = data.photo
		? `<div class="flex align-center" style="gap: 12px; margin-top: 8px">
			<img src="${esc(
				data.photo.image
			)}" style="width: 56px; height: 56px; border-radius: 50%; object-fit: cover">
			<div style="flex: 1">${__("New profile photo waiting for approval")}
				<div class="text-muted small">${frappe.datetime.comment_when(data.photo.requested_on)}</div>
			</div>
			${data.can_decide ? ed_buttons("photo", data.photo.id, __("Approve")) : ""}
		</div>`
		: "";
	return `<div>${missing}${table}${photo}</div>`;
}

function ed_buttons(kind, name, approve_label) {
	const esc = frappe.utils.escape_html;
	return `<button class="btn btn-xs btn-default" data-ed-decide="0" data-kind="${kind}" data-name="${esc(
		name
	)}">${__("Reject")}</button>
		<button class="btn btn-xs btn-primary" data-ed-decide="1" data-kind="${kind}" data-name="${esc(
		name
	)}">${approve_label}</button>`;
}

function ed_decide(frm, kind, name, approve) {
	const send = (reason) =>
		frappe
			.call({ method: ED_DECIDE, args: { kind, name, approve: approve ? 1 : 0, reason } })
			.then(() => {
				frappe.show_alert({
					message: approve
						? __("Done. The employee is notified.")
						: __("Rejected, reason sent."),
					indicator: approve ? "green" : "orange",
				});
				frm.reload_doc();
			});
	if (approve) return send(null);
	frappe.prompt(
		{ fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1 },
		(values) => send(values.reason),
		__("Reject"),
		__("Reject")
	);
}
