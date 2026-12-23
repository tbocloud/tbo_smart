// Copyright (c) 2026, sammish and contributors
// For license information, please see license.txt

frappe.query_reports["Employees Missing Documents"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
		},
		{
			fieldname: "show",
			label: __("Show"),
			fieldtype: "Select",
			options: "Missing\nRejected\nAll",
			default: "Missing",
		},
	],
};
