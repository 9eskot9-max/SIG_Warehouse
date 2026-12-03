"""Supplier invoice inbox: one row per received invoice file, reviewed beside its image, made into a Purchase Invoice.

Capture: the SIG F WhatsApp group via Maytapi -> Document_Intake (OCR with lines) -> REST insert (Apps Script, switched
off until the owner enables it), or an upload on the page or on a router supplier line. The invoice's lines are paired
with the open lines of the chosen Purchase Receipts; the draft takes the invoice's quantities and prices. A person
submits. Under SAR 10,000 an exact invoice is only FLAGGED (shadow_auto) as one the future automation would post: test
mode, nothing posts by itself. Native ERPNext permissions apply to every document read or made here.
"""

import frappe
from frappe import _
from frappe.utils import add_days, getdate, now_datetime, strip_html

from . import supplier_inbox_rules as rules

DOCTYPE = "SIG Supplier Invoice Inbox"
FINANCE = {"System Manager", "Accounts User", "Accounts Manager"}
FIELDS = ["name", "modified", "status", "channel", "received_at", "sender", "conversation_label", "source_media_url",
          "mime_type", "attachment", "source_row_url", "message_text", "supplier_name_ocr", "supplier_vat_number",
          "invoice_number", "invoice_date", "subtotal", "vat_amount", "total_amount", "item_summary", "supplier",
          "purchase_order", "purchase_invoice", "bank_movement", "notes", "po_reference", "line_flags", "extra_pages", "shadow_auto",
          "shadow_reason", "archive_status", "archive_error"]
LINE_FIELDS = ("description", "qty", "uom", "rate", "amount")
EDITABLE = ("supplier", "purchase_order", "invoice_number", "invoice_date", "supplier_vat_number", "vat_amount",
            "total_amount", "notes")
OPEN = ["New", "Draft Created", "Submitted"]


def _require(ptype="read"):
    if frappe.session.user == "Guest" or not FINANCE.intersection(frappe.get_roles()):
        frappe.throw(_("Only Finance can use the supplier invoice inbox."), frappe.PermissionError)
    if not frappe.has_permission(DOCTYPE, ptype):
        frappe.throw(_("You do not have permission for the supplier invoice inbox."), frappe.PermissionError)


def supplier_by_vat(vat_number):
    vat = "".join(ch for ch in str(vat_number or "") if ch.isdigit())
    if len(vat) != 15:
        return None
    found = frappe.get_all("Supplier", filters={"tax_id": vat, "disabled": 0}, pluck="name", limit_page_length=2)
    return found[0] if len(found) == 1 else None


def _item(doc):
    """The rules' plain-dict view of an inbox row: receipts as a list of names."""
    out = doc.as_dict()
    out["receipts"] = [r.purchase_receipt for r in doc.get("receipts") or []]
    return out


def _open_docs(supplier, total):
    if not supplier:
        return None
    from .snb_movement_router import _open_supplier_documents  # the router's own supplier lookup, one source of truth
    return _open_supplier_documents(supplier, total, frappe.get_list)


def _pi_state(names):
    if not names:
        return {}
    rows = frappe.get_list("Purchase Invoice", filters={"name": ["in", list(names)]},
                           fields=["name", "docstatus", "grand_total", "outstanding_amount"], limit_page_length=0)
    return {r.name: r for r in rows}


def _receipts_of(names):
    rows = frappe.get_all("SIG Supplier Invoice Receipt", filters={"parenttype": DOCTYPE, "parent": ["in", list(names)]},
                          fields=["parent", "purchase_receipt"], order_by="idx asc", limit_page_length=0) if names else []
    out = {}
    for r in rows:
        out.setdefault(r.parent, []).append(r.purchase_receipt)
    return out


def receipt_rows(receipts):
    """Open lines of the receipts, with the quantity still to bill (as ERPNext's own receipt-to-invoice mapper counts it)."""
    if not receipts:
        return []
    from erpnext.stock.doctype.purchase_receipt.purchase_receipt import get_invoiced_qty_map, get_returned_qty_map
    rows = frappe.get_all("Purchase Receipt Item", filters={"parent": ["in", list(receipts)], "docstatus": 1},
                          fields=["name", "parent", "item_code", "item_name", "description", "qty", "uom", "rate"],
                          order_by="parent asc, idx asc", limit_page_length=0)
    invoiced, returned = {}, {}
    for pr in receipts:
        invoiced.update(get_invoiced_qty_map(pr))
        returned.update(get_returned_qty_map(pr))
    out = []
    for r in rows:
        pending = rules.money(r.qty) - rules.money(invoiced.get(r.name)) - rules.money(returned.get(r.name))
        if pending > rules.QTY_TOLERANCE:
            r["pending_qty"] = pending
            r["description"] = strip_html(r.description or "")[:300]
            out.append(r)
    return out


