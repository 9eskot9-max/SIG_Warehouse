"""2 Dec 2026 system audit repairs. Idempotent; every write is logged in the patch output.

1. Cycles behind a submitted Tawal invoice that are still open (including Parked ones the 24 Nov repair skipped) close
   as Completed, the same way the new Sales Invoice hook closes them.
2. Closed cycles written by older closers (September backfill, old Server Script, As-Built auto-close) get lifecycle
   "Closed", and outcome "Completed" where the closing evidence is an invoice (backfill or invoice row).
3. The two Server Scripts replaced by app jobs, and the unguarded account/rename/temporary API scripts, are switched
   off (the account scripts were already disabled live on 2 Dec; this keeps a rebuilt site the same).
4. Payment states are recomputed once.
"""
import frappe

from sig_warehouse.sig_warehouse.payment_state import refresh_payment_states
from sig_warehouse.sig_warehouse.tawal_invoice_evidence import close_invoice_cycle

TAWAL = "Telecommunications Towers Company / Tawal"
BATCH = "TAWAL-INVOICE-CLOSE-REPAIR-20261202"
INVOICE_SOURCES = ("Tawal Invoice Backfill", "TAWAL_INVOICE_ROW_CLOSE")
DISABLE = (
    "SIG Payment State Refresh (hourly)", "SIG HR Expiry Daily ToDo Sync",
    "sig_reset_user_password", "sig_rename_user", "sig_rename_doc", "temp_post_recon_dns", "temp_post_zaf012_final",
    "zz_tmp_projects_ws", "sig_temp_clear_cache_test", "sig_temp_revert_test_row",
    "SIG Bulk Set Payment State (one-time backfill)",
)


def invoice_outcome(sources):
    """Completed when any closing event of the cycle was an invoice; otherwise leave the outcome to a person."""
    return "Completed" if any(source in INVOICE_SOURCES for source in sources) else ""


def execute():
    for name in DISABLE:
        if frappe.db.exists("Server Script", name):
            frappe.db.set_value("Server Script", name, "disabled", 1, update_modified=False)

    closed_now = parked_closed = 0
    if frappe.db.exists("DocType", "SIG Tawal Invoice Link"):
        links = frappe.get_all("SIG Tawal Invoice Link", filters={"cycle": ["is", "set"], "sales_invoice": ["is", "set"]},
                               fields=["cycle", "sales_invoice", "source_row_key"],
                               order_by="sales_invoice asc, source_row asc", limit_page_length=0)
        names = sorted({link.sales_invoice for link in links})
        invoices = {row.name: row for row in frappe.get_all(
            "Sales Invoice", filters={"name": ["in", names]},
            fields=["name", "docstatus", "customer", "custom_tawal_test"], limit_page_length=0)} if names else {}
        amounts = {(row.parent, row.custom_source_row_key): row.amount for row in frappe.get_all(
            "Sales Invoice Item", filters={"parent": ["in", names]},
            fields=["parent", "custom_source_row_key", "amount"], limit_page_length=0)} if names else {}
        now = frappe.utils.now()
        for seq, link in enumerate(links, start=1):
            invoice = invoices.get(link.sales_invoice)
            if (not invoice or invoice.docstatus != 1 or invoice.customer != TAWAL or int(invoice.custom_tawal_test or 0)
                    or not frappe.db.exists("SIG Site Cycle", link.cycle)):
                continue
            was_parked = frappe.db.get_value("SIG Site Cycle", link.cycle, "sig_lifecycle") == "Parked"
            if close_invoice_cycle(link.cycle, link.sales_invoice, link.source_row_key, seq,
                                   amounts.get((link.sales_invoice, link.source_row_key)), "Administrator", now, BATCH):
                closed_now += 1
                parked_closed += int(was_parked)

    sources = {}
    for event in frappe.get_all("SIG Evidence Event", filters={"event_code": "SITE_CLOSED"},
                                fields=["cycle", "source_sub"], limit_page_length=0):
        sources.setdefault(event.cycle, []).append(event.source_sub)
    lifecycle_fixed = outcome_fixed = 0
    for cycle in frappe.get_all("SIG Site Cycle", filters={"terminal": 1},
                                fields=["name", "sig_lifecycle", "sig_close_outcome"], limit_page_length=0):
        values = {}
        if not cycle.sig_lifecycle:
            values["sig_lifecycle"] = "Closed"
        if not cycle.sig_close_outcome and invoice_outcome(sources.get(cycle.name, [])):
            values["sig_close_outcome"] = "Completed"
        if values:
            frappe.db.set_value("SIG Site Cycle", cycle.name, values, update_modified=False)
            lifecycle_fixed += int("sig_lifecycle" in values)
            outcome_fixed += int("sig_close_outcome" in values)

    stale = refresh_payment_states() if frappe.db.exists("DocType", "Sales Invoice") else 0
    print(f"Closed {closed_now} invoiced cycles ({parked_closed} were Parked); lifecycle set on {lifecycle_fixed}, "
          f"outcome on {outcome_fixed}; {stale} payment states refreshed")
