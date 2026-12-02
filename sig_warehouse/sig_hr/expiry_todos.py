"""Daily ToDo for Iqama, Passport and Work Permit expiries within 30 days (one open ToDo per employee and document).

Replaces the Server Script of the same job, which Frappe v16's sandbox rejects (`import`) since 25 Nov 2026.
"""
import frappe
from frappe.utils import getdate, today

HR_USER = "hr@sigtele.com"
HR_ROLE = "HR User"
THRESHOLD_DAYS = 30
FIELDS = (("custom_iqama_expiry_date", "Iqama"), ("custom_passport_expiry_date", "Passport"),
          ("custom_work_permit_expiry", "Work Permit"))


def describe(label, fieldname, employee, expiry, days_left):
    """(priority, description) for one expiring document."""
    if days_left < 0:
        timing = "OVERDUE %dd" % abs(days_left)
    elif days_left == 0:
        timing = "EXPIRES TODAY"
    else:
        timing = "expires in %dd" % days_left
    text = ("[%s] %s - %s (%s)\nIqama: %s   |   Employee ID: %s\nSource field: %s (auto-updated by monthly Muqeem sync)."
            % (label, timing, employee.get("employee_name") or employee.get("name"), expiry,
               employee.get("custom_iqama_number") or "-", employee.get("name"), fieldname))
    return ("High" if days_left <= 15 else "Medium"), text


def sync_expiry_todos():
    today_date = getdate(today())
    employees = frappe.get_all("Employee", filters=[["status", "!=", "Left"]], limit_page_length=0,
                               fields=["name", "employee_name", "custom_iqama_number"] + [f for f, _ in FIELDS])
    created = updated = 0
    for employee in employees:
        for fieldname, label in FIELDS:
            expiry = employee.get(fieldname)
            if not expiry:
                continue
            days_left = (getdate(expiry) - today_date).days
            if days_left > THRESHOLD_DAYS:
                continue
            priority, description = describe(label, fieldname, employee, expiry, days_left)
            wanted = {"allocated_to": HR_USER, "role": HR_ROLE, "date": expiry, "priority": priority,
                      "description": description}
            existing = frappe.get_all("ToDo", limit=1, fields=["name"], filters=[
                ["reference_type", "=", "Employee"], ["reference_name", "=", employee.name],
                ["status", "=", "Open"], ["description", "like", "[%s]%%" % label]])
            if existing:
                todo = frappe.get_doc("ToDo", existing[0].name)
                if any(todo.get(key) != value for key, value in wanted.items()):
                    todo.update(wanted)
                    todo.save(ignore_permissions=True)
                    updated += 1
            else:
                frappe.get_doc({"doctype": "ToDo", "owner": HR_USER, "status": "Open",
                                "reference_type": "Employee", "reference_name": employee.name,
                                **wanted}).insert(ignore_permissions=True)
                created += 1
    frappe.db.commit()
    return {"created": created, "updated": updated}