def _duplicates(item):
    if not item.get("supplier"):
        same_file = frappe.get_all(DOCTYPE, filters={"source_media_url": item.get("source_media_url") or "-", "status": ["!=", "Rejected"]},
                                   fields=["name", "source_media_url"])
        return rules.duplicate_reasons(item, same_file)
    others = frappe.get_all(DOCTYPE, filters={"supplier": item["supplier"], "status": ["!=", "Rejected"]},
                            fields=["name", "supplier", "invoice_number", "invoice_date", "total_amount", "source_media_url"])
    invoices = frappe.get_all("Purchase Invoice", filters={"docstatus": ["<", 2], "supplier": item["supplier"],
                                                           "name": ["!=", item.get("purchase_invoice") or ""]},
                              fields=["name", "supplier", "bill_no"])
    return rules.duplicate_reasons(item, others, invoices)


def evaluate(doc):
    """On every save: pair the invoice lines with the receipts' open lines and set the test-mode auto-post flag.

    A pairing the reviewer set by hand (manual) is kept while its receipt lines are still open.
    """
    if doc.status not in ("New", "Draft Created"):
        return
    for row in doc.get("lines") or []:
        row.update(rules.complete_line(row.as_dict()))
    lines = _lines(doc)
    rows = receipt_rows([r.purchase_receipt for r in doc.get("receipts") or []])
    byrow = {r.name: r for r in rows}
    if doc.pairing_manual:
        pairs = [{"line": i, "row": l.pr_detail} for i, l in enumerate(doc.lines) if l.pr_detail in byrow]
    else:
        pairs = rules.pair_lines(lines, rows)
    paired = {p["line"]: byrow[p["row"]] for p in pairs}
    for i, row in enumerate(doc.get("lines") or []):
        r = paired.get(i)
        row.pr_detail, row.purchase_receipt, row.item_code = (r.name, r.parent, r.item_code) if r else (None, None, None)
    reasons = rules.line_reasons(lines, rows, pairs, net=rules.ex_vat(doc.total_amount, doc.vat_amount)) if rows else []
    doc.line_flags = ", ".join(reasons)
    if doc.status != "New":
        return
    item = _item(doc)
    all_reasons = rules.exceptions(item, duplicates=_duplicates(item), line_reasons=reasons)
    by_vat = bool(doc.supplier) and supplier_by_vat(doc.supplier_vat_number) == doc.supplier
    ok, why = rules.auto_post_check(item, all_reasons, by_vat, lines)
    doc.shadow_auto, doc.shadow_reason = int(ok), ", ".join(why)


def _lines(doc):
    return [{k: row.get(k) for k in LINE_FIELDS + ("pr_detail",)} for row in doc.get("lines") or []]


def _line_reasons(doc_or_row):
    return [r for r in str(doc_or_row.get("line_flags") or "").split(", ") if r]


@frappe.whitelist(methods=["POST"])
def queue():
    """Open items (New) and drafts Finance has not submitted yet, each with its exception reasons."""
    _require()
    rows = frappe.get_list(DOCTYPE, fields=FIELDS, filters={"status": ["in", ["New", "Draft Created"]]},
                           order_by="received_at asc", limit_page_length=500)
    receipts = _receipts_of([r.name for r in rows])
    suppliers = sorted({r.supplier for r in rows if r.supplier})
    invoices = frappe.get_list("Purchase Invoice", filters={"docstatus": ["<", 2], "supplier": ["in", suppliers]},
                               fields=["name", "supplier", "bill_no"], limit_page_length=0) if suppliers else []
    pis = _pi_state({r.purchase_invoice for r in rows if r.purchase_invoice})
    out = []
    for r in rows:
        pi = pis.get(r.purchase_invoice)
        if r.status == "Draft Created" and (not pi or pi.docstatus != 0):
            continue  # submitted (or cancelled) on the native form: done here
        r["receipts"] = receipts.get(r.name, [])
        own = [x for x in invoices if x.name != r.purchase_invoice]
        dups = rules.duplicate_reasons(r, rows, own)
        r["duplicates"] = dups
        r["reasons"] = rules.exceptions(r, duplicates=dups, line_reasons=_line_reasons(r)) if r.status == "New" else _line_reasons(r)
        r["needs_po"] = rules.needs_po(r.total_amount, r.vat_amount)
        r["pi_total"] = pi.grand_total if pi else None
        out.append(r)
    return out


