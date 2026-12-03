"""Pure checks for the supplier invoice inbox (no Frappe import; tested offline).

Standard AP-inbox exception reasons, mapped to SIG's 10 Nov 2026 supplier standard:
under 20k ex-VAT the invoice rests on a Purchase Receipt, above it on a Purchase Order.
"""

import re

NO_PO_LIMIT_EX_VAT = 20000.0  # same basis as the no-PO receipt rule (sig_pr_threshold_validator)
VAT_RATE = 0.15
ROUNDING_TOLERANCE = 0.05  # OCR and ERP may differ by a halala or two on VAT rounding
MATCH_TOLERANCE = 0.5      # same as the router's exact-amount mark
BANK_WINDOW_BEFORE, BANK_WINDOW_AFTER = 5, 45  # days around the invoice date


def money(value):
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def norm_ref(value):
    """Invoice numbers compare without spaces, dashes, slashes or the leading zeros of a number (INV-0042 = inv 42)."""
    text = "".join(ch for ch in str(value or "").upper() if ch.isalnum())
    return re.sub(r"(?<!\d)0+(?=\d)", "", text)


def ex_vat(total, vat):
    total, vat = money(total), money(vat)
    return round(total - vat, 2) if vat else total


def needs_po(total, vat):
    return ex_vat(total, vat) > NO_PO_LIMIT_EX_VAT


def vat_consistent(total, vat):
    """True when the stated VAT is 15% of the net within rounding, or there is no VAT."""
    total, vat = money(total), money(vat)
    if not vat:
        return True
    return abs(round((total - vat) * VAT_RATE, 2) - vat) <= ROUNDING_TOLERANCE


def amounts_agree(a, b, tolerance=ROUNDING_TOLERANCE):
    return abs(money(a) - money(b)) <= tolerance


def duplicate_reasons(item, others, invoices=()):
    """Why `item` may duplicate another inbox row or an existing Purchase Invoice.

    item/others: dicts with name, supplier, invoice_number, total_amount, invoice_date, source_media_url.
    invoices: existing non-cancelled Purchase Invoices with name, supplier, bill_no.
    """
    reasons = []
    ref = norm_ref(item.get("invoice_number"))
    for other in others:
        if other.get("name") == item.get("name"):
            continue
        if item.get("source_media_url") and other.get("source_media_url") == item.get("source_media_url"):
            reasons.append({"kind": "same_file", "name": other["name"]})
        elif ref and item.get("supplier") and other.get("supplier") == item.get("supplier") and norm_ref(other.get("invoice_number")) == ref:
            reasons.append({"kind": "same_invoice_number", "name": other["name"]})
        elif (item.get("supplier") and other.get("supplier") == item.get("supplier")
              and str(other.get("invoice_date") or "") == str(item.get("invoice_date") or "") and item.get("invoice_date")
              and amounts_agree(other.get("total_amount"), item.get("total_amount"))):
            reasons.append({"kind": "same_supplier_date_amount", "name": other["name"]})
    for pi in invoices:
        if ref and pi.get("supplier") == item.get("supplier") and norm_ref(pi.get("bill_no")) == ref:
            reasons.append({"kind": "invoice_in_erp", "name": pi["name"]})
    return reasons


def exceptions(item, open_docs=None, duplicates=()):
    """Reason codes that stop or warn before a draft Purchase Invoice is made. Order = display order."""
    out = []
    total, vat = money(item.get("total_amount")), money(item.get("vat_amount"))
    if total <= 0:
        out.append("missing_total")
    if not str(item.get("invoice_number") or "").strip():
        out.append("missing_invoice_number")
    if not item.get("invoice_date"):
        out.append("missing_date")
    if not item.get("supplier"):
        out.append("unknown_supplier")
    if vat and not item.get("supplier_vat_number"):
        out.append("missing_vat_number")
    if not vat_consistent(total, vat):
        out.append("vat_mismatch")
    if duplicates:
        out.append("possible_duplicate")
    if total > 0 and needs_po(total, vat) and not item.get("purchase_order"):
        out.append("needs_po")
    if not item.get("purchase_receipt") and not item.get("purchase_order"):
        out.append("no_receipt_or_po")
    return out


BLOCKING = {"missing_total", "unknown_supplier", "needs_po", "no_receipt_or_po"}


def can_create_draft(reasons):
    return not BLOCKING.intersection(reasons)


def suggested_basis(total, vat, open_docs):
    """Pick the single receipt/order the draft should come from: an exact-amount match of the right kind.

    open_docs: the router's `_open_supplier_documents` shape (receipts/orders with `exact`).
    Returns (doctype, name) or None when zero or several fit.
    """
    if not open_docs:
        return None
    kind = "orders" if needs_po(total, vat) else "receipts"
    exact = [d for d in open_docs.get(kind) or [] if d.get("exact")]
    if len(exact) == 1:
        return exact[0]["doctype"], exact[0]["name"]
    return None


def bank_match_rank(item, movement):
    """Rank a bank debit as the payment of this invoice: 2 = same supplier and amount, 1 = amount only, 0 = no."""
    if not amounts_agree(abs(money(movement.get("amount"))), item.get("total_amount"), MATCH_TOLERANCE):
        return 0
    party = movement.get("party") if movement.get("party_type") == "Supplier" else None
    if item.get("supplier") and (party == item.get("supplier") or movement.get("counterparty_supplier") == item.get("supplier")):
        return 2
    return 1
