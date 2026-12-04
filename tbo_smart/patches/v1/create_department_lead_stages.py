"""Patch for TBO Smart (the ERP site, india.teambackoffice.com): the Documents box per lead
department.

Creates, once (safe to run again: anything already there is left as it is):

1. DocType  Lead Stage              - the box names (custom DocType, named by stage_name)
2. DocType  Department Lead Stage   - child table: lead_stage (Link) + show_as (Select)
3. Custom Field  TBO Lead Department.lead_stages  (Table of Department Lead Stage)

Custom DocTypes and Custom Fields don't need developer mode, so this runs on the live site.

Put this file at:
    apps/tbo_smart/tbo_smart/patches/create_department_lead_stages.py
and add this line at the end of apps/tbo_smart/tbo_smart/patches.txt
(under [post_model_sync] if the file has that section):
    tbo_smart.patches.create_department_lead_stages
Then deploy / run:  bench --site <site> migrate
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

LEAD_STAGE = "Lead Stage"
DEPARTMENT_LEAD_STAGE = "Department Lead Stage"
LEAD_DEPARTMENT = "TBO Lead Department"
SHOW_AS = "\n".join(
    ["Proposal", "Quotation", "Work Order", "BRD", "SRS", "Implementation Plan"]
)


def execute():
    if not frappe.db.exists("DocType", LEAD_DEPARTMENT):
        # nothing to attach the table to on this site
        return
    # the same module as TBO Lead Department, whatever it is called on this site
    module = frappe.db.get_value("DocType", LEAD_DEPARTMENT, "module")

    if not frappe.db.exists("DocType", LEAD_STAGE):
        frappe.get_doc(
            {
                "doctype": "DocType",
                "name": LEAD_STAGE,
                "module": module,
                "custom": 1,
                "autoname": "field:stage_name",
                "naming_rule": "By fieldname",
                "title_field": "stage_name",
                "fields": [
                    {
                        "fieldname": "stage_name",
                        "label": "Stage Name",
                        "fieldtype": "Data",
                        "reqd": 1,
                        "unique": 1,
                        "in_list_view": 1,
                    }
                ],
                "permissions": [
                    {"role": "System Manager", "read": 1, "write": 1, "create": 1, "delete": 1},
                    {"role": "Sales Manager", "read": 1, "write": 1, "create": 1, "delete": 1},
                    {"role": "Sales User", "read": 1},
                ],
            }
        ).insert(ignore_permissions=True)

    if not frappe.db.exists("DocType", DEPARTMENT_LEAD_STAGE):
        frappe.get_doc(
            {
                "doctype": "DocType",
                "name": DEPARTMENT_LEAD_STAGE,
                "module": module,
                "custom": 1,
                "istable": 1,
                "editable_grid": 1,
                "fields": [
                    {
                        "fieldname": "lead_stage",
                        "label": "Lead Stage",
                        "fieldtype": "Link",
                        "options": LEAD_STAGE,
                        "reqd": 1,
                        "in_list_view": 1,
                    },
                    {
                        "fieldname": "show_as",
                        "label": "Show As",
                        "fieldtype": "Select",
                        "options": SHOW_AS,
                        "reqd": 1,
                        "in_list_view": 1,
                    },
                ],
            }
        ).insert(ignore_permissions=True)

    # after the department's last field (not the table itself, on a second run)
    last_field = [
        df.fieldname
        for df in frappe.get_meta(LEAD_DEPARTMENT).fields
        if df.fieldname != "lead_stages"
    ][-1]
    create_custom_fields(
        {
            LEAD_DEPARTMENT: [
                {
                    "fieldname": "lead_stages",
                    "label": "Lead Stages",
                    "fieldtype": "Table",
                    "options": DEPARTMENT_LEAD_STAGE,
                    "insert_after": last_field,
                    "description": "The document boxes this department's leads show, in "
                    "order. Show As is the document each box makes. Empty: all documents.",
                }
            ]
        },
        update=True,
    )
    frappe.db.commit()