def _detail(doc):
    candidates = []
    if not doc.supplier:
        by_vat = supplier_by_vat(doc.supplier_vat_number)
        if by_vat:
            candidates.append({"name": by_vat, "why": "vat"})
        word = (doc.supplier_name_ocr or "").strip()[:30]
        if word:
            for s in frappe.get_list("Supplier", filters={"supplier_name": ["like", f"%{word}%"], "disabled": 0},
                                     pluck="name", limit_page_length=5):
                if s != by_vat:
                    candidates.append({"name": s, "why": "name"})
    open_docs = _open_docs(doc.supplier, doc.total_amount)
    basis = rules.suggested_basis(doc.total_amount, doc.vat_amount, open_docs)
    receipts = [r.purchase_receipt for r in doc.receipts]
    readable = [pr for pr in receipts if frappe.has_permission("Purchase Receipt", "read", pr)]
    pi = frappe.db.get_value("Purchase Invoice", doc.purchase_invoice, ["name", "docstatus", "grand_total", "outstanding_amount"],
                             as_dict=True) if doc.purchase_invoice else None
    if pi and not frappe.has_permission("Purchase Invoice", "read", pi.name):
        pi = None
    item = _item(doc)
    dups = _duplicates(item) if doc.status == "New" else []
    return {"doc": {k: doc.get(k) for k in FIELDS}, "receipts": receipts,
            "needs_po": rules.needs_po(doc.total_amount, doc.vat_amount),
            "supplier_candidates": candidates, "open_docs": open_docs,
            "basis": {"doctype": basis[0], "name": basis[1]} if basis else None,
            "lines": _lines(doc), "rows": receipt_rows(readable), "manual": bool(doc.pairing_manual),
            "duplicates": dups, "reasons": (rules.exceptions(item, duplicates=dups, line_reasons=_line_reasons(doc))
                                            if doc.status == "New" else _line_reasons(doc)),
            "shadow_auto": doc.shadow_auto, "shadow_reason": doc.shadow_reason, "purchase_invoice": pi,
            "is_manager": bool({"Accounts Manager", "System Manager"}.intersection(frappe.get_roles())),
            "can_submit": bool(frappe.has_permission("Purchase Invoice", "submit")),
            "can_ask_warehouse": bool(frappe.conf.get("sig_supplier_inbox_warehouse_users")),
            "bank": bank_matches(doc)}


@frappe.whitelist(methods=["POST"])
def detail(name):
    """What the reviewer needs beside the image: supplier candidates, open documents, receipt lines and their pairing, bank lines."""
    _require()
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("read")
    return _detail(doc)


def bank_matches(doc):
    """Bank debits that look like this invoice's payment (amount within 0.50, near the invoice date). Read-only hint."""
    total = rules.money(doc.total_amount)
    if total <= 0 or not frappe.has_permission("SNB Movement Review", "read"):
        return []
    start = getdate(doc.invoice_date or doc.received_at or now_datetime())
    rows = frappe.get_list("SNB Movement Review", filters={
        "direction": "DEBIT", "event_date": ["between", [add_days(start, -rules.BANK_WINDOW_BEFORE), add_days(start, rules.BANK_WINDOW_AFTER)]],
    }, fields=["name", "event_date", "amount", "party_type", "party", "counterparty", "engine_state", "erp_doctype",
                "erp_document", "payment_reference"], limit_page_length=0)
    cps = {r.counterparty for r in rows if r.counterparty}
    cp_supplier = dict(frappe.get_all("Bank Counterparty", filters={"name": ["in", list(cps)]}, fields=["name", "supplier"],
                                      as_list=True)) if cps else {}
    out = []
    for r in rows:
        r["counterparty_supplier"] = cp_supplier.get(r.counterparty)
        rank = rules.bank_match_rank(doc.as_dict(), r)
        if rank:
            r["rank"] = rank
            out.append(r)
    return sorted(out, key=lambda r: (-r["rank"], str(r.event_date)))[:10]


