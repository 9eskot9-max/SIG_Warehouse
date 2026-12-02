"""Sales Invoice events that keep Site Cycles in step with a Tawal invoice, whichever screen submits or cancels it.

Closing used to happen only when the Excel macro made its extra evidence call after a successful submit. Now the
submit itself closes the cycles its rows reserved, and a cancel reopens the ones it closed.
"""
import frappe

from sig_warehouse.sig_warehouse.cycle_close import reopen_fields
from sig_warehouse.sig_warehouse.tawal_cycle_plan import INVOICE_CLOSE_SOURCE
from sig_warehouse.sig_warehouse.tawal_invoice_evidence import close_invoice_cycle

TAWAL = "Telecommunications Towers Company / Tawal"


def _is_production_tawal(doc):
    return doc.get("customer") == TAWAL and not int(doc.get("custom_tawal_test") or 0)


def _safe(value):
    return "".join(ch for ch in str(value).upper() if ch.isalnum() or ch in "-_")


def close_cycles_on_submit(doc, method=None):
    """Close every cycle this invoice's rows reserved (also a Parked one: invoiced work is finished work)."""
    if not _is_production_tawal(doc):
        return
    links = frappe.get_all("SIG Tawal Invoice Link", filters={"sales_invoice": doc.name, "cycle": ["is", "set"]},
                           fields=["cycle", "source_row_key"], order_by="source_row asc", limit_page_length=0)
    amounts = {row.get("custom_source_row_key"): row.get("amount") for row in doc.get("items") or []}
    now = frappe.utils.now()
    for seq, link in enumerate(links, start=1):
        try:
            close_invoice_cycle(link.cycle, doc.name, link.source_row_key, seq, amounts.get(link.source_row_key),
                                frappe.session.user, now, "TAWAL-" + _safe(doc.name) + "-C")
        except Exception:
            # Never block invoicing or ZATCA clearance; the readback call and the repair patch close it later.
            frappe.log_error(title="Tawal cycle close failed for " + doc.name, message=frappe.get_traceback())


def reopen_cycles_on_cancel(doc, method=None):
    """A cancelled invoice no longer finishes the work: reopen the cycles it closed."""
    if not _is_production_tawal(doc):
        return
    prefix = INVOICE_CLOSE_SOURCE + "|" + doc.name + "|"
    events = frappe.get_all("SIG Evidence Event",
                            filters={"event_code": "SITE_CLOSED", "source_sub": INVOICE_CLOSE_SOURCE,
                                     "artifact_ref": ["like", prefix + "%"]},
                            fields=["cycle"], limit_page_length=0)
    for cycle_name in sorted({event.cycle for event in events if event.cycle}):
        cycle = frappe.get_doc("SIG Site Cycle", cycle_name)
        if not int(cycle.terminal or 0):
            continue
        cycle.update(reopen_fields("4 - Invoicing" if cycle.get("invoice_at") else "3 - Handover"))
        cycle.save(ignore_permissions=True)
        cycle.add_comment("Info", "Reopened: Sales Invoice " + doc.name + " was cancelled.")
