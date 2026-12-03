"""Supplier invoice inbox: one row per received invoice file, reviewed beside its image, made into a DRAFT Purchase Invoice.

Capture: the SIG F WhatsApp group via Maytapi -> Document_Intake (OCR) -> REST insert (Apps Script, switched off
until the owner enables it), or an upload on the page. Never submits anything; Finance submits the
Purchase Invoice on its native form. Native ERPNext permissions apply to every document read or made here.
"""

import frappe
from frappe import _
from frappe.utils import add_days, getdate, now_datetime

from . import supplier_inbox_rules as rules

DOCTYPE = "SIG Supplier Invoice Inbox"
FINANCE = {"System Manager", "Accounts User", "Accounts Manager"}
FIELDS = ["name", "modified", "status", "channel", "received_at", "sender", "conversation_label", "source_media_url",
          "mime_type", "attachment", "source_row_url", "message_text", "supplier_name_ocr", "supplier_vat_number",
          "invoice_number", "invoice_date", "subtotal", "vat_amount", "total_amount", "item_summary", "supplier",
          "purchase_receipt", "purchase_order", "purchase_invoice", "bank_movement", "notes"]
EDITABLE = ("supplier", "purchase_receipt", "purchase_order", "invoice_number", "invoice_date", "supplier_vat_number",
            "vat_amount", "total_amount", "notes")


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


@frappe.whitelist(methods=["POST"])
def queue():
    """Open items (New) and drafts Finance has not submitted yet, each with its exception reasons."""
    _require()
    rows = frappe.get_list(DOCTYPE, fields=FIELDS, filters={"status": ["in", ["New", "Draft Created"]]},
                           order_by="received_at asc", limit_page_length=500)
    suppliers = sorted({r.supplier for r in rows if r.supplier})
    invoices = frappe.get_list("Purchase Invoice", filters={"docstatus": ["<", 2], "supplier": ["in", suppliers]},
                               fields=["name", "supplier", "bill_no"], limit_page_length=0) if suppliers else []
    pis = _pi_state({r.purchase_invoice for r in rows if r.purchase_invoice})
    out = []
    for r in rows:
        pi = pis.get(r.purchase_invoice)
        if r.status == "Draft Created" and (not pi or pi.docstatus != 0):
            continue  # submitted (or cancelled) by Finance: done here
        own = [x for x in invoices if x.name != r.purchase_invoice]
        dups = rules.duplicate_reasons(r, rows, own)
        r["duplicates"] = dups
        r["reasons"] = [] if r.status == "Draft Created" else rules.exceptions(r, duplicates=dups)
        r["needs_po"] = rules.needs_po(r.total_amount, r.vat_amount)
        r["pi_total"] = pi.grand_total if pi else None
        out.append(r)
    return out


@frappe.whitelist(methods=["POST"])
def detail(name):
    """What the reviewer needs beside the image: supplier candidates, the supplier's open receipts/orders/invoices, bank lines."""
    _require()
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("read")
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
    return {"supplier_candidates": candidates, "open_docs": open_docs,
            "basis": {"doctype": basis[0], "name": basis[1]} if basis else None,
            "bank": bank_matches(doc)}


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
            link_or_date = key in ("supplier", "purchase_receipt", "purchase_order", "invoice_date")
            doc.set(key, (values[key] or None) if link_or_date else values[key])
    if doc.purchase_receipt:
        pr = frappe.get_doc("Purchase Receipt", doc.purchase_receipt)
        pr.check_permission("read")
        if pr.docstatus != 1 or pr.supplier != doc.supplier:
            frappe.throw(_("Choose a submitted Purchase Receipt of this supplier."))
    if doc.purchase_order:
        po = frappe.get_doc("Purchase Order", doc.purchase_order)
        po.check_permission("read")
        if po.docstatus != 1 or po.supplier != doc.supplier:
            frappe.throw(_("Choose a submitted Purchase Order of this supplier."))


@frappe.whitelist(methods=["POST"])
def save_match(name, expected_modified, values):
    _require("write")
    doc = _locked(name, expected_modified)
    if doc.status != "New":
        frappe.throw(_("Only new inbox items can be changed."))
    _apply(doc, values)
    doc.save()
    return {"ok": True, "modified": str(doc.modified)}


def _make_draft(doc):
    """Map the receipt (or order) to a draft Purchase Invoice through ERPNext's own mapper; attach the invoice file."""
    if doc.purchase_receipt:
        from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice
        pi = make_purchase_invoice(doc.purchase_receipt)
    else:
        from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice
        pi = make_purchase_invoice(doc.purchase_order)
    pi.bill_no = (doc.invoice_number or "").strip() or None
    pi.bill_date = doc.invoice_date
    pi.remarks = f"[SIG supplier inbox] {doc.name}"
    pi.insert()  # native create permission, validation and supplier-invoice uniqueness; never submitted here
    url = doc.attachment or doc.source_media_url
    if url:
        frappe.get_doc({"doctype": "File", "file_url": url, "file_name": f"{doc.name} supplier invoice",
                        "attached_to_doctype": "Purchase Invoice", "attached_to_name": pi.name,
                        "is_private": 1 if url.startswith("/private/") else 0}).insert()
    return pi