def _locked(name, expected_modified):
    if not frappe.db.sql(f"select name from `tab{DOCTYPE}` where name=%s for update", (name,)):
        frappe.throw(_("Inbox item not found."))
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("write")
    if expected_modified and str(doc.modified) != str(expected_modified):
        frappe.throw(_("This invoice changed after you opened it. Reload and check it again."))
    return doc


def _apply(doc, values):
    values = frappe.parse_json(values) if isinstance(values, str) else (values or {})
    for key in EDITABLE:
        if key in values:
            link_or_date = key in ("supplier", "purchase_order", "invoice_date")
            doc.set(key, (values[key] or None) if link_or_date else values[key])
    if "lines" in values:
        # The reviewer's corrected lines replace the read ones; a receipt line chosen by hand switches to manual pairing.
        lines = []
        for v in values["lines"] or []:
            line = {k: v.get(k) for k in LINE_FIELDS}
            line["description"] = str(line["description"] or "").strip()[:1000]
            if any(rules.money(line[k]) < 0 for k in ("qty", "rate", "amount")):
                frappe.throw(_("Quantities and amounts cannot be negative."))
            if line["description"] or rules.money(line["amount"]):
                lines.append(dict(line, pr_detail=str(v.get("pr_detail") or "") or None))
        chosen = [l["pr_detail"] for l in lines if l["pr_detail"]]
        if len(chosen) != len(set(chosen)):
            frappe.throw(_("Pair each receipt line with one invoice line."))
        doc.set("lines", lines)
        if values.get("manual"):
            doc.pairing_manual = 1
    if "receipts" in values:
        names = [n for n in dict.fromkeys(values["receipts"] or []) if n]
        if names != [r.purchase_receipt for r in doc.receipts]:
            doc.set("receipts", [{"purchase_receipt": n} for n in names])
            doc.pairing_manual = 0  # other receipts: pair again from scratch
            for row in doc.get("lines") or []:
                row.pr_detail = None
    for r in doc.receipts:
        pr = frappe.get_doc("Purchase Receipt", r.purchase_receipt)
        pr.check_permission("read")
        if pr.docstatus != 1 or pr.supplier != doc.supplier or pr.status == "Closed":
            frappe.throw(_("Choose submitted, open Purchase Receipts of this supplier."))
    if doc.purchase_order:
        po = frappe.get_doc("Purchase Order", doc.purchase_order)
        po.check_permission("read")
        if po.docstatus != 1 or po.supplier != doc.supplier:
            frappe.throw(_("Choose a submitted Purchase Order of this supplier."))


def _movement(movement):
    if movement:
        frappe.get_doc("SNB Movement Review", movement).check_permission("read")
    return movement or None


@frappe.whitelist(methods=["POST"])
def save_match(name, expected_modified, values):
    _require("write")
    doc = _locked(name, expected_modified)
    if doc.status != "New":
        frappe.throw(_("Only new inbox items can be changed."))
    _apply(doc, values)
    doc.save()
    return _detail(doc)


def _attach(pi, doc):
    url = doc.attachment or doc.source_media_url
    if url:
        frappe.get_doc({"doctype": "File", "file_url": url, "file_name": f"{doc.name} supplier invoice",
                        "attached_to_doctype": "Purchase Invoice", "attached_to_name": pi.name,
                        "is_private": 1 if url.startswith("/private/") else 0}).insert()


def _make_draft(doc):
    """Map the receipts (or the order) to one draft Purchase Invoice through ERPNext's own mappers.

    With a pairing, only the paired receipt lines stay, at the invoice's quantity and price; unpaired lines are left to bill later.
    """
    receipts = [r.purchase_receipt for r in doc.receipts]
    if receipts:
        from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice
        pi = None
        for pr in receipts:
            pi = make_purchase_invoice(pr, target_doc=pi)
    else:
        from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice
        pi = make_purchase_invoice(doc.purchase_order)
    by_row = {l.pr_detail: l for l in doc.get("lines") or [] if l.pr_detail}
    if receipts and doc.get("lines"):
        # Lines were read: bill exactly the paired receipt lines. Unpaired invoice lines (freight...) go on the draft by hand.
        if not by_row:
            frappe.throw(_("Pair at least one invoice line with a receipt line."))
        keep = [it for it in pi.get("items") if it.pr_detail in by_row]
        for it in keep:
            line = by_row[it.pr_detail]
            if line.get("qty"):
                it.qty = line["qty"]
            if line.get("rate"):
                it.rate, it.discount_percentage, it.discount_amount = line["rate"], 0, 0
        pi.set("items", keep)
    pi.bill_no = (doc.invoice_number or "").strip() or None
    pi.bill_date = doc.invoice_date
    pi.remarks = f"[SIG supplier inbox] {doc.name}"
    pi.insert()  # native create permission, validation (incl. the Buying Settings same-rate rule) and bill-no uniqueness
    _attach(pi, doc)
    return pi


