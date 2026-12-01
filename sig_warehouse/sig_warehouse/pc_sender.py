"""Resolve pending petty-cash sender phones against ERP Employee records."""

import json
from collections import defaultdict

import frappe

from .employee_phones import load_directory, phone_key


REVIEW_ROLES = {
    "System Manager",
    "Accounts User",
    "Accounts Manager",
    "Operations User",
    "Operations Manager",
    "SIG PC Clearance",
}


@frappe.whitelist()
def resolve_pc_employee_senders(phone_numbers=None):
    """Return unique Employee primary or linked Contact matches for supplied phones.

    Callers must supply phone numbers already present on pending SIG PC Transactions.
    This API does not expose the employee directory to petty-cash reviewers.
    """
    if not REVIEW_ROLES.intersection(frappe.get_roles(frappe.session.user)):
        frappe.throw("You need an authorised petty-cash reviewer role. [FINANCE_REVIEWER_REQUIRED]")

    if isinstance(phone_numbers, str):
        try:
            phone_numbers = json.loads(phone_numbers)
        except (TypeError, ValueError):
            phone_numbers = []
    if not isinstance(phone_numbers, (list, tuple)):
        phone_numbers = []

    requested = {phone_key(value) for value in phone_numbers}
    requested.discard("")
    if not requested:
        return {}
    if len(requested) > 1000:
        frappe.throw("Too many sender phones were requested. [PC_SENDER_LOOKUP_LIMIT]")

    # Resolve only numbers represented by pending receipts. This keeps the API
    # aligned with its caller and prevents arbitrary Employee/Contact phone lookup.
    pending = frappe.get_list(
        "SIG PC Transaction",
        filters={"closure_status": ["in", ["Draft", "Needs Review"]], "pc_removed": 0},
        fields=["employee_name", "transaction_date"],
        limit_page_length=0,
    )
    days_by_phone = defaultdict(set)
    for row in pending:
        key = phone_key(row.employee_name)
        if key in requested:
            days_by_phone[key].add(row.transaction_date)
    if not days_by_phone:
        return {}

    directory = load_directory()
    result = {}
    for key, days in days_by_phone.items():
        by_day = [directory.matches(key, "pc", day) for day in days]
        employees = {employee.name: employee for hits in by_day for employee in hits}
        if len(employees) == 1 and all(len(hits) == 1 for hits in by_day):
            employee = next(iter(employees.values()))
            result[key] = {"employee": employee.name, "employee_name": employee.employee_name}
        elif employees:
            result[key] = {"ambiguous": True}
    return result