@frappe.whitelist(methods=["POST"])
def create_draft(name, expected_modified, values=None):
    _require("write")
    doc = _locked(name, expected_modified)
    if doc.status != "New" or doc.purchase_invoice:
        frappe.throw(_("This invoice already has a Purchase Invoice."))
    _apply(doc, values)
    reasons = rules.exceptions(doc.as_dict())
    if not rules.can_create_draft(reasons):
        frappe.throw(_("Resolve first: {0}").format(", ".join(r for r in reasons if r in rules.BLOCKING)))
    pi = _make_draft(doc)
    doc.purchase_invoice, doc.status = pi.name, "Draft Created"
    doc.reviewed_by, doc.reviewed_at = frappe.session.user, now_datetime()
    doc.save()
    return {"ok": True, "purchase_invoice": pi.name, "grand_total": pi.grand_total,
            "agrees": rules.amounts_agree(pi.grand_total, doc.total_amount)}


@frappe.whitelist(methods=["POST"])
def link_existing(name, expected_modified, purchase_invoice):
    """For invoices with no receipt or order (services): Finance makes the PI on the native form and links it here."""
    _require("write")
    doc = _locked(name, expected_modified)
    pi = frappe.get_doc("Purchase Invoice", purchase_invoice)
    pi.check_permission("read")
    if pi.docstatus == 2 or (doc.supplier and pi.supplier != doc.supplier):
        frappe.throw(_("Choose a Purchase Invoice of this supplier that is not cancelled."))
    if frappe.db.exists(DOCTYPE, {"purchase_invoice": pi.name, "name": ["!=", doc.name]}):
        frappe.throw(_("Another inbox item already uses this Purchase Invoice."))
    doc.supplier = doc.supplier or pi.supplier
    doc.purchase_invoice, doc.status = pi.name, "Draft Created"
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
    if movement:
        frappe.get_doc("SNB Movement Review", movement).check_permission("read")
    doc.bank_movement = movement or None
    doc.save()
    return {"ok": True}


@frappe.whitelist(methods=["POST"])
def add_upload(file_url):
    """An invoice that did not come through the group: the reviewer uploads it on the page."""
    _require("create")
    file = frappe.get_doc("File", {"file_url": file_url, "owner": frappe.session.user})
    ext = (file.file_name or "").rsplit(".", 1)[-1].lower()
    if ext not in ("pdf", "jpg", "jpeg", "png"):
        frappe.throw(_("Upload a PDF, JPG or PNG invoice."))
    doc = frappe.get_doc({"doctype": DOCTYPE, "source_id": "UPLOAD-" + frappe.generate_hash(length=10), "channel": "Upload",
                          "received_at": now_datetime(), "sender": frappe.session.user, "attachment": file.file_url,
                          "source_media_url": file.file_url, "mime_type": "application/pdf" if ext == "pdf" else f"image/{'jpeg' if ext == 'jpg' else ext}"})
    doc.insert()
    file.attached_to_doctype, file.attached_to_name = DOCTYPE, doc.name
    file.save()
    return {"ok": True, "name": doc.name}


def resolve_on_insert(doc, method=None):
    """Fill the supplier from an exact VAT-number match when the intake did not name one."""
    if not doc.supplier:
        doc.supplier = supplier_by_vat(doc.supplier_vat_number)


def auto_draft_on_insert(doc, method=None):
    """Small-value straight-through: when switched on, an unambiguous invoice gets its draft at once.

    Only under the no-PO limit, with a VAT-matched supplier, exactly one exact-amount receipt and no warning at all.
    """
    if not frappe.conf.get("sig_supplier_inbox_auto_draft") or doc.status != "New" or not doc.supplier:
        return
    if rules.needs_po(doc.total_amount, doc.vat_amount):
        return
    basis = rules.suggested_basis(doc.total_amount, doc.vat_amount, _open_docs(doc.supplier, doc.total_amount))
    if not basis:
        return
    doc.purchase_receipt = basis[1]
    item = doc.as_dict()
    others = frappe.get_all(DOCTYPE, filters={"supplier": doc.supplier, "status": ["!=", "Rejected"]},
                            fields=["name", "supplier", "invoice_number", "invoice_date", "total_amount", "source_media_url"])
    invoices = frappe.get_all("Purchase Invoice", filters={"docstatus": ["<", 2], "supplier": doc.supplier},
                              fields=["name", "supplier", "bill_no"])
    if rules.exceptions(item, duplicates=rules.duplicate_reasons(item, others, invoices)):
        return
    try:
        pi = _make_draft(doc)
    except Exception:
        # The intake row must survive; the reviewer makes the draft by hand.
        frappe.log_error(title="Supplier inbox auto draft failed", message=frappe.get_traceback())
        return
    doc.db_set({"purchase_receipt": basis[1], "purchase_invoice": pi.name, "status": "Draft Created"})