def _drafted(doc, pi, movement=None):
    doc.purchase_invoice, doc.status = pi.name, "Draft Created"
    doc.bank_movement = _movement(movement) or doc.bank_movement
    doc.reviewed_by, doc.reviewed_at = frappe.session.user, now_datetime()
    doc.save()
    return {"ok": True, "purchase_invoice": pi.name, "grand_total": pi.grand_total,
            "agrees": rules.amounts_agree(pi.grand_total, doc.total_amount, rules.MATCH_TOLERANCE)}


@frappe.whitelist(methods=["POST"])
def create_draft(name, expected_modified, values=None, movement=None):
    _require("write")
    doc = _locked(name, expected_modified)
    if doc.status != "New" or doc.purchase_invoice:
        frappe.throw(_("This invoice already has a Purchase Invoice."))
    _apply(doc, values)
    evaluate(doc)
    item = _item(doc)
    reasons = rules.exceptions(item, duplicates=_duplicates(item), line_reasons=_line_reasons(doc))
    if not rules.can_create_draft(reasons):
        frappe.throw(_("Resolve first: {0}").format(", ".join(r for r in reasons if r in rules.BLOCKING)))
    return _drafted(doc, _make_draft(doc), movement)


@frappe.whitelist(methods=["POST"])
def create_service_draft(name, expected_modified, item_code, values=None, movement=None):
    """An invoice with nothing to receive (rent, transport, repairs): one service line at the invoice's net, default VAT template."""
    _require("write")
    doc = _locked(name, expected_modified)
    if doc.status != "New" or doc.purchase_invoice:
        frappe.throw(_("This invoice already has a Purchase Invoice."))
    _apply(doc, values)
    item = frappe.get_doc("Item", item_code)
    item.check_permission("read")
    if item.is_stock_item or item.disabled:
        frappe.throw(_("Choose an enabled service (non-stock) Item."))
    reasons = [r for r in rules.exceptions(_item(doc)) if r in rules.BLOCKING and r != "no_receipt_or_po"]
    if reasons:
        frappe.throw(_("Resolve first: {0}").format(", ".join(reasons)))
    company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
    pi = frappe.new_doc("Purchase Invoice")
    pi.update({"supplier": doc.supplier, "company": company, "bill_no": (doc.invoice_number or "").strip() or None,
               "bill_date": doc.invoice_date, "remarks": f"[SIG supplier inbox] {doc.name}"})
    pi.append("items", {"item_code": item.name, "qty": 1, "rate": rules.ex_vat(doc.total_amount, doc.vat_amount)})
    if rules.money(doc.vat_amount):
        from erpnext.controllers.accounts_controller import get_default_taxes_and_charges
        taxes = get_default_taxes_and_charges("Purchase Taxes and Charges Template", company=company) or {}
        pi.taxes_and_charges = taxes.get("taxes_and_charges")
        for tax in taxes.get("taxes") or []:
            pi.append("taxes", tax)
    pi.set_missing_values()
    pi.insert()
    _attach(pi, doc)
    return _drafted(doc, pi, movement)


@frappe.whitelist(methods=["POST"])
def submit_invoice(name, expected_modified, movement=None):
    """Submit the draft made here, after the checks a reviewer would make. Native submit permission applies."""
    _require("write")
    doc = _locked(name, expected_modified)
    if doc.status != "Draft Created" or not doc.purchase_invoice:
        frappe.throw(_("Create the draft Purchase Invoice first."))
    pi = frappe.get_doc("Purchase Invoice", doc.purchase_invoice)
    pi.check_permission("submit")
    if doc.channel == "WhatsApp":
        _archive(doc)  # like a petty-cash confirmation: never post against an invoice image that is not archived
    if pi.docstatus != 0:
        frappe.throw(_("This Purchase Invoice is not a draft any more."))
    held = rules.MANAGER_ONLY.intersection(_line_reasons(doc))
    if held and not {"Accounts Manager", "System Manager"}.intersection(frappe.get_roles()):
        frappe.throw(_("An Accounts Manager submits this invoice: {0}").format(", ".join(sorted(held))))
    if not rules.amounts_agree(pi.grand_total, doc.total_amount, rules.MATCH_TOLERANCE):
        frappe.throw(_("The draft totals {0} but the invoice says {1}. Correct the draft first.").format(pi.grand_total, doc.total_amount))
    pi.submit()
    doc.status = "Submitted"
    doc.bank_movement = _movement(movement) or doc.bank_movement
    doc.reviewed_by, doc.reviewed_at = frappe.session.user, now_datetime()
    doc.save()
    return {"ok": True, "purchase_invoice": pi.name}


