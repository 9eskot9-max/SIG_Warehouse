"""Read-only counts for the top of the Warehouse workbench ("Waiting for the warehouse").

Every count reuses a permission-checked read: the Dispatch Queue summary, the
missing-rates list, or frappe.get_list. A count the user cannot read is left out
instead of failing the page.
"""
import frappe

from sig_warehouse.sig_warehouse import dispatch_queue, warehouse_intake


def _count(doctype, filters):
    return len(frappe.get_list(doctype, filters=filters, pluck="name", limit_page_length=0))


def _queue_counts():
    s = dispatch_queue.get_queue()["summary"]
    route = ["dispatch-queue"]
    return [
        ("Requests not issued", s.get("PENDING"), "blue", "Material requests with nothing issued yet.", route),
        ("Short of stock", s.get("red"), "bad", "Open requests no warehouse can cover.", route),
        ("Partly issued", s.get("PARTIAL"), "warn", "Requests with lines still open.", route),
        ("Returns to declare", s.get("return_pending"), "warn", "Issued requests waiting for a return declaration.",
         ["query-report", "SIG Returns Pending"]),
    ]


def _receipt_counts():
    # shortcut: the missing-rates list stops at its 200-receipt page; upgrade if draft receipts ever exceed that.
    missing = warehouse_intake.list_purchase_receipts_missing_rates(limit=200)
    return [("Receipts missing prices", len(missing or []), "warn",
             "Draft Purchase Receipts with item rates to complete.", ["purchase-receipt-pricing"])]


def _stock_entry_counts():
    return [("Draft stock entries", _count("Stock Entry", {"docstatus": 0}), "slate",
             "Stock Entries saved but not submitted.", ["List", "Stock Entry"])]


def _intake_counts():
    return [("New intakes", _count("SIG Warehouse Intake", {"status": "New"}), "blue",
             "Warehouse intakes not yet processed.", ["purchasing-receiving"])]


@frappe.whitelist()
def waiting_counts():
    out = []
    for source in (_queue_counts, _receipt_counts, _stock_entry_counts, _intake_counts):
        try:
            rows = source()
        except frappe.PermissionError:
            frappe.clear_messages()
            continue
        out.extend({"title": t, "count": int(c or 0), "variant": v, "description": d, "route": r} for t, c, v, d, r in rows)
    return out
