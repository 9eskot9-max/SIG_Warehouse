"""Hourly refresh of Sales Invoice payment state.

Replaces the Server Script of the same job, which Frappe v16's sandbox rejects (tuple assignment) since 24 Nov 2026.
The Sales Invoice validate script still sets the state on save; this catches payments posted afterwards.
"""
import frappe


def expected_state(row):
    """(payment state, link confidence) for one Sales Invoice row."""
    outstanding = row.get("outstanding_amount") or 0
    total = row.get("grand_total") or 0
    if row.get("docstatus") == 0:
        return "Draft", ""
    if row.get("docstatus") == 2:
        return "Cancelled", ""
    if row.get("is_return"):
        return "Return", ""
    if outstanding <= 0.005:
        state = "Paid"
    elif outstanding < total - 0.005:
        state = "Partly Paid"
    else:
        state = "Unpaid"
    if row.get("custom_link_confidence") == "Approximate-Legacy":
        return state, "Approximate-Legacy"
    return state, "Unlinked" if outstanding >= total - 0.005 else "Confirmed"


def refresh_payment_states():
    rows = frappe.get_all("Sales Invoice", limit_page_length=0, fields=[
        "name", "docstatus", "is_return", "outstanding_amount", "grand_total",
        "custom_payment_state", "custom_link_confidence"])
    changed = 0
    for row in rows:
        state, confidence = expected_state(row)
        if (row.custom_payment_state or "") != state or (row.custom_link_confidence or "") != confidence:
            frappe.db.set_value("Sales Invoice", row.name,
                                {"custom_payment_state": state, "custom_link_confidence": confidence},
                                update_modified=False)
            changed += 1
    frappe.db.commit()
    return changed