@frappe.whitelist(methods=["POST"])
def close_receipt(name, expected_modified, purchase_receipt, reason):
    """Close a receipt of this invoice whose remaining lines will never be billed (ERPNext's own Close)."""
    _require("write")
    doc = _locked(name, expected_modified)
    reason = str(reason or "").strip()[:300]
    if purchase_receipt not in [r.purchase_receipt for r in doc.receipts] or not reason:
        frappe.throw(_("Choose a receipt of this invoice and give the reason."))
    pr = frappe.get_doc("Purchase Receipt", purchase_receipt)
    pr.check_permission("submit")
    from erpnext.stock.doctype.purchase_receipt.purchase_receipt import update_purchase_receipt_status
    update_purchase_receipt_status(purchase_receipt, "Closed")
    pr.add_comment("Comment", _("Closed from supplier invoice {0}: {1}").format(doc.name, reason))
    doc.add_comment("Comment", _("Closed {0}: {1}").format(purchase_receipt, reason))
    return {"ok": True}


@frappe.whitelist(methods=["POST"])
def ask_warehouse(name, expected_modified, message):
    """A ToDo for the warehouse users (site config sig_supplier_inbox_warehouse_users) on the receipt, with the invoice link."""
    _require("write")
    doc = _locked(name, expected_modified)
    users = frappe.conf.get("sig_supplier_inbox_warehouse_users") or []
    message = str(message or "").strip()[:500]
    if not users or not message:
        frappe.throw(_("Write the question. A System Manager sets the warehouse users in the site config."))
    pr = doc.receipts[0].purchase_receipt if doc.receipts else None
    text = _("Supplier invoice {0} from {1}, SAR {2}: {3}").format(doc.invoice_number or doc.name,
                                                                  doc.supplier or doc.supplier_name_ocr or "?", doc.total_amount, message)
    if doc.source_media_url:
        text += f"\n{doc.source_media_url}"
    for user in users:
        frappe.get_doc({"doctype": "ToDo", "allocated_to": user, "description": text, "assigned_by": frappe.session.user,
                        "reference_type": "Purchase Receipt" if pr else None, "reference_name": pr}).insert()
    doc.add_comment("Comment", _("Asked the warehouse: {0}").format(message))
    return {"ok": True, "asked": len(users)}


@frappe.whitelist(methods=["POST"])
def link_existing(name, expected_modified, purchase_invoice, movement=None):
    """Finance made the PI on the native form: link it here."""
    _require("write")
    doc = _locked(name, expected_modified)
    pi = frappe.get_doc("Purchase Invoice", purchase_invoice)
    pi.check_permission("read")
    if pi.docstatus == 2 or (doc.supplier and pi.supplier != doc.supplier):
        frappe.throw(_("Choose a Purchase Invoice of this supplier that is not cancelled."))
    if frappe.db.exists(DOCTYPE, {"purchase_invoice": pi.name, "name": ["!=", doc.name]}):
        frappe.throw(_("Another inbox item already uses this Purchase Invoice."))
    doc.supplier = doc.supplier or pi.supplier
    doc.purchase_invoice, doc.status = pi.name, "Submitted" if pi.docstatus == 1 else "Draft Created"
    doc.bank_movement = _movement(movement) or doc.bank_movement
    doc.reviewed_by, doc.reviewed_at = frappe.session.user, now_datetime()
    doc.save()
    return {"ok": True}


@frappe.whitelist(methods=["POST"])
def reject(name, expected_modified, status="Rejected", notes=""):
    _require("write")
    if status not in ("Rejected", "Not an Invoice"):
        frappe.throw(_("Choose Rejected or Not an Invoice."))
    doc = _locked(name, expected_modified)
    if doc.status != "New":
        frappe.throw(_("Only new inbox items can be rejected."))
    doc.status, doc.notes = status, str(notes or "")[:500]
    doc.reviewed_by, doc.reviewed_at = frappe.session.user, now_datetime()
    doc.save()
    return {"ok": True}


