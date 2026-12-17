// Quotation form: the payment schedule falls due on Valid till (docs/lead-pipeline.md §9.2).
// The server moves the dates on save (tbo_smart.lead_pipeline.quotations.move_due_dates); this
// shows the same dates as soon as Valid till changes. The first payment falls due on Valid till,
// the later ones keep their days after it.

frappe.ui.form.on("Quotation", {
	valid_till(frm) {
		const rows = frm.doc.payment_schedule || [];
		if (!frm.doc.valid_till || !rows.length || frm.doc.docstatus !== 0) return;
		const dated = rows
			.map((row) => row.due_date)
			.filter(Boolean)
			.sort();
		const shift = dated.length
			? frappe.datetime.get_day_diff(frm.doc.valid_till, dated[0])
			: 0;
		rows.forEach((row) => {
			row.due_date = row.due_date
				? frappe.datetime.add_days(row.due_date, shift)
				: frm.doc.valid_till;
			if (row.discount_date)
				row.discount_date = frappe.datetime.add_days(row.discount_date, shift);
		});
		frm.refresh_field("payment_schedule");
	},
});
