"""Pure checks for the supplier invoice inbox (no Frappe import; tested offline).

Standard AP-inbox exception reasons, mapped to SIG's 10 Nov 2026 supplier standard:
under 20k ex-VAT the invoice rests on a Purchase Receipt, above it on a Purchase Order.
"""

import json
import re

NO_PO_LIMIT_EX_VAT = 20000.0  # same basis as the no-PO receipt rule (sig_pr_threshold_validator)
VAT_RATE = 0.15
ROUNDING_TOLERANCE = 0.05  # OCR and ERP may differ by a halala or two on VAT rounding
MATCH_TOLERANCE = 0.5      # same as the router's exact-amount mark
BANK_WINDOW_BEFORE, BANK_WINDOW_AFTER = 5, 45  # days around the invoice date
AUTO_LIMIT_EX_VAT = 10000.0  # owner, 3 Dec 2026: below this an exact invoice may post itself (shadow flag only for now)
PRICE_TOL_PCT, PRICE_TOL_AMOUNT = 0.02, 200.0  # a line's price may differ by the smaller of 2% and SAR 200
QTY_TOLERANCE = 0.001
MIN_PAIR_SCORE = 0.3


def money(value, digits=2):
    try:
        return round(float(value or 0), digits)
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


def exceptions(item, open_docs=None, duplicates=(), line_reasons=()):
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
    if not item.get("receipts") and not item.get("purchase_order"):
        out.append("no_receipt_or_po")
    return out + [r for r in line_reasons if r not in out]


BLOCKING = {"missing_total", "unknown_supplier", "needs_po", "no_receipt_or_po", "over_qty"}
# Submitting past these needs an Accounts Manager (the price the receipt carried is being changed by the invoice).
MANAGER_ONLY = {"price_variance", "zero_value_receipt"}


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


def ocr_lines(ocr):
    """The OCR's invoice lines as [{description, qty, uom, rate, amount}]; a missing figure is derived from the other two."""
    if isinstance(ocr, str):
        try:
            ocr = json.loads(ocr or "{}")
        except ValueError:
            return []
    rows = (ocr or {}).get("lines") or (ocr or {}).get("items") or [] if isinstance(ocr, dict) else ocr or []
    out = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        line = complete_line({"description": str(r.get("description") or r.get("name") or "").strip()[:1000],
                              "qty": r.get("qty") or r.get("quantity"), "uom": str(r.get("unit") or r.get("uom") or "")[:40],
                              "rate": r.get("unit_price") or r.get("rate"), "amount": r.get("net_amount") or r.get("amount")})
        if line["description"] or line["amount"]:
            out.append(line)
    return out


def complete_line(r):
    """qty, rate and amount of an invoice line, the missing one derived from the other two."""
    qty, rate, amount = money(r.get("qty"), 3), money(r.get("rate"), 4), money(r.get("amount"))
    if not rate and qty and amount:
        rate = round(amount / qty, 4)
    if not amount and qty and rate:
        amount = money(qty * rate)
    if not qty and rate and amount:
        qty = round(amount / rate, 3)
    return {"description": r.get("description") or "", "qty": qty, "uom": r.get("uom") or "", "rate": rate, "amount": amount}


def _words(*texts):
    return {w for t in texts for w in re.split(r"[^\w]+", str(t or "").upper()) if len(w) >= 2}


def line_score(line, row):
    """How well an invoice line fits a receipt line: words 60%, same quantity 25%, same price 15%."""
    a, b = _words(line.get("description")), _words(row.get("item_code"), row.get("item_name"), row.get("description"))
    text = len(a & b) / len(a | b) if a and b else 0
    qty = 1 if line.get("qty") and abs(money(line.get("qty")) - money(row.get("pending_qty"))) <= QTY_TOLERANCE else 0
    rate = money(row.get("rate"))
    price = 1 if rate and abs(money(line.get("rate")) - rate) <= rate * PRICE_TOL_PCT else 0
    return round(text * 0.6 + qty * 0.25 + price * 0.15, 3)


def pair_lines(lines, rows):
    """Deterministic one-to-one pairing of invoice lines to receipt lines, best score first.

    lines: ocr_lines() output. rows: receipt lines with name, item_code, item_name, description, pending_qty, rate.
    Returns [{"line": index, "row": row name, "score": s}]. One line and one row always pair: there is nothing to choose.
    """
    if len(lines) == 1 and len(rows) == 1:
        return [{"line": 0, "row": rows[0]["name"], "score": line_score(lines[0], rows[0])}]
    scored = sorted(((line_score(l, r), i, r["name"]) for i, l in enumerate(lines) for r in rows), key=lambda x: (-x[0], x[1], x[2]))
    used_lines, used_rows, pairs = set(), set(), []
    for score, i, row in scored:
        if score < MIN_PAIR_SCORE:
            break
        if i in used_lines or row in used_rows:
            continue
        used_lines.add(i)
        used_rows.add(row)
        pairs.append({"line": i, "row": row, "score": score})
    return sorted(pairs, key=lambda p: p["line"])


def line_reasons(lines, rows, pairs, net=None):
    """Reason codes from the paired lines.

    over_qty: the invoice bills more than the receipt has left to bill (blocks). price_variance: a price differs by more
    than the smaller of 2% and SAR 200 of the line. zero_value_receipt: the receipt carried no price (the invoice sets it).
    unpaired_line: an invoice line has no receipt line. lines_total_mismatch: the lines do not add up to the net.
    """
    if not lines:
        return []
    byrow = {r["name"]: r for r in rows}
    out = set()
    for p in pairs:
        line, row = lines[p["line"]], byrow.get(p["row"])
        if not row:
            out.add("unpaired_line")
            continue
        if money(line.get("qty")) > money(row.get("pending_qty")) + QTY_TOLERANCE:
            out.add("over_qty")
        rate = money(row.get("rate"))
        if not rate:
            out.add("zero_value_receipt")
        else:
            qty = money(line.get("qty")) or money(row.get("pending_qty"))
            if abs(money(line.get("rate")) - rate) * qty > min(PRICE_TOL_AMOUNT, PRICE_TOL_PCT * rate * qty) + ROUNDING_TOLERANCE:
                out.add("price_variance")
    if len({p["line"] for p in pairs}) < len(lines):
        out.add("unpaired_line")
    if net and abs(sum(money(l.get("amount")) for l in lines) - money(net)) > 1:
        out.add("lines_total_mismatch")
    order = ["over_qty", "unpaired_line", "price_variance", "zero_value_receipt", "lines_total_mismatch"]
    return [r for r in order if r in out]


def auto_post_check(item, reasons, supplier_from_vat, lines):
    """Would the future small-value automation submit this invoice by itself? (eligible, why-not codes)

    Only an exact case: under SAR 10,000 ex-VAT, supplier found by its VAT number, every line read and paired, no reason at all.
    """
    why = []
    if ex_vat(item.get("total_amount"), item.get("vat_amount")) >= AUTO_LIMIT_EX_VAT:
        why.append("over_auto_limit")
    if not supplier_from_vat:
        why.append("supplier_not_by_vat")
    if not lines:
        why.append("no_lines_read")
    if item.get("purchase_order") and not item.get("receipts"):
        why.append("order_without_receipt")
    why += [r for r in reasons if r not in why]
    return not why, why