@frappe.whitelist(methods=["POST"])
def pick_bank_line(name, expected_modified, movement=""):
    """Remember which bank debit paid this invoice (a hint for the router; it changes no bank or accounting record)."""
    _require("write")
    doc = _locked(name, expected_modified)
    doc.bank_movement = _movement(movement)
    doc.save()
    return {"ok": True}


@frappe.whitelist(methods=["POST"])
def add_upload(file_url, supplier=None, movement=None):
    """An invoice that did not come through the group: uploaded on the page or on a router supplier line."""
    _require("create")
    file = frappe.get_doc("File", {"file_url": file_url, "owner": frappe.session.user})
    ext = (file.file_name or "").rsplit(".", 1)[-1].lower()
    if ext not in ("pdf", "jpg", "jpeg", "png"):
        frappe.throw(_("Upload a PDF, JPG or PNG invoice."))
    if supplier:
        frappe.get_doc("Supplier", supplier).check_permission("read")
    doc = frappe.get_doc({"doctype": DOCTYPE, "source_id": "UPLOAD-" + frappe.generate_hash(length=10), "channel": "Upload",
                          "received_at": now_datetime(), "sender": frappe.session.user, "attachment": file.file_url,
                          "supplier": supplier or None, "bank_movement": _movement(movement), "source_media_url": file.file_url,
                          "mime_type": "application/pdf" if ext == "pdf" else f"image/{'jpeg' if ext == 'jpg' else ext}"})
    doc.insert()
    file.attached_to_doctype, file.attached_to_name = DOCTYPE, doc.name
    file.save()
    return {"ok": True, "name": doc.name}


@frappe.whitelist(methods=["POST"])
def for_movement(movement):
    """The router's supplier card: this supplier's open invoices, best match to the bank amount first."""
    _require()
    m = frappe.get_doc("SNB Movement Review", movement)
    m.check_permission("read")
    supplier = m.party if m.party_type == "Supplier" else None
    if not supplier and m.counterparty:
        supplier = frappe.db.get_value("Bank Counterparty", m.counterparty, "supplier")
    amount = abs(rules.money(m.amount))
    rows = frappe.get_list(DOCTYPE, filters={"status": ["in", OPEN], "supplier": supplier}, fields=FIELDS,
                           order_by="received_at desc", limit_page_length=50) if supplier else []
    # An invoice nobody has matched to a supplier yet, with this exact amount, is offered too.
    rows += frappe.get_list(DOCTYPE, filters={"status": "New", "supplier": ["is", "not set"],
                                              "total_amount": ["between", [amount - rules.MATCH_TOLERANCE, amount + rules.MATCH_TOLERANCE]]},
                            fields=FIELDS, limit_page_length=10)
    pis = _pi_state({r.purchase_invoice for r in rows if r.purchase_invoice})
    receipts = _receipts_of([r.name for r in rows])
    move = {"amount": amount, "party_type": "Supplier", "party": supplier}
    out = []
    for r in rows:
        pi = pis.get(r.purchase_invoice)
        if r.bank_movement and r.bank_movement != movement:
            continue  # paired with another payment already
        if pi and pi.docstatus == 1 and not rules.money(pi.outstanding_amount) and r.bank_movement != movement:
            continue  # posted and fully paid
        r["receipts"] = receipts.get(r.name, [])
        r["rank"] = rules.bank_match_rank(r, move)
        r["pi"] = pi
        r["reasons"] = rules.exceptions(r, line_reasons=_line_reasons(r)) if r.status == "New" else _line_reasons(r)
        out.append(r)
    out.sort(key=lambda r: -r["rank"])  # stable: newest first within a rank
    return {"supplier": supplier, "amount": amount, "items": out[:20], "waiting": m.review_status == "DEFERRED",
            "can_upload": bool(frappe.has_permission(DOCTYPE, "create"))}


def resolve_on_insert(doc, method=None):
    """Fill the supplier from an exact VAT-number match, and pre-select the one exact receipt (or order) when there is one."""
    if not doc.supplier:
        doc.supplier = supplier_by_vat(doc.supplier_vat_number)
    if doc.supplier and not doc.get("receipts") and not doc.purchase_order:
        try:
            basis = rules.suggested_basis(doc.total_amount, doc.vat_amount, _open_docs(doc.supplier, doc.total_amount))
        except frappe.PermissionError:
            return  # the sending user cannot read receipts or orders: the reviewer picks them in the panel
        if basis and basis[0] == "Purchase Receipt":
            doc.append("receipts", {"purchase_receipt": basis[1]})
        elif basis:
            doc.purchase_order = basis[1]


