import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from sig_warehouse.sig_warehouse.employee_phones import FIELD, TABLE


def execute():
    mobile = frappe.get_meta("Employee").get_field("cell_number")
    create_custom_fields({"Employee": [{
        "fieldname": FIELD,
        "fieldtype": "Table",
        "label": "Additional Inbound Phones",
        "options": TABLE,
        "permlevel": mobile.permlevel,
        "insert_after": "cell_number",
        "description": "HR may record up to three verified numbers for incoming messages. "
                       "Use the last valid day when retiring a number.",
    }]}, update=True)