def resurface_waiting(doc, method=None):
    """An invoice arrived: a bank payment parked as "waiting for invoice" for the same supplier and amount goes back to the queue."""
    if not doc.supplier or rules.money(doc.total_amount) <= 0:
        return
    rows = frappe.get_all("SNB Movement Review", filters={"review_status": "DEFERRED", "direction": "DEBIT"},
                          fields=["name", "amount", "party_type", "party", "counterparty"], limit_page_length=0)
    cps = {r.counterparty for r in rows if r.counterparty}
    cp_supplier = dict(frappe.get_all("Bank Counterparty", filters={"name": ["in", list(cps)]}, fields=["name", "supplier"],
                                      as_list=True)) if cps else {}
    from .snb_movement_router import release_waiting
    for r in rows:
        r["counterparty_supplier"] = cp_supplier.get(r.counterparty)
        if rules.bank_match_rank(doc.as_dict(), r) == 2:
            release_waiting(r.name, {"invoice_arrived": doc.name})


ARCHIVE_FOLDER = "Supplier-Invoices"


def _pages(doc):
    return [u for u in [doc.attachment or doc.source_media_url] + (doc.extra_pages or "").split() if u]


def keep_media(doc, method=None):
    """WhatsApp media links expire: archive the pages to the VPS, as petty-cash receipts are, once the insert commits."""
    if doc.channel == "WhatsApp" and _pages(doc):
        frappe.enqueue("sig_warehouse.sig_accounting.supplier_inbox.archive_media", name=doc.name, enqueue_after_commit=True)


def archive_media(name):
    """Background job. A failure is saved on the record (Archive now retries) rather than lost with the job's rollback."""
    try:
        _archive(frappe.get_doc(DOCTYPE, name))
    except Exception:
        frappe.log_error(title=f"Supplier invoice not archived: {name}", message=frappe.get_traceback())


def _archive(doc):
    """Every page to the SIG VPS archive (pc_archive: approved media host, 10 MB, JPEG/PNG/PDF, upload read back by checksum).

    Raises when a page fails, after saving the failure, so a Purchase Invoice is never submitted against an unarchived invoice.
    """
    from sig_warehouse.sig_warehouse.pc_archive import _download_source, store_media
    if doc.archive_status == "Archived":
        return
    year, month = str(getdate(doc.received_at or now_datetime()))[:7].split("-")
    saved = []
    try:
        for n, url in enumerate(_pages(doc)):
            raw, mime = _download_source(url)
            saved.append(" ".join(reversed(store_media(ARCHIVE_FOLDER, year, month, f"{doc.name}-p{n + 1}", raw, mime))))
        if not saved:
            frappe.throw(_("No WhatsApp page to archive."))
        values = {"archive_status": "Archived", "archive_pages": "\n".join(saved), "archive_error": ""}
    except Exception as exc:
        values = {"archive_status": "Failed", "archive_error": (str(exc).strip() or "Archive failed.")[:2000]}
        frappe.db.set_value(DOCTYPE, doc.name, values, update_modified=False)
        frappe.db.commit()  # keep the failure evidence even though the caller's request fails
        raise
    frappe.db.set_value(DOCTYPE, doc.name, values, update_modified=False)
    doc.update(values)


@frappe.whitelist(methods=["POST"])
def archive_now(name):
    """Retry the VPS archive for a WhatsApp invoice (Finance, write)."""
    _require("write")
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("write")
    if doc.channel != "WhatsApp":
        frappe.throw(_("Only WhatsApp invoices are archived; uploads are kept in ERP."))
    _archive(doc)
    return {"archive_status": doc.archive_status}


@frappe.whitelist(methods=["POST"])
def page_media(name, page=0):
    """One archived page for the viewer. The browser never sees the VPS token; the record's own read permission applies."""
    _require()
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("read")
    pages = (doc.archive_pages or "").splitlines() if doc.archive_status == "Archived" else []
    n = int(page or 0)
    if not 0 <= n < len(pages):
        frappe.throw(_("This page is not archived."))
    sha256, locator = pages[n].split(" ", 1)
    from sig_warehouse.sig_warehouse.pc_archive import read_media
    return read_media(locator, sha256)
