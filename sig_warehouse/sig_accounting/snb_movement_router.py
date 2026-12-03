"""Bank Router API: ingestion, the routing engine, the inbox and the owner's routing actions.

The engine (bank_router/) decides; this module is permissions, locking, audit and the page's data. Nothing here
submits an accounting document.
"""
import hashlib
import json
import re
import types

import frappe
from frappe import _
from frappe.utils import flt, now_datetime
from datetime import date

from sig_warehouse.sig_accounting.bank_router import business_routes, engine, runtime
from sig_warehouse.sig_accounting.bank_router.adapters import snb
from sig_warehouse.sig_accounting.bank_router.sadad_billers import biller_name
from sig_warehouse.sig_accounting.bank_router.classify import CUSTOMER_RECEIPT, DRAFTABLE, EXPENSE_PAYMENT, SUPPLIER_PAYMENT
from sig_warehouse.sig_accounting.bank_router.text import hint_key, normalize_text

DOCTYPE = "SNB Movement Review"
COUNTERPARTY = "Bank Counterparty"
IDENTIFIER = "Bank Counterparty Identifier"
TABS = {
    "needs": ["NEEDS_YOU"],
    "drafts": ["DRAFT_READY"],
    "posted": ["POSTED"],
    "deferred": ["DEFERRED", "PENDING"],
    # Unposted supplier payments Finance parked until the supplier's invoice arrives (review_status, not engine state).
    "invoice": ["NEEDS_YOU", "DEFERRED", "PENDING"],
}
WAITING = "DEFERRED"  # review_status of a line waiting for its invoice; the engine never writes review_status
PARTY_DOCTYPES = {"Customer", "Supplier"}
PARTY_LABEL = {"Customer": "customer_name", "Supplier": "supplier_name"}
# Defaults for a party created from the router, matching what TX Manager and the existing masters use.
NEW_PARTY_DEFAULTS = {"Supplier": {"supplier_group": "Local", "supplier_type": "Company"},
                      "Customer": {"customer_group": "Commercial", "territory": "Saudi Arabia", "customer_type": "Company"}}


def _data(value):
    return frappe.parse_json(value) if isinstance(value, str) else value


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _require(permission):
    if frappe.session.user == "Guest" or not frappe.has_permission(DOCTYPE, permission):
        frappe.throw(_("You do not have permission for bank movement review."), frappe.PermissionError)


def _per_request(key, make):
    """Compute once per request: the page repeats the same lookups for every row it builds."""
    cache = getattr(frappe.local, "sig_router_cache", None)
    if cache is None:
        cache = frappe.local.sig_router_cache = {}
    if key not in cache:
        cache[key] = make()
    return cache[key]


def _settings():
    return _per_request("settings", runtime.Settings)


def _hr_owners():
    """{custody ledger: [(employee, employee_name)]} of active Employees, once per request."""
    cached = getattr(frappe.local, "sig_router_hr_owners", None)
    if cached is None:
        cached = {}
        for e in frappe.get_all("Employee", filters={"status": "Active", "company": runtime.documents.COMPANY, "custom_custody_account": ["is", "set"]},
                                fields=["name", "employee_name", "custom_custody_account"], limit_page_length=0):
            cached.setdefault(e.custom_custody_account, []).append((e.name, e.employee_name))
        frappe.local.sig_router_hr_owners = cached
    return cached


def _payee_employee(cp):
    """(employee, custody ledger, 'CONFIRMED' | 'HR' | '') for a payee: Finance's confirmed pair, else HR's owner of its ledger."""
    if not cp:
        return "", "", ""
    facts = dict(cp)
    facts["hr_owner"] = engine.hr_custody_owner(facts, _hr_owners())
    return engine.payee_employee(facts)


def _is_finance_user():
    from sig_warehouse.sig_warehouse.pc_funding import FINANCE_ROLES

    return bool(set(frappe.get_roles()).intersection(FINANCE_ROLES))


def _integration_only():
    from sig_warehouse.sig_operations.app_connections import TODOIST_OWNER
    if frappe.session.user != TODOIST_OWNER and "System Manager" not in frappe.get_roles():
        frappe.throw(_("Only the configured movement integration owner may run this."), frappe.PermissionError)


def _check_link(doctype, name):
    if name:
        frappe.get_doc(doctype, name).check_permission("read")


# ---- ingestion ---------------------------------------------------------------------------------------------
DERIVED = ("related_fee_rows", "related_main_key", "related_main_id", "category", "am_category_status", "transfer_request", "am_beneficiary_mapping")


@frappe.whitelist(methods=["POST"])
def ingest(items):
    """Import statement evidence, preserving previous decisions. Exact repeats are idempotent; changed evidence is reported, never overwritten."""
    _require("create")
    _integration_only()
    rows = _data(items)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        frappe.throw(_("Send between 1 and 100 movements per request."))
    results = []
    for item in rows:
        if not isinstance(item, dict) or not isinstance(item.get("source"), dict):
            frappe.throw(_("Invalid movement item."))
        source = item["source"]
        key = str(item.get("id") or "").strip()
        if not key or len(key) > 140 or source.get("direction") not in ("CREDIT", "DEBIT") or not source.get("event_date"):
            frappe.throw(_("Movement identity, date, and direction are required."))
        source_json = _json(source)
        if len(source_json) > 50000:
            frappe.throw(_("Movement evidence exceeds the size limit."))
        scope = str(item.get("account_scope_hash") or "").lower()
        if scope and not re.fullmatch(r"[0-9a-f]{64}", scope):
            frappe.throw(_("Invalid account scope fingerprint."))
        name = hashlib.sha256(key.encode("utf-8")).hexdigest()
        if frappe.db.exists(DOCTYPE, name):
            frappe.db.sql("SELECT name FROM `tabSNB Movement Review` WHERE name=%s FOR UPDATE", (name,))
            doc = frappe.get_doc(DOCTYPE, name)
            doc.check_permission("read")
            old_source = _data(doc.source_json) or {}
            new_source = _data(source_json)
            # The first SNB bridge imported statement rows before parser_family
            # was added to the source payload. Accept only that exact additive
            # enrichment so the deployed engine can classify fee rows; any
            # changed original evidence remains a hard conflict.
            parser_upgrade = (
                isinstance(old_source, dict) and isinstance(new_source, dict)
                and "parser_family" not in old_source and "parser_family" in new_source
                and bool(new_source.get("parser_family"))
                and {k: v for k, v in new_source.items() if k != "parser_family"} == old_source
            )
            if doc.source_key != key or (old_source != new_source and not parser_upgrade):
                results.append({"id": key, "status": "SOURCE_CONFLICT", "name": name})
                continue
            changed, scope_changed = False, False
            if parser_upgrade:
                doc.source_json = source_json
            if scope:
                if doc.account_scope_hash and doc.account_scope_hash != scope:
                    results.append({"id": key, "status": "ACCOUNT_SCOPE_CONFLICT", "name": name})
                    continue
                if not doc.account_scope_hash:
                    doc.account_scope_hash, scope_changed = scope, True
            old = _data(doc.recognition_json) or {}
            new = item.get("recognition") or {}
            for field in DERIVED:
                if field in new and old.get(field) != new[field]:
                    old[field], changed = new[field], True
            if changed:
                doc.recognition_json = _json(old)
            hint = _data(doc.erp_hint_json) or {}
            incoming = str(((item.get("erp") or {}).get("linked_doc")) or "").strip()
            current = str(hint.get("linked_doc") or "").strip()
            if current and incoming and current != incoming:
                # Am can retain an older link hint after the router already
                # recorded a different ERP link. Reconcile only when Am's
                # incoming document is exactly the movement's current ERP link
                # and that live, non-cancelled JE/PE carries this row's
                # immutable statement key. Anything less remains a conflict.
                erp_doctype = str(doc.get("erp_doctype") or "").strip()
                erp_document = str(doc.get("erp_document") or "").strip()
                statement_key = str(source.get("statement_key") or "").strip()
                marker_field = {"Journal Entry": "custom_pc_statement_key",
                                "Payment Entry": "custom_snb_idempotency_key"}.get(erp_doctype)
                linked = None
                if marker_field and incoming == erp_document and statement_key:
                    linked = frappe.db.get_value(erp_doctype, incoming,
                                                 ["docstatus", marker_field], as_dict=True)
                if (linked and int(linked.get("docstatus", 2)) in (0, 1)
                        and str(linked.get(marker_field) or "") == statement_key):
                    old_hint = dict(hint)
                    hint.update({"linked_doc": incoming, "readback_status": "NEEDS_LIVE_READBACK"})
                    doc.erp_hint_json = _json(hint)
                    doc.append("audit", {
                        "reviewer": frappe.session.user,
                        "reviewed_at": now_datetime(),
                        "previous_json": _json({"erp_hint": old_hint}),
                        "decision_json": _json({"erp_hint": hint, "statement_key": statement_key,
                                                 "reason": "verified current ERP link and statement marker"}),
                    })
                    status = "HINT_RECONCILED"
                else:
                    results.append({"id": key, "status": "HINT_CONFLICT", "name": name})
                    continue
            elif incoming and not current:
                hint.update({"linked_doc": incoming, "readback_status": "NEEDS_LIVE_READBACK"})
                doc.erp_hint_json = _json(hint)
                status = "HINT_UPDATED"
            elif changed or scope_changed or parser_upgrade:
                status = "DERIVED_UPDATED" if changed or parser_upgrade else "ACCOUNT_SCOPE_UPDATED"
            else:
                results.append({"id": key, "status": "EXISTS", "name": name})
                continue
            doc.flags.snb_router_write = True
            doc.save()
            results.append({"id": key, "status": status, "name": name})
            continue
        doc = frappe.new_doc(DOCTYPE)
        doc.update({"source_hash": name, "source_key": key, "event_date": source["event_date"],
                    "source_account_tail": str(source.get("account_tail") or "")[-4:], "account_scope_hash": scope,
                    "direction": source["direction"], "amount": flt(source.get("signed_amount")), "currency": source.get("currency") or "SAR",
                    "source_json": source_json, "recognition_json": _json(item.get("recognition") or {}),
                    "erp_hint_json": _json(item.get("erp") or {}), "review_status": "PENDING", "engine_state": "PENDING"})
        doc.flags.snb_router_write = True
        doc.insert()
        results.append({"id": key, "status": "CREATED", "name": name})
    return results


# ---- engine ------------------------------------------------------------------------------------------------
@frappe.whitelist(methods=["POST"])
def sync_counterparties(rows):
    """Seed the counterparty registry from the Am beneficiary list. Idempotent; never overwrites a filled field."""
    _integration_only()
    from sig_warehouse.sig_accounting.bank_router import seed
    rows = _data(rows)
    if not isinstance(rows, list) or len(rows) > 500:
        frappe.throw(_("Send up to 500 beneficiaries per request."))
    return seed.apply(rows)


@frappe.whitelist(methods=["POST"])
def run_engine(phase="main", start=0, limit=120, review_only=0, bank=""):
    """Route one batch of movements. The sync calls 'main' until it reports no more, then 'fees'."""
    _integration_only()
    if phase not in ("main", "fees"):
        frappe.throw(_("Unknown phase."))
    if bank not in ("", "SNB"):
        frappe.throw(_("Unknown bank."))
    return runtime.run(phase, max(0, int(start)), min(300, max(1, int(limit))), review_only=str(review_only) == "1", bank=bank)


@frappe.whitelist()
def list_links(start=0, limit=200):
    """Verified document links and explicitly rejected Am hints for Sheet Am write-back."""
    _integration_only()
    start, limit = max(0, int(start)), min(500, max(1, int(limit)))
    all_rows = frappe.get_all(DOCTYPE,
                              fields=["name", "source_key", "erp_doctype", "erp_document", "link_method", "signals_json", "candidates_json"],
                              order_by="name asc", limit_page_length=0)
    eligible = []
    for r in all_rows:
        signals = _data(r.signals_json) or {}
        candidates = _data(r.candidates_json) or {}
        rejected = sorted({str(x) for x in candidates.get("rejected", []) if str(x)})
        if r.erp_document or rejected or signals.get("am_link_rejected"):
            eligible.append((r, signals, rejected))
    page = eligible[start:start + limit]
    doc_names = {}
    for r, _, _ in page:
        if r.erp_document and r.erp_doctype in ("Payment Entry", "Journal Entry"):
            doc_names.setdefault(r.erp_doctype, set()).add(r.erp_document)
    doc_statuses = {}
    for doctype, names in doc_names.items():
        for d in frappe.get_all(doctype, filters={"name": ["in", list(names)]}, fields=["name", "docstatus"], limit_page_length=0):
            doc_statuses[(doctype, d.name)] = d.docstatus
    return {"rows": [{"source_key": r.source_key, "erp_doctype": r.erp_doctype or "", "erp_document": r.erp_document or "", "link_method": r.link_method or "",
                      "doc_status": doc_statuses.get((r.erp_doctype, r.erp_document)),
                      "am_link_rejected": bool(signals.get("am_link_rejected")), "rejected_documents": rejected}
                     for r, signals, rejected in page],
            "has_more": start + len(page) < len(eligible), "next_start": start + len(page)}


@frappe.whitelist()
def list_confirmed_party_hints(start=0, limit=200):
    """Export reviewer-created identifiers to the Am mirror; ERP remains authoritative."""
    _integration_only()
    start, limit = max(0, int(start)), min(200, max(1, int(limit)))
    ids = frappe.get_all(IDENTIFIER, filters={"source": "ROUTER"},
        fields=["name", "counterparty", "kind", "value", "normalized", "status", "modified"],
        order_by="name asc", start=start, page_length=limit)
    result = []
    for ident in ids:
        cp = frappe.db.get_value(COUNTERPARTY, ident.counterparty,
            ["name", "status", "customer", "supplier"], as_dict=True)
        if not cp or not (cp.customer or cp.supplier):
            continue
        result.append({"identity_key": ident.name, "counterparty": ident.counterparty,
            "kind": ident.kind, "value": ident.value, "normalized": ident.normalized,
            "status": ident.status if cp.status == "ACTIVE" else "REVOKED",
            "customer": cp.customer or "", "supplier": cp.supplier or "", "modified": str(ident.modified)})
    return {"rows": result, "has_more": len(ids) == limit, "next_start": start + len(ids)}


@frappe.whitelist()
def engine_status():
    _require("read")
    settings = _settings()
    visible = frappe.get_list(DOCTYPE, fields=["engine_state"], limit_page_length=0)
    counts = {}
    for row in visible:
        counts[row.engine_state] = counts.get(row.engine_state, 0) + 1
    return {"review_only_sync_version": 1, "auto_draft": settings._enabled, "auto_draft_from": str(settings._from or ""), "banks_configured": len(settings.scopes),
            "can_submit_payment_entry": bool(frappe.has_permission("Payment Entry", "submit")),
            "can_submit_journal_entry": bool(frappe.has_permission("Journal Entry", "submit")),
            "can_search_router_employees": _is_finance_user(),
            "holding_customer": bool(settings.holding_customer), "counts": counts}


@frappe.whitelist(methods=["POST"])
def preview_shadow_matches(names, requests=None, beneficiaries=None):
    """Compare proposed matches without changing routing or accounting records."""
    from sig_warehouse.sig_accounting.bank_router import evidence_shadow

    _require("read")
    if not frappe.has_permission(COUNTERPARTY, "read") or not frappe.has_permission(IDENTIFIER, "read"):
        frappe.throw(_("You need permission to read the counterparty registry."), frappe.PermissionError)
    names, requests = _data(names), _data(requests) if requests else []
    beneficiaries = _data(beneficiaries) if beneficiaries else []
    if not isinstance(names, list) or not 1 <= len(names) <= 100 or len(set(names)) != len(names):
        frappe.throw(_("Choose between 1 and 100 distinct movements."))
    if not isinstance(requests, list) or len(requests) > 1000 or any(not isinstance(r, dict) for r in requests):
        frappe.throw(_("Invalid transfer request evidence."))
    if not isinstance(beneficiaries, list) or len(beneficiaries) > 3000 or any(not isinstance(r, dict) for r in beneficiaries):
        frappe.throw(_("Invalid beneficiary evidence."))
    counterparties = frappe.get_list(COUNTERPARTY, filters={"status": "ACTIVE"},
        fields=["name", "status", "am_key", "display_name"], limit_page_length=0)
    identifiers = frappe.get_list(IDENTIFIER, filters={"status": ["in", ["ACTIVE", "SUGGESTED"]]},
        fields=["counterparty", "kind", "value", "normalized", "status"], limit_page_length=0)
    registry = evidence_shadow.build_registry(counterparties, identifiers, beneficiaries)
    movements, predictions, confirmed = [], [], []
    for name in names:
        doc = frappe.get_doc(DOCTYPE, name)
        doc.check_permission("read")
        source = _data(doc.source_json) or {}
        movements.append({"source": source})
        predictions.append(evidence_shadow.propose(source, registry))
        confirmed.append(doc.counterparty if doc.route_source == "MANUAL" else "")
    matches = evidence_shadow.compare_requests(movements, requests, registry)
    return {"rows": [{"name": name, "proposal": prediction} for name, prediction in zip(names, predictions)],
            "request_matches": matches, "score": evidence_shadow.score(predictions, confirmed)}


# ---- inbox -------------------------------------------------------------------------------------------------
def _doc_status(rows):
    """Current docstatus of every linked document, read fresh so Finance's own submits show at once."""
    by_type = {}
    for r in rows:
        if r.get("erp_document"):
            by_type.setdefault(r["erp_doctype"], set()).add(r["erp_document"])
    out = {}
    for doctype, names in by_type.items():
        if doctype not in ("Payment Entry", "Journal Entry") or not frappe.has_permission(doctype, "read"):
            continue
        for d in frappe.get_list(doctype, filters={"name": ["in", list(names)]}, fields=["name", "docstatus"], limit_page_length=0):
            out[(doctype, d.name)] = d.docstatus
    return out


def _request_supplier(doc, recognition):
    """Offer a unique, readable ERP supplier from a uniquely matched bank request."""
    if doc.direction != "DEBIT" or recognition.get("am_category_status") not in ("MATCHED", "NO_CATEGORY"):
        return ""
    request = recognition.get("transfer_request") or {}
    match = re.fullmatch(r"Supplier:\s*(.+?)\s*", str(request.get("erp_party") or ""), flags=re.I)
    if not match or not frappe.has_permission("Supplier", "read"):
        return ""
    value = match.group(1).strip()
    if not value:
        return ""
    rows = frappe.get_list("Supplier", filters={"disabled": 0},
        or_filters={"name": ["=", value], "supplier_name": ["=", value]},
        fields=["name"], page_length=2)
    return rows[0]["name"] if len(rows) == 1 else ""


def _purpose_default(cp, category):
    """A purpose-specific choice must not leak into another purpose."""
    defaults = _data((cp or {}).get("purpose_defaults_json")) or {}
    if not isinstance(defaults, dict):
        defaults = {}
    value = defaults.get(category, "") if category else ((cp or {}).get("default_treatment") or "")
    return str(value.get("treatment") or "") if isinstance(value, dict) else value


def _bill_owner(signals):
    """The Employee whose iqama number is this SADAD bill's account, when ERP holds it and the user may read it."""
    bill = str((signals or {}).get("bill_account") or "")
    if str((signals or {}).get("biller_code") or "").zfill(3) != "090" or not re.fullmatch(r"\d{10}", bill) or not frappe.has_permission("Employee", "read"):
        return None
    rows = frappe.get_list("Employee", filters={"custom_iqama_number": bill, "status": "Active", "company": runtime.documents.COMPANY},
                           fields=["name", "employee_name"], page_length=2)
    return {"employee": rows[0]["name"], "name": rows[0]["employee_name"]} if len(rows) == 1 else None


def _display_signals(source, signals):
    """Fill display-only SADAD metadata for older rows without rewriting them."""
    result = dict(signals or {})
    if not _is_sadad(source):
        return result
    parsed = snb.parse(source)
    if not result.get("biller_code") and parsed.get("biller_code"):
        result["biller_code"] = parsed["biller_code"]
    if (not result.get("bill_account") and parsed.get("bill_account")
            and str(result.get("biller_code") or "").zfill(3) == str(parsed.get("biller_code") or "").zfill(3)):
        result["bill_account"] = parsed["bill_account"]
    if result.get("biller_code"):
        result["biller_name"] = biller_name(result["biller_code"]) or result.get("biller_name") or ""
    return result


def _mapped_custody(mapping):
    """The Employee and custody account Sheet Am names for this payee, verified: one enabled account, one active Employee owns it."""
    if not frappe.has_permission("Account", "read") or not frappe.has_permission("Employee", "read"):
        return None
    match = re.fullmatch(r"Employee:\s*([^|]+?)\s*\|\s*(\d+)\s*", str((mapping or {}).get("erp_party") or ""), re.I)
    if not match:
        return None
    accounts = frappe.get_list("Account", filters={"account_number": match.group(2), "company": runtime.documents.COMPANY,
        "disabled": 0, "is_group": 0}, fields=["name"], page_length=2)
    if len(accounts) != 1:
        return None
    employees = frappe.get_list("Employee", filters={"custom_custody_account": accounts[0]["name"], "status": "Active",
        "company": runtime.documents.COMPANY}, fields=["name", "employee_name"], page_length=2)
    if len(employees) != 1:
        return None
    return {"employee": employees[0]["name"], "name": employees[0]["employee_name"], "account": accounts[0]["name"], "label": match.group(1)}


def _verified_payee_custody(mapping, am_key):
    """The payee's Employee and custody ledger, only when Sheet Am's exact beneficiary is this counterparty and the name agrees.

    A Latin name must agree with the Employee. An Arabic label cannot be compared with the English name, so the custody
    account number (one active Employee owns it) is the identity in that case.
    """
    mapping = mapping or {}
    if mapping.get("source") != "Sheet Am matched beneficiary":
        return None
    if not mapping.get("beneficiary_key") or mapping["beneficiary_key"] != am_key:
        return None
    found = _mapped_custody(mapping)
    if not found:
        return None
    if normalize_text(found["name"]) != normalize_text(found["label"]) and not re.search(r"[؀-ۿ]", found["label"]):
        return None
    return {"employee": found["employee"], "name": found["name"], "account": found["account"]}


def _suggest_pc_employee(doc, mapping, cp):
    """Suggest the verified payee Employee for a petty cash line."""
    if doc.kind != "PETTY_CASH" or not cp:
        return None
    return _verified_payee_custody(mapping, cp.get("am_key"))


def _expense_account_allowed(details, account, custody=None, sadad=False, bank_gl=""):
    """Any enabled, non-group account of this company that a simple Journal Entry can take: expense, custody, advances, other banks,
    liabilities. Not the movement's own bank account, and not a receivable or payable ledger (those need a party: use a Payment Entry)."""
    if not details or details.get("is_group") or details.get("disabled") or details.get("company") != runtime.documents.COMPANY:
        return False
    if bank_gl and account == bank_gl:
        return False
    return details.get("account_type") not in ("Receivable", "Payable")


def _payee_label(mapping, cp):
    """Sheet Am's party label for this payee: the matched beneficiary on the line, else the label stored on the payee record."""
    mapping = mapping or {}
    if (mapping.get("source") == "Sheet Am matched beneficiary" and mapping.get("erp_party") and cp
            and mapping.get("beneficiary_key") and mapping.get("beneficiary_key") == cp.get("am_key")):
        return str(mapping["erp_party"])
    return str((cp or {}).get("am_party") or "")


def _company_use_ledger(label):
    """A custody ledger (under 1322) that Sheet Am names for this payee and that no active Employee owns: a company-use account."""
    match = re.fullmatch(r"Employee:\s*([^|]+?)\s*\|\s*(\d+)\s*", str(label or ""), re.I)
    if not match or not frappe.has_permission("Account", "read") or not frappe.has_permission("Employee", "read"):
        return None
    rows = frappe.get_list("Account", filters={"account_number": match.group(2), "company": runtime.documents.COMPANY, "disabled": 0,
                                               "is_group": 0, "root_type": "Asset"}, fields=["name"], page_length=2)
    if len(rows) != 1:
        return None
    if frappe.get_list("Employee", filters={"custom_custody_account": rows[0]["name"], "status": "Active"}, fields=["name"], page_length=1):
        return None
    try:
        _verified_custody_account(rows[0]["name"])
    except Exception:
        return None
    return {"employee": "", "name": match.group(1), "account": rows[0]["name"], "company_use": True}


def _label_custody(mapping, cp):
    """The payee's custody ledger from Sheet Am's label, verified in ERP: an Employee's own ledger, or a company-use ledger."""
    label = _payee_label(mapping, cp)
    if not label or not cp:
        return None
    synthetic = {"source": "Sheet Am matched beneficiary", "beneficiary_key": cp.get("am_key"), "erp_party": label}
    return _verified_payee_custody(synthetic, cp.get("am_key")) or _company_use_ledger(label)


def _purpose_account(category):
    """The account a purpose that is not an expense goes to (salary advance, salaries), as a real ERP account name."""
    return _per_request(("purpose_account", str(category or "").upper()), lambda: _purpose_account_lookup(category))


def _purpose_account_lookup(category):
    number = getattr(getattr(runtime, "engine", None), "PURPOSE_ACCOUNT_NUMBERS", {}).get(str(category or "").upper())
    if not number or not frappe.has_permission("Account", "read"):
        return ""
    rows = frappe.get_list("Account", filters={"account_number": number, "company": runtime.documents.COMPANY, "disabled": 0, "is_group": 0},
                           fields=["name"], page_length=2)
    return rows[0]["name"] if len(rows) == 1 else ""


def _bank_gl(doc):
    try:
        return _settings().scopes.get(doc.get("account_scope_hash") or "", "")
    except Exception:
        return ""


def _business_route_suggestion(doc, cp, source, signals, category, statuses, custody_choice=None):
    memories = []
    can_read_cp = bool(cp and cp.get("status") == "ACTIVE" and frappe.has_permission(COUNTERPARTY, "read", cp.get("name")))
    if can_read_cp:
        for row in frappe.get_doc(COUNTERPARTY, cp.get("name")).get("confirmed_routes") or []:
            if row.account and not frappe.has_permission("Account", "read", row.account):
                continue
            if row.party and (row.party_type not in PARTY_DOCTYPES or not frappe.has_permission(row.party_type, "read", row.party)):
                continue
            memories.append({"confirmed": bool(row.confirmed_by), "purpose": row.purpose or "",
                             "route": row.route, "direction": row.direction, "account": row.account or "",
                             "party_type": row.party_type or "", "party": row.party or "", "petty_cash": row.petty_cash})
    doc_status = statuses.get((doc.erp_doctype, doc.erp_document))
    movement = {"direction": doc.direction, "category": category,
                "erp_document": doc.erp_document if doc_status in (0, 1) else "",
                "paired_transfer": signals.get("paired_transfer"),
                "is_tawal": doc.kind == "SPECIALIST" and can_read_cp and cp.get("handler") == "TAWAL",
                "is_sadad": _is_sadad(source), "biller_account": signals.get("biller_account") or ""}
    permitted_cp = dict(cp or {}) if can_read_cp else {}
    if permitted_cp.get("employee") and not frappe.has_permission("Employee", "read", permitted_cp["employee"]):
        permitted_cp["employee"] = ""
    for party_type in PARTY_DOCTYPES:
        field = party_type.lower()
        if permitted_cp.get(field) and not frappe.has_permission(party_type, "read", permitted_cp[field]):
            permitted_cp[field] = ""
    if permitted_cp.get("custody_account") and not frappe.has_permission("Account", "read", permitted_cp["custody_account"]):
        permitted_cp["custody_account"] = ""
    if custody_choice and custody_choice.get("company_use"):
        permitted_cp["company_ledger"] = custody_choice.get("account") or ""
    return business_routes.resolve_route(movement, permitted_cp, memories)


def _payload(doc, fees=None, statuses=None):
    source = _data(doc.source_json) or {}
    recognition = _data(doc.recognition_json) or {}
    signals = _display_signals(source, _data(doc.signals_json) or {})
    statuses = statuses or {}
    mapping = recognition.get("am_beneficiary_mapping") or {}
    cp = frappe.db.get_value(COUNTERPARTY, doc.counterparty, ["name", "status", "display_name", "customer", "supplier", "employee", "custody_account", "handler", "am_key", "am_party", "default_treatment", "purpose_defaults_json", "category"], as_dict=True) if doc.counterparty else None
    # One payee suggested by its name (not yet confirmed): shown, and taken as the payee when Finance routes the line.
    suggested_cp = None
    offered = (_data(doc.candidates_json) or {}).get("counterparties", [])
    if not cp and len(offered) == 1:
        suggested_cp = frappe.db.get_value(COUNTERPARTY, offered[0], ["name", "status", "display_name", "customer", "supplier", "employee", "custody_account", "am_key", "am_party", "default_treatment", "purpose_defaults_json", "category"], as_dict=True)
        if suggested_cp and suggested_cp.get("status") != "ACTIVE":
            suggested_cp = None
    payee_cp = cp or suggested_cp
    supply_types = _supply_types() if doc.direction == "DEBIT" and doc.kind in ("UNKNOWN", "SUPPLIER_PAYMENT", "EXPENSE_PAYMENT", "EMPLOYEE") else []
    party_type = "Customer" if doc.direction == "CREDIT" else ("Customer" if (payee_cp or {}).get("customer") and not (payee_cp or {}).get("supplier") else "Supplier")
    party = (payee_cp or {}).get(party_type.lower()) or ""
    if party and (not frappe.has_permission(party_type, "read", party) or frappe.db.get_value(party_type, party, "disabled")):
        party = ""
    employee, custody, employee_source = _payee_employee(cp)
    if employee and not ((doc.kind == "PETTY_CASH" and _is_finance_user())
                         or frappe.has_permission("Employee", "read", employee)):
        employee = ""
    employee_name = frappe.db.get_value("Employee", employee, "employee_name") or "" if employee else ""
    custody = custody if employee else ""
    employee_source = employee_source if employee else ""
    if custody and not frappe.has_permission("Account", "read", custody):
        custody = ""
    category = recognition.get("category") if recognition.get("am_category_status") == "MATCHED" else ""
    if recognition.get("finance_petty_cash") is True:
        category = "XXPC"
    elif recognition.get("finance_petty_cash") is False and category == "XXPC":
        category = ""
    pc_suggestion = _suggest_pc_employee(doc, mapping, cp) if not employee and category == "XXPC" else None
    purpose_default = _purpose_default(cp, category)
    custody_choice = _label_custody(mapping, payee_cp) if doc.direction == "DEBIT" and doc.kind in ("UNKNOWN", "EXPENSE_PAYMENT", "EMPLOYEE", "SUPPLIER_PAYMENT") else None
    bank_account = _bank_gl(doc)
    if bank_account and not frappe.has_permission("Account", "read", bank_account):
        bank_account = ""
    request_supplier = _request_supplier(doc, recognition)
    candidate_parties = [request_supplier] if request_supplier else []
    for candidate in (_data(doc.candidates_json) or {}).get("counterparties", []):
        candidate_party = frappe.db.get_value(COUNTERPARTY, candidate, party_type.lower())
        if candidate_party and frappe.has_permission(party_type, "read", candidate_party):
            candidate_parties.append(candidate_party)
    return {
        "name": doc.name, "modified": str(doc.modified), "event_date": str(doc.event_date), "amount": flt(doc.amount), "currency": doc.currency,
        "company": runtime.documents.COMPANY, "account_tail": doc.source_account_tail, "bank": str(source.get("bank") or "SNB"), "direction": doc.direction,
        "bank_account": bank_account,
        "is_sadad": _is_sadad(source),
        "business_route_suggestion": _business_route_suggestion(doc, cp, source, signals, category, statuses, custody_choice),
        "engine_state": doc.engine_state, "decision_type": doc.decision_type or "", "kind": doc.kind or "",
        "business_route": doc.get("business_route") or "", "business_purpose": doc.get("business_purpose") or "",
        "accounting_treatment": doc.accounting_treatment or "", "accounting_account": doc.accounting_account or "",
        "counterparty": doc.counterparty or "", "counterparty_name": (cp or {}).get("display_name") or "",
        "linked_party_type": party_type if party else "", "linked_party": party, "suggested_parties": sorted(set(candidate_parties)),
        "pc_employee": employee, "pc_employee_name": employee_name, "pc_custody_account": custody, "pc_employee_source": employee_source,
        "pc_employee_suggestion": pc_suggestion,
        "supply_types": supply_types, "supply_type": doc.get("supply_type") or _suggest_supply(supply_types, category, cp),
        "supply_threshold": SUPPLY_THRESHOLD, "bill_owner": _bill_owner(signals) if signals.get("bill_account") else None,
        "account_choices": _account_choices(signals.get("biller_code")) if doc.direction == "DEBIT" else [],
        "custody_choice": custody_choice,
        "purpose_account": _purpose_account(category) if doc.direction == "DEBIT" else "",
        "suggested_counterparty": ({"name": suggested_cp["name"], "display_name": suggested_cp.get("display_name") or "",
                                    "label": suggested_cp.get("am_party") or ""} if suggested_cp else None),
        "am_party": (payee_cp or {}).get("am_party") or "",
        "purpose_default_treatment": purpose_default,
        "request_supplier": request_supplier, "request_supplier_conflict": bool(party and request_supplier and party != request_supplier),
        "payment_reference_doctype": doc.get("payment_reference_doctype") or "",
        "payment_reference": doc.get("payment_reference") or "",
        "display_name": (signals.get("display_name") or engine.beneficiary_name(mapping))[:140],
        "route_source": doc.route_source or "", "erp_doctype": doc.erp_doctype or "", "erp_document": doc.erp_document or "",
        "doc_status": statuses.get((doc.erp_doctype, doc.erp_document)), "link_method": doc.link_method or "",
        "category": category,
        "transfer_request": recognition.get("transfer_request") or {},
        "signals": signals, "candidates": _data(doc.candidates_json) or {}, "reference": source.get("reference", ""),
        "narrative": "\n".join(str(source.get(k) or "") for k in ("transaction_description", "detail_description", "extra_description", "remarks") if source.get(k)),
        "fees": fees or [], "notes": doc.notes or "", "parent_movement": doc.parent_movement or "",
        "waiting_for_invoice": doc.get("review_status") == WAITING,
    }


def _fees_for(names):
    if not names:
        return {}
    out = {}
    for r in frappe.get_list(DOCTYPE, filters={"parent_movement": ["in", names]},
                             fields=["name", "parent_movement", "amount", "source_json", "erp_doctype", "erp_document"], limit_page_length=0):
        family = (_data(r.source_json) or {}).get("parser_family", "")
        out.setdefault(r.parent_movement, []).append({"name": r.name, "amount": flt(r.amount), "family": family,
                                                      "erp_doctype": r.erp_doctype or "", "erp_document": r.erp_document or ""})
    return out


def _validate_fee_accounts(settings, fees):
    """Verify each observed fee and VAT row has its configured posting account."""
    for fee in fees:
        account = settings.vat_account if fee.get("family") == "FEE_VAT" else settings.fee_account
        if not account:
            frappe.throw(_("Configure the bank fee and VAT accounts before creating this entry."))
        _check_link("Account", account)
        details = frappe.db.get_value("Account", account, ["company", "is_group", "disabled"], as_dict=True)
        if not details or details.company != runtime.documents.COMPANY or details.is_group or details.disabled:
            frappe.throw(_("A configured fee or VAT account is not available for this company."))


# TX Manager purpose code -> the supply type (a row of Bank Router Settings > categories) it suggests.
PURPOSE_SUPPLY = {"XXMR": "MATERIAL_SUPPLY", "XXMT": "MAINTENANCE", "XXSC": "CONTRACTING", "XXLG": "LOGISTICS"}
SUPPLY_THRESHOLD = 20000  # SAR, VAT included: a supplier payment above this should rest on a Purchase Order


def _supply_types():
    """The configured types of supply: [{code, label, account}]."""
    settings = frappe.get_cached_doc(runtime.SETTINGS)
    return [{"code": str(r.code).upper(), "label": r.label or str(r.code), "account": r.expense_account or ""}
            for r in settings.categories or [] if r.code]


def _suggest_supply(types, category, cp):
    """The purpose TX Manager recorded wins; the payee's usual type is the fallback."""
    codes = {t["code"] for t in types}
    defaults = _data((cp or {}).get("purpose_defaults_json")) or {}
    remembered = defaults.get(str(category or "").upper(), {}) if isinstance(defaults, dict) else {}
    remembered_supply = remembered.get("supply_type", "") if isinstance(remembered, dict) else ""
    if remembered_supply in codes:
        return remembered_supply
    code = PURPOSE_SUPPLY.get(str(category or "").upper(), "")
    if code in codes:
        return code
    usual = str((cp or {}).get("category") or "").upper()
    return usual if usual in codes else ""


# Billers whose payments are government fees. The card lists these accounts for Finance to choose from; it never picks one.
GOVERNMENT_FEE_ACCOUNTS = ["5155", "530", "5145", "533", "539", "524"]
FEE_BILLERS = {"090": GOVERNMENT_FEE_ACCOUNTS, "093": GOVERNMENT_FEE_ACCOUNTS, "050": GOVERNMENT_FEE_ACCOUNTS,
               "234": GOVERNMENT_FEE_ACCOUNTS, "259": GOVERNMENT_FEE_ACCOUNTS, "255": GOVERNMENT_FEE_ACCOUNTS, "060": ["531"]}


def _account_choices(biller_code):
    """Expense accounts Finance may choose for this biller, in the owner's order, as real ERP account names."""
    return _per_request(("account_choices", str(biller_code or "")), lambda: _account_choices_lookup(biller_code))


def _account_choices_lookup(biller_code):
    numbers = FEE_BILLERS.get(str(biller_code or ""), [])
    if not numbers or not frappe.has_permission("Account", "read"):
        return []
    rows = frappe.get_list("Account", filters={"account_number": ["in", numbers], "company": runtime.documents.COMPANY, "disabled": 0,
                                                "is_group": 0, "root_type": "Expense"}, fields=["name", "account_number"], page_length=20)
    by_number = {str(r["account_number"]): r["name"] for r in rows}
    return [by_number[n] for n in numbers if n in by_number]


KIND_GROUPS = {
    "UNCLASSIFIED": ["UNKNOWN"],
    "PETTY_CASH": ["PETTY_CASH"],
    "RECEIPTS": ["CUSTOMER_RECEIPT"],
    "OWN_TRANSFER": ["OWN_TRANSFER"],
    "SUPPLIER": ["SUPPLIER_PAYMENT", "EXPENSE_PAYMENT"],
    "OTHER": ["EMPLOYEE", "SPECIALIST", "OTHER", "BANK_CHARGE"],
}

def _is_sadad(source):
    return str((_data(source) or {}).get("parser_family") or "").upper() == "SADAD"


def _shown_in_tab(tab, kind, parent_movement, engine_state=None, review_status=None):
    """Fees are shown under their main line, never as lines of their own. A line waiting for its invoice shows only there."""
    if kind == "BANK_CHARGE" and (tab in ("deferred", "invoice") or parent_movement):
        return False
    if engine_state is not None and engine_state not in TABS[tab]:
        return False
    if tab in ("needs", "deferred", "invoice") and review_status is not None and (review_status == WAITING) != (tab == "invoice"):
        return False
    return True


@frappe.whitelist()
def list_inbox(tab="needs", bank="ALL", search="", start=0, limit=50, kind_group="ALL", from_date="", to_date=""):
    _require("read")
    if tab not in TABS:
        frappe.throw(_("Unknown tab."))
    start, limit = max(0, int(start)), min(100, max(1, int(limit)))
    if bank not in ("ALL", "SNB", "ALINMA"):
        frappe.throw(_("Unknown bank."))
    if kind_group not in ("ALL", "SADAD") and kind_group not in KIND_GROUPS:
        frappe.throw(_("Unknown type."))
    date_range = _router_date_range(from_date, to_date)
    confirmations = _confirmation_candidates(bank, search)
    if date_range:
        confirmations = [(doc, candidate) for doc, candidate in confirmations if date_range[0] <= date.fromisoformat(str(doc.event_date)[:10]) <= date_range[1]]
    confirmation_names = set()
    for candidate_doc, candidate in confirmations:
        confirmation_names.add(candidate_doc.name)
        if candidate["kind"] == "own_transfer":
            pair = (_data(candidate_doc.signals_json) or {}).get("paired_transfer") or {}
            if pair.get("name"):
                confirmation_names.add(pair["name"])
    confirmation_names = sorted(confirmation_names)
    filters = {"engine_state": ["in", TABS[tab]]}
    if date_range:
        filters["event_date"] = ["between", date_range]
    if confirmation_names:
        filters["name"] = ["not in", confirmation_names]
    if bank != "ALL":
        filters["source_key"] = ["like", bank + "-%"]
    if tab in ("deferred", "invoice"):
        filters["kind"] = ["!=", "BANK_CHARGE"]
    if tab == "invoice":
        filters["review_status"] = WAITING
    elif tab in ("needs", "deferred"):
        filters["review_status"] = ["!=", WAITING]
    if kind_group == "SADAD":
        filters["source_json"] = ["like", '%"parser_family":"SADAD"%']
    elif kind_group != "ALL":
        filters["kind"] = ["in", KIND_GROUPS[kind_group]]
    or_filters = None
    term = str(search or "").strip()
    if term:
        like = f"%{term}%"
        or_filters = [["source_json", "like", like], ["erp_document", "like", like], ["counterparty", "like", like]]
    rows = frappe.get_list(DOCTYPE, filters=filters, or_filters=or_filters, fields=["name"], order_by="event_date desc, name asc",
                           start=start, page_length=limit)
    # The same rule as the counts: fee rows never appear as lines of their own, whatever type filter is set.
    docs = [d for d in (frappe.get_doc(DOCTYPE, r.name) for r in rows) if _shown_in_tab(tab, d.kind, d.parent_movement)]
    fees = _fees_for([d.name for d in docs])
    statuses = _doc_status([{"erp_doctype": d.erp_doctype, "erp_document": d.erp_document} for d in docs] +
                           [{"erp_doctype": f["erp_doctype"], "erp_document": f["erp_document"]} for v in fees.values() for f in v])
    items = []
    for d in docs:
        d.check_permission("read")
        p = _payload(d, [{**f, "doc_status": statuses.get((f["erp_doctype"], f["erp_document"]))} for f in fees.get(d.name, [])], statuses)
        if bank == "ALL" or p["bank"].upper() == bank:
            items.append(p)
    count_filters = {}
    if date_range:
        count_filters["event_date"] = ["between", date_range]
    if confirmation_names:
        count_filters["name"] = ["not in", confirmation_names]
    if bank != "ALL":
        count_filters["source_key"] = ["like", bank + "-%"]
    visible = frappe.get_list(DOCTYPE, filters=count_filters, or_filters=or_filters, fields=["engine_state", "kind", "parent_movement", "source_json", "review_status"], limit_page_length=0)
    counts = {tab_name: sum(1 for row in visible if _shown_in_tab(tab_name, row.kind, row.parent_movement, row.engine_state, getattr(row, "review_status", None)))
              for tab_name in TABS}
    counts["confirm"] = len(confirmations)
    kind_counts = {"ALL": counts[tab]}
    for group, kinds in KIND_GROUPS.items():
        kind_counts[group] = sum(1 for row in visible if row.kind in kinds and _shown_in_tab(tab, row.kind, row.parent_movement, row.engine_state, getattr(row, "review_status", None)))
    kind_counts["SADAD"] = sum(1 for row in visible if _is_sadad(row.source_json) and _shown_in_tab(tab, row.kind, row.parent_movement, row.engine_state, getattr(row, "review_status", None)))
    return {"items": items, "counts": counts, "kind_counts": kind_counts, "has_more": len(rows) == limit, "next_start": start + len(rows)}


@frappe.whitelist()
def get_movement(name):
    _require("read")
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("read")
    fees = _fees_for([name])
    statuses = _doc_status([{"erp_doctype": doc.erp_doctype, "erp_document": doc.erp_document}] +
                           [{"erp_doctype": f["erp_doctype"], "erp_document": f["erp_document"]} for f in fees.get(name, [])])
    return _payload(doc, [{**f, "doc_status": statuses.get((f["erp_doctype"], f["erp_document"]))} for f in fees.get(name, [])], statuses)


def _confirmation_candidate(doc, settings):
    # A line whose ERP document may already exist (the engine offers it to pick) is linked, never drafted again.
    if doc.erp_document or doc.parent_movement or doc.get("decision_type") == "PICK_DOCUMENT":
        return None
    signals = _data(doc.signals_json) or {}
    pair = signals.get("paired_transfer") or {}
    if doc.kind == "OWN_TRANSFER" and pair.get("primary") and pair.get("name"):
        if not frappe.db.exists(DOCTYPE, pair["name"]) or not frappe.has_permission(DOCTYPE, "read", pair["name"]):
            return None
        other = frappe.get_doc(DOCTYPE, pair["name"])
        other.check_permission("read")
        first_account = settings.scopes.get(doc.account_scope_hash or "")
        other_account = settings.scopes.get(other.account_scope_hash or "")
        other_pair = (_data(other.signals_json) or {}).get("paired_transfer") or {}
        if (other.erp_document or other.get("decision_type") == "PICK_DOCUMENT" or not first_account or not other_account or first_account == other_account
                or other_pair.get("name") != doc.name or {doc.direction, other.direction} != {"DEBIT", "CREDIT"}
                or doc.currency != other.currency or abs(abs(flt(doc.amount)) - abs(flt(other.amount))) > 0.005):
            return None
        if not frappe.has_permission("Account", "read", first_account) or not frappe.has_permission("Account", "read", other_account):
            return None
        _check_link("Account", first_account)
        _check_link("Account", other_account)
        debit, credit = (other_account, first_account) if doc.direction == "DEBIT" else (first_account, other_account)
        return {"kind": "own_transfer", "accounts": [first_account, other_account], "debit": debit, "credit": credit,
                "fee_parent": doc.name if doc.direction == "DEBIT" else other.name}
    source = _data(doc.source_json) or {}
    if doc.direction == "DEBIT" and _is_sadad(source):
        account = settings.billers.get(str(signals.get("biller_code") or ""))
        bank = settings.scopes.get(doc.account_scope_hash or "")
        if account and bank:
            if not frappe.has_permission("Account", "read", account) or not frappe.has_permission("Account", "read", bank):
                return None
            _check_link("Account", account)
            _check_link("Account", bank)
            return {"kind": "bill", "accounts": [account, bank], "account": account, "debit": account, "credit": bank,
                    "fee_parent": doc.name}
    if (doc.direction == "DEBIT" and doc.kind in ("UNKNOWN", "SUPPLIER_PAYMENT", "EXPENSE_PAYMENT", "EMPLOYEE")
            and doc.get("counterparty") and doc.get("decision_type") != "PICK_DOCUMENT"
            and frappe.has_permission(COUNTERPARTY, "read", doc.counterparty)):
        cp = frappe.get_doc(COUNTERPARTY, doc.counterparty)
        if cp.get("status") != "ACTIVE":
            return None
        recognition = _data(doc.recognition_json) or {}
        category = recognition.get("category") if recognition.get("am_category_status") == "MATCHED" else ""
        memories = [{"confirmed": bool(row.confirmed_by), "purpose": row.purpose or "", "route": row.route,
                     "direction": row.direction, "account": row.account or "", "party": row.party or "",
                     "party_type": row.party_type or "", "petty_cash": row.petty_cash}
                    for row in cp.get("confirmed_routes") or []]
        suggestion = business_routes.resolve_route({"direction": doc.direction, "category": category}, {}, memories)
        route, account = suggestion.get("route"), suggestion.get("account")
        bank = settings.scopes.get(doc.account_scope_hash or "")
        if (route in ("own_ledger", "bank_service") and account and bank and account != bank
                and "confirmed_memory" in suggestion.get("evidence", [])
                and frappe.has_permission("Account", "read", account) and frappe.has_permission("Account", "read", bank)):
            _check_link("Account", account)
            _check_link("Account", bank)
            return {"kind": route, "account": account, "debit": account, "credit": bank,
                    "fee_parent": doc.name}
    return None


def _confirmation_fees(candidate, settings):
    fees = _fees_for([candidate["fee_parent"]]).get(candidate["fee_parent"], [])
    result = []
    for fee in fees:
        account = settings.vat_account if fee.get("family") == "FEE_VAT" else settings.fee_account
        if account and not frappe.has_permission("Account", "read", account):
            account = ""
        result.append({"account": account or "", "family": fee.get("family"), "amount": fee.get("amount")})
    return result


CONFIRM_FIELDS = ["name", "kind", "direction", "amount", "currency", "event_date", "account_scope_hash", "counterparty",
                  "decision_type", "erp_document", "parent_movement", "source_json", "signals_json", "recognition_json"]


def _confirmation_candidates(bank, search):
    # Only unlinked lines that are not fee rows and not waiting on a document pick can be offered, so the query says so:
    # the page used to open every queued movement (about 950 full documents) on each load just to reject most of them.
    filters = {"engine_state": ["in", ["NEEDS_YOU", "DEFERRED", "PENDING"]], "erp_document": ["is", "not set"],
               "parent_movement": ["is", "not set"], "decision_type": ["not in", ["PICK_DOCUMENT"]]}
    if bank != "ALL":
        filters["source_key"] = ["like", bank + "-%"]
    term = str(search or "").strip()
    or_filters = [["source_json", "like", f"%{term}%"], ["counterparty", "like", f"%{term}%"]] if term else None
    rows = frappe.get_list(DOCTYPE, filters=filters, or_filters=or_filters, fields=CONFIRM_FIELDS,
                           order_by="event_date desc, name asc", limit_page_length=0)
    settings, candidates, seen = _settings(), [], set()
    for doc in rows:
        candidate = _confirmation_candidate(doc, settings)
        if not candidate and doc.kind == "OWN_TRANSFER":
            pair = (_data(doc.signals_json) or {}).get("paired_transfer") or {}
            other_name = pair.get("name") if not pair.get("primary") else ""
            if other_name and frappe.db.exists(DOCTYPE, other_name) and frappe.has_permission(DOCTYPE, "read", other_name):
                primary = frappe.get_doc(DOCTYPE, other_name)
                primary.check_permission("read")
                candidate = _confirmation_candidate(primary, settings)
                if candidate:
                    doc = primary
        if candidate and doc.name not in seen:
            candidates.append((doc, candidate))
            seen.add(doc.name)
    return candidates


def _router_date_range(from_date, to_date):
    if not from_date and not to_date:
        return None
    if not from_date or not to_date:
        frappe.throw(_("Choose both dates."))
    try:
        start, end = date.fromisoformat(str(from_date)), date.fromisoformat(str(to_date))
    except (TypeError, ValueError):
        frappe.throw(_("Choose valid dates."))
    if start > end:
        frappe.throw(_("The start date must be before the end date."))
    return [start, end]


@frappe.whitelist()
def list_confirmation_queue(bank="ALL", search="", start=0, limit=50, from_date="", to_date=""):
    """List configured bills and uniquely paired transfers for operator review."""
    _require("read")
    if bank not in ("ALL", "SNB", "ALINMA"):
        frappe.throw(_("Unknown bank."))
    start, limit = max(0, int(start)), min(100, max(1, int(limit)))
    candidates = _confirmation_candidates(bank, search)
    date_range = _router_date_range(from_date, to_date)
    if date_range:
        candidates = [(doc, candidate) for doc, candidate in candidates if date_range[0] <= date.fromisoformat(str(doc.event_date)[:10]) <= date_range[1]]
    selected = candidates[start:start + limit]
    fees = _fees_for(list({candidate["fee_parent"] for _, candidate in selected}))
    settings = _settings()
    items = []
    for doc, candidate in selected:
        candidate["fee_accounts"] = _confirmation_fees(candidate, settings)
        doc = frappe.get_doc(DOCTYPE, doc.name)
        doc.check_permission("read")
        item = _payload(doc, fees.get(candidate["fee_parent"], []), {})
        item["confirmation"] = candidate
        items.append(item)
    return {"items": items, "count": len(candidates), "has_more": start + limit < len(candidates),
            "next_start": start + len(selected)}


# ---- parties and accounts ----------------------------------------------------------------------------------
@frappe.whitelist()
def search_parties(doctype, query=""):
    _require("read")
    if doctype not in PARTY_DOCTYPES or not frappe.has_permission(doctype, "read"):
        frappe.throw(_("You do not have permission to search this party type."), frappe.PermissionError)
    term = str(query or "").strip()
    if len(term) < 2:
        return []
    field = PARTY_LABEL[doctype]
    rows = frappe.get_list(doctype, filters={"disabled": 0}, or_filters={"name": ["like", f"%{term}%"], field: ["like", f"%{term}%"]},
                           fields=["name", field], order_by=f"{field} asc", page_length=30)
    return [{"name": r.name, "label": f"{r.get(field) or r.name} · {r.name}"} for r in rows]


@frappe.whitelist()
def search_expense_accounts(query=""):
    _require("read")
    term = str(query or "").strip()
    if len(term) < 1:
        return []
    rows = frappe.get_list("Account", filters={"root_type": "Expense", "is_group": 0, "disabled": 0, "company": runtime.documents.COMPANY},
                           or_filters={"name": ["like", f"%{term}%"], "account_number": ["like", f"{term}%"]},
                           fields=["name"], order_by="account_number asc", page_length=30)
    return [{"name": r.name, "label": r.name} for r in rows]


def _open_supplier_documents(supplier, amount, getter):
    """Open invoices, open orders and receipts waiting to be billed for one supplier, with the ones equal to `amount` marked.

    A Purchase Receipt cannot be paid directly: it is shown as a hint, and the invoice is made from it first.
    """
    amount = abs(float(amount or 0))
    common = {"supplier": supplier, "docstatus": 1, "company": runtime.documents.COMPANY}
    restricted = []
    raw_getter = getter

    def getter(doctype, **kwargs):  # a role without read on a document type sees nothing of it, and is told so
        try:
            return raw_getter(doctype, **kwargs)
        except frappe.PermissionError:
            restricted.append(doctype)
            return []
    invoices = getter("Purchase Invoice", filters={**common, "outstanding_amount": [">", 0], "currency": "SAR"},
                      fields=["name", "bill_no", "posting_date", "grand_total", "outstanding_amount"], order_by="posting_date desc", page_length=30)
    orders = getter("Purchase Order", filters={**common, "status": ["in", ["To Receive and Bill", "To Bill", "To Receive"]], "currency": "SAR"},
                    fields=["name", "transaction_date", "grand_total", "advance_paid"], order_by="transaction_date desc", page_length=30)
    receipts = getter("Purchase Receipt", filters={**common, "status": "To Bill"},
                      fields=["name", "posting_date", "grand_total"], order_by="posting_date desc", page_length=30)

    def mark(value):
        return abs(float(value or 0) - amount) <= 0.5
    return {
        "invoices": [{"doctype": "Purchase Invoice", "name": r["name"], "bill_no": r.get("bill_no") or "", "date": str(r["posting_date"]),
                      "total": r["grand_total"], "open": r["outstanding_amount"], "exact": mark(r["outstanding_amount"])} for r in invoices],
        "orders": [{"doctype": "Purchase Order", "name": r["name"], "date": str(r["transaction_date"]), "total": r["grand_total"],
                    "open": float(r["grand_total"] or 0) - float(r.get("advance_paid") or 0),
                    "exact": mark(float(r["grand_total"] or 0) - float(r.get("advance_paid") or 0))} for r in orders],
        "receipts": [{"doctype": "Purchase Receipt", "name": r["name"], "date": str(r["posting_date"]), "total": r["grand_total"],
                      "exact": mark(r["grand_total"])} for r in receipts],
        "restricted": restricted,
    }


@frappe.whitelist()
def supplier_open_documents(name, supplier):
    """What this supplier's payment can rest on: open invoices, open orders and receipts still to be billed."""
    _require("read")
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("read")
    if doc.direction != "DEBIT":
        return {"invoices": [], "orders": [], "receipts": [], "restricted": []}
    _check_link("Supplier", supplier)
    return _open_supplier_documents(supplier, doc.amount, frappe.get_list)


def _new_party(doctype, name, vat="", country=""):
    """Create a Customer or Supplier only when no enabled party already carries that exact name."""
    name = str(name or "").strip()
    if len(name) < 3 or len(name) > 140:
        frappe.throw(_("Enter the party's full name."))
    if not frappe.has_permission(doctype, "read"):
        frappe.throw(_("You need read access to check existing {0} records before creating one.").format(doctype), frappe.PermissionError)
    field = PARTY_LABEL[doctype]
    same = [r for r in frappe.get_list(doctype, filters={"disabled": 0}, fields=["name", field], limit_page_length=0)
            if normalize_text(r.get(field)) == normalize_text(name)]
    if same:
        frappe.throw(_("{0} already exists: {1}. Select it instead.").format(doctype, ", ".join(r.name for r in same)))
    if not frappe.has_permission(doctype, "create"):
        # Live permissions: Accounts User can create Customers but not Suppliers. Say so plainly, not as a raw Frappe error.
        frappe.throw(_("You cannot create a new {0}. Ask an Accounts Manager, or choose an existing one.").format(doctype), frappe.PermissionError)
    values = {"doctype": doctype, field: name, **NEW_PARTY_DEFAULTS[doctype]}
    if doctype == "Customer":
        country = str(country or "").strip()
        if not country or not frappe.db.exists("Country", country):
            frappe.throw(_("Select a valid country for the new Customer."))
        _check_link("Country", country)
        values["custom_country"] = country
    if vat:
        values["tax_id"] = str(vat).strip()[:30]
    doc = frappe.get_doc(values)
    doc.insert()
    return doc.name


# ---- routing actions ---------------------------------------------------------------------------------------
def _lock(name, modified):
    frappe.db.sql("SELECT name FROM `tabSNB Movement Review` WHERE name=%s FOR UPDATE", (name,))
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("write")
    if str(doc.modified) != str(modified):
        frappe.throw(_("This movement changed since you opened it. Refresh and try again."))
    return doc


def _set_waiting(doc, waiting, decision):
    previous = doc.review_status
    doc.review_status = WAITING if waiting else "PENDING"
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(),
                         "previous_json": _json({"review_status": previous}), "decision_json": _json(decision)})
    doc.flags.snb_router_write = True


@frappe.whitelist(methods=["POST"])
def wait_for_invoice(name, modified, waiting=1):
    """Park an unposted supplier payment until its invoice arrives, or take it back. Changes no accounting record."""
    _require("write")
    doc = _lock(name, modified)
    waiting = bool(int(waiting))
    if waiting and (doc.direction != "DEBIT" or doc.erp_document or doc.engine_state not in TABS["invoice"]):
        frappe.throw(_("Only an unposted payment can wait for its invoice."))
    _set_waiting(doc, waiting, {"waiting_for_invoice": waiting})
    doc.save()
    return get_movement(name)


def release_waiting(name, decision):
    """An invoice arrived for a parked payment: back to the queue. Called by the supplier inbox on insert, whoever inserts it,
    so it is written as the router (flagged, audited); it changes only review_status."""
    doc = frappe.get_doc(DOCTYPE, name)
    if doc.review_status != WAITING:
        return
    _set_waiting(doc, False, decision)
    doc.save(ignore_permissions=True)


def _ensure_counterparty(doc, label, selected_counterparty=""):
    selected_counterparty = str(selected_counterparty or "").strip()
    if doc.counterparty and frappe.db.exists(COUNTERPARTY, doc.counterparty):
        if selected_counterparty and selected_counterparty != doc.counterparty:
            frappe.throw(_("This movement already has a linked counterparty. Review or clear that route before changing it."))
        return frappe.get_doc(COUNTERPARTY, doc.counterparty)
    if selected_counterparty:
        cp = frappe.get_doc(COUNTERPARTY, selected_counterparty)
        cp.check_permission("read")
        if cp.status != "ACTIVE":
            frappe.throw(_("Choose an active bank counterparty."))
        return cp
    # employee is set to "" so insert() cannot fill it with the acting user's own Employee (a single Employee User Permission
    # becomes the new-document default); see PERM-20261124-01. Only Finance's explicit petty-cash designation sets it.
    cp = frappe.get_doc({"doctype": COUNTERPARTY, "display_name": (label or "Unnamed counterparty")[:140], "status": "ACTIVE", "employee": ""})
    # The movement was permission-checked by the caller. The registry itself is owner-maintained, so it is written
    # as the integration owner and the acting user is recorded in the movement's audit instead.
    cp.flags.bank_router_write = True
    cp.insert(ignore_permissions=True)
    return cp


def _routing_signals(doc):
    signals = _data(doc.get("signals_json")) or {}
    source = _data(doc.get("source_json")) or {}
    if source and str(source.get("bank") or "SNB").upper() == "SNB":
        signals.update(snb.parse(source, _settings().company_scopes))
    return signals


def _identifier_keys(signals):
    fmt = signals.get("format") or ""
    for kind, value in signals.get("identifiers") or []:
        if kind == "NAME" and fmt in ("IPS_LOCAL", "LARGE_LOCAL", "INTERNAL_SNB"):
            kind = "NAME_" + fmt
        yield kind, value, runtime.identity_key(kind, value)


def _matching_identifier_counterparty(doc, target):
    """Validate existing hint ownership before choosing or creating a counterparty."""
    selected = str(target.get("counterparty") or "").strip()
    if target.get("type") not in ("PARTY", "NEW_PARTY"):
        return selected
    current = doc.get("counterparty") or selected
    owners = set()
    for _kind, _value, key in _identifier_keys(_routing_signals(doc)):
        if frappe.db.exists(IDENTIFIER, key):
            ident = frappe.get_doc(IDENTIFIER, key)
            # An explicitly selected or linked owner can still confirm its suggested hint.
            if ident.status != "ACTIVE" and not (ident.status == "SUGGESTED" and ident.counterparty == current):
                frappe.throw(_("A bank hint is inactive; review it before routing this movement."))
            owners.add(ident.counterparty)
    if len(owners) > 1:
        frappe.throw(_("Bank hints belong to different counterparties; review the conflict before routing."))
    if not owners:
        return selected
    owner = next(iter(owners))
    if current:
        if owner != current:
            frappe.throw(_("This bank hint is already linked to another counterparty; review the conflict before changing it."))
        return selected
    party_type, party = target.get("party_type"), str(target.get("party") or "").strip()
    if target.get("type") != "PARTY" or party_type not in ("Customer", "Supplier") or not party:
        frappe.throw(_("This bank hint already has a counterparty. Choose its existing party or review the mapping."))
    cp = frappe.get_doc(COUNTERPARTY, owner)
    cp.check_permission("read")
    if cp.status != "ACTIVE" or cp.get(party_type.lower()) != party:
        frappe.throw(_("This bank hint belongs to a different or inactive counterparty; review the conflict before routing."))
    return cp.name


def _learn_identifiers(doc, cp):
    """Attach identifiers without silently moving an existing party's hint."""
    signals = _routing_signals(doc)
    doc.signals_json = _json(signals)
    for kind, value, key in _identifier_keys(signals):
        existing = frappe.db.exists(IDENTIFIER, key)
        if existing:
            ident = frappe.get_doc(IDENTIFIER, key)
            if ident.counterparty != cp.name:
                frappe.throw(_("This bank hint is already linked to another counterparty; review the conflict before changing it."))
            if ident.status != "ACTIVE":
                ident.status, ident.source = "ACTIVE", "ROUTER"
                ident.flags.bank_router_write = True
                ident.save(ignore_permissions=True)
            continue
        ident = frappe.get_doc({"doctype": IDENTIFIER, "identity_key": key, "counterparty": cp.name, "kind": kind, "value": str(value)[:140],
                                "normalized": hint_key(kind, value), "status": "ACTIVE", "source": "ROUTER", "first_seen": frappe.utils.nowdate()})
        ident.flags.bank_router_write = True
        ident.insert(ignore_permissions=True)


def _retarget_draft(doc, kind, target, cp, treatment=None):
    """Retarget or safely replace only this router's own unsubmitted draft."""
    if not doc.erp_document or doc.link_method != "AUTO_DRAFT":
        return None
    stored = frappe.db.get_value(doc.erp_doctype, doc.erp_document, ["docstatus"], as_dict=True)
    if not stored or stored.docstatus != 0:
        return None
    key = (_data(doc.source_json) or {}).get("statement_key") or doc.source_key
    desired_doctype = {"PAYMENT_ENTRY": "Payment Entry", "JOURNAL_ENTRY": "Journal Entry"}.get(treatment or doc.get("accounting_treatment"))
    if desired_doctype and desired_doctype != doc.erp_doctype:
        marker_field = "custom_snb_idempotency_key" if doc.erp_doctype == "Payment Entry" else "custom_pc_statement_key"
        old = frappe.get_doc(doc.erp_doctype, doc.erp_document)
        if old.get(marker_field) != key:
            frappe.throw(_("This linked draft does not carry this movement's router marker; it has been kept."))
        if doc.erp_doctype == "Payment Entry" and old.get("references"):
            frappe.throw(_("This Payment Entry has invoice or order allocations. Review them before changing its document type."))
        old.check_permission("write")
        old.check_permission("delete")
        if not frappe.has_permission(desired_doctype, "create"):
            frappe.throw(_("You cannot create the selected {0} draft.").format(desired_doctype), frappe.PermissionError)
        old_name = doc.erp_document
        frappe.delete_doc(doc.erp_doctype, old_name)
        old_doctype = doc.erp_doctype
        doc.erp_doctype, doc.erp_document, doc.link_method = "", "", ""
        return {"doctype": old_doctype, "name": old_name}
    if doc.erp_doctype == "Payment Entry" and kind in (SUPPLIER_PAYMENT, CUSTOMER_RECEIPT) and target.get("party"):
        from erpnext.accounts.party import get_party_account
        pe = frappe.get_doc("Payment Entry", doc.erp_document)
        if pe.get("custom_snb_idempotency_key") != key:
            return
        if pe.get("party") != target["party"] and pe.get("references"):
            frappe.throw(_("This draft has invoice or order allocations. Review them before changing its party."))
        account = get_party_account(target["party_type"], target["party"], pe.company)
        pe.party_type, pe.party = target["party_type"], target["party"]
        pe.party_name = frappe.db.get_value(target["party_type"], target["party"], PARTY_LABEL[target["party_type"]])
        if pe.payment_type == "Pay":
            pe.paid_to = account
        else:
            pe.paid_from = account
        pe.custom_linkage_agent = "Done"
        # Saving the review line does not grant write access to the linked accounting document.
        pe.check_permission("write")
        pe.save()
    elif doc.erp_doctype == "Journal Entry" and kind == EXPENSE_PAYMENT and target.get("account"):
        je = frappe.get_doc("Journal Entry", doc.erp_document)
        if je.get("custom_pc_statement_key") != key or not je.accounts:
            return
        je.accounts[0].account = target["account"]
        je.check_permission("write")
        je.save()
    return None


EMPLOYEE_ROUTES = frozenset(("employee_salary", "employee_advance", "employee_expense"))
EMPLOYEE_MOVEMENT_KINDS = frozenset(("EMPLOYEE", "UNKNOWN", "EXPENSE_PAYMENT", "SUPPLIER_PAYMENT"))


def _can_route_employee(doc):
    return doc.direction == "DEBIT" and doc.kind in EMPLOYEE_MOVEMENT_KINDS and not doc.get("erp_document")


def _validate_route_employee(doc, employee):
    if not (_can_route_employee(doc) and _is_finance_user()):
        _check_link("Employee", employee)
    details = frappe.db.get_value("Employee", employee, ["status", "company"], as_dict=True)
    if not details or details.status != "Active" or details.company != runtime.documents.COMPANY:
        frappe.throw(_("Choose an active Employee of this company."))


def _validate_business_route(cp, doc, target, treatment, resolved):
    """Validate the declared purpose independently of whether it is remembered."""
    route = str(target.get("business_route") or "").strip()
    if not route:
        return
    if business_routes.ROUTES.get(route) != doc.direction:
        frappe.throw(_("The route does not match the movement direction."))
    expected = {
        "employee_salary": ("JOURNAL_ENTRY",), "employee_advance": ("JOURNAL_ENTRY",),
        "employee_expense": ("JOURNAL_ENTRY",), "own_ledger": ("JOURNAL_ENTRY",),
        "bill": ("JOURNAL_ENTRY",), "bank_service": ("JOURNAL_ENTRY",),
        "other_out": ("JOURNAL_ENTRY",), "supplier": ("PAYMENT_ENTRY",),
        "person_work": ("PAYMENT_ENTRY", "JOURNAL_ENTRY"),
        "client_receipt": ("PAYMENT_ENTRY",), "client_payout": ("PAYMENT_ENTRY",),
    }
    if treatment not in expected.get(route, ()):
        frappe.throw(_("The selected route and accounting treatment do not match."))
    if route in EMPLOYEE_ROUTES and not cp.get("employee"):
        frappe.throw(_("Confirm the Employee before remembering this route."))
    if route in EMPLOYEE_ROUTES:
        _validate_route_employee(doc, cp.get("employee"))
    if route in ("client_receipt", "client_payout") and resolved.get("party_type") != "Customer":
        frappe.throw(_("A client route requires a Customer."))
    if route == "supplier" and resolved.get("party_type") != "Supplier":
        frappe.throw(_("A supplier route requires a Supplier."))
    if route == "person_work" and treatment == "PAYMENT_ENTRY" and resolved.get("party_type") != "Supplier":
        frappe.throw(_("A payment for work requires a Supplier."))


def _remember_business_route(cp, doc, target, treatment, resolved):
    """Save only an explicitly confirmed route from a successful decision."""
    route = str(target.get("business_route") or "").strip()
    if not route:
        return
    _validate_business_route(cp, doc, target, treatment, resolved)
    purpose = str(target.get("business_purpose") or "").strip().upper()[:40]
    rows = cp.get("confirmed_routes") or []
    matches = [row for row in rows if row.direction == doc.direction and (row.purpose or "").strip().upper() == purpose]
    if len(matches) > 1:
        frappe.throw(_("Multiple confirmed routes exist for this purpose; review them first."))
    row = matches[0] if matches else cp.append("confirmed_routes", {})
    row.update({"route": route, "purpose": purpose, "direction": doc.direction,
                "account": resolved.get("account") or "", "party_type": resolved.get("party_type") or "",
                "party": resolved.get("party") or "", "petty_cash": 0,
                "source": "ROUTER", "confirmed_by": frappe.session.user, "confirmed_at": now_datetime()})


def _legacy_route_snapshot(cp):
    fields = ("status", "purpose_defaults_json", "employee", "custody_account", "supplier")
    source = {field: cp.get(field) or "" for field in fields}
    source["confirmed_routes"] = [{field: row.get(field) or "" for field in
        ("route", "purpose", "direction", "account", "party_type", "party", "petty_cash", "source", "confirmed_by")}
        for row in cp.get("confirmed_routes") or []]
    result = business_routes.legacy_route_proposals(source)
    existing = {(row["direction"], str(row["purpose"]).upper()) for row in source["confirmed_routes"]}
    result["proposals"] = [row for row in result["proposals"] if (row["direction"], row["purpose"]) not in existing]
    result["before"] = source
    result["digest"] = hashlib.sha256(_json(source).encode("utf8")).hexdigest()
    return result


@frappe.whitelist()
def preview_legacy_route_migration():
    """Prepare a before snapshot and proposals for explicitly saved legacy purposes."""
    _require("read")
    _integration_only()
    rows = frappe.get_list(COUNTERPARTY, fields=["name"], filters={"status": "ACTIVE"}, limit_page_length=0)
    result = []
    for row in rows:
        cp = frappe.get_doc(COUNTERPARTY, row.name)
        cp.check_permission("read")
        snapshot = _legacy_route_snapshot(cp)
        if snapshot["proposals"] or snapshot["held"]:
            result.append({"counterparty": cp.name, **snapshot})
    return {"counterparties": result}


@frappe.whitelist(methods=["POST"])
def apply_legacy_route_migration(items):
    """Apply reviewed preview rows only while their before snapshot still matches."""
    _require("write")
    _integration_only()
    rows = _data(items)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        frappe.throw(_("Select between one and 100 previewed counterparties."))
    names = [str(row.get("counterparty") or "") for row in rows if isinstance(row, dict)]
    if len(names) != len(rows) or not all(names) or len(set(names)) != len(names):
        frappe.throw(_("Each counterparty must appear once."))
    applied = []
    for item in sorted(rows, key=lambda row: row["counterparty"]):
        name = item["counterparty"]
        frappe.db.sql("SELECT name FROM `tabBank Counterparty` WHERE name=%s FOR UPDATE", (name,))
        cp = frappe.get_doc(COUNTERPARTY, name)
        cp.check_permission("read")
        if cp.status != "ACTIVE":
            frappe.throw(_("A previewed counterparty is no longer active."))
        snapshot = _legacy_route_snapshot(cp)
        if snapshot["digest"] != str(item.get("digest") or ""):
            frappe.throw(_("A counterparty changed since preview. Generate a new preview."))
        for proposal in snapshot["proposals"]:
            if proposal["route"].startswith("employee_") or proposal["route"] == "custody_topup":
                _check_link("Employee", cp.employee)
                if frappe.db.get_value("Employee", cp.employee, "status") != "Active":
                    frappe.throw(_("A proposed Employee is no longer active."))
            if proposal["route"] == "custody_topup":
                from sig_warehouse.sig_warehouse.pc_funding import _active_employee
                if _active_employee(cp.employee, runtime.documents.COMPANY) != cp.custody_account:
                    frappe.throw(_("The Employee custody account changed since the legacy decision."))
            account = proposal["account"]
            if account:
                _check_link("Account", account)
                details = frappe.db.get_value("Account", account, ["company", "disabled", "is_group"], as_dict=True)
                if not details or details.company != runtime.documents.COMPANY or details.disabled or details.is_group:
                    frappe.throw(_("A proposed account is no longer available for this company."))
            if proposal["party"]:
                _check_link(proposal["party_type"], proposal["party"])
                if frappe.db.get_value(proposal["party_type"], proposal["party"], "disabled"):
                    frappe.throw(_("A proposed party is disabled."))
            cp.append("confirmed_routes", {**proposal, "source": "MIGRATED", "confirmed_by": frappe.session.user,
                                            "confirmed_at": now_datetime()})
        if snapshot["proposals"]:
            cp.flags.bank_router_write = True
            cp.save(ignore_permissions=True)
        applied.append({"counterparty": name, "created": len(snapshot["proposals"]), "held": snapshot["held"]})
    return {"counterparties": applied}


@frappe.whitelist(methods=["POST"])
def route_movement(name, modified, target):
    """The owner's one decision for a line.

    target: {"type": "PARTY", "party_type", "party"} | {"type": "NEW_PARTY", "party_type", "name", "vat"} |
            {"type": "EXPENSE", "account"} | {"type": "HOLDING"}
    The line's identifiers are remembered for later engine runs; this user action re-processes only the line they reviewed.
    """
    _require("write")
    target = _data(target)
    doc = _lock(name, modified)
    signals = _data(doc.signals_json) or {}
    typed_label = str(target.get("label") or "").strip()[:140]
    label = typed_label or signals.get("display_name") or ""
    kind_type = target.get("type")
    treatment = str(target.get("treatment") or doc.accounting_treatment or "").upper()
    if treatment not in ("PAYMENT_ENTRY", "JOURNAL_ENTRY", "FINANCE_HANDLES"):
        frappe.throw(_("Choose Payment Entry, Journal Entry, or Finance handles this."))
    if doc.kind not in ("UNKNOWN", "SUPPLIER_PAYMENT", "EXPENSE_PAYMENT", "CUSTOMER_RECEIPT", "EMPLOYEE"):
        frappe.throw(_("This movement is held for its specialist, petty-cash, own-transfer, or fee workflow."))
    previous = {"counterparty": doc.counterparty or "", "accounting_treatment": doc.accounting_treatment or "",
                "accounting_account": doc.get("accounting_account") or ""}
    if doc.get("erp_document") and (target.get("sales_invoice") or target.get("reference_name") or doc.get("payment_reference")):
        frappe.throw(_("This movement has an existing draft. Review invoice allocations on that Payment Entry before changing its route."))
    resolved = {}
    if treatment == "FINANCE_HANDLES":
        _retarget_draft(doc, doc.kind, {}, None, treatment)
        doc.accounting_treatment = treatment
        doc.business_route, doc.business_purpose = "finance_manual", ""
        doc.accounting_account = ""
        doc.payment_reference_doctype = doc.payment_reference = ""
        doc.payment_reference_amount = 0
        doc.flags.snb_router_write = True
        doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(), "previous_json": _json(previous),
                             "decision_json": _json({"accounting_treatment": treatment})})
        doc.save()
        runtime.run("main", 0, 1, names=[doc.name])
        return {"movement": get_movement(name), "rerouted": 0}
    selected_counterparty = _matching_identifier_counterparty(doc, target)
    cp = _ensure_counterparty(doc, label, selected_counterparty)
    if typed_label and cp.get("display_name") in ("", None, "Unnamed counterparty"):
        cp.display_name = typed_label
    employee = str(target.get("employee") or "").strip()
    if employee:
        if str(target.get("business_route") or "").strip() not in EMPLOYEE_ROUTES or treatment != "JOURNAL_ENTRY" or doc.direction != "DEBIT":
            frappe.throw(_("Choose an Employee purpose before linking an Employee."))
        _validate_route_employee(doc, employee)
        if cp.get("is_company") or (cp.get("employee") and cp.employee != employee):
            frappe.throw(_("This payee is already linked to a different owner or Employee."))
        cp.employee, cp.is_employee = employee, 1
    if treatment == "PAYMENT_ENTRY" and kind_type in ("PARTY", "NEW_PARTY"):
        party_type = target.get("party_type")
        allowed_types = ("Customer",) if doc.direction == "CREDIT" else ("Supplier", "Customer")
        if party_type not in allowed_types:
            frappe.throw(_("Incoming receipts take a Customer; outgoing payments take a Supplier or a Customer."))
        if doc.get("counterparty") == cp.name:
            cp.check_permission("read")
            if cp.status != "ACTIVE":
                frappe.throw(_("Choose an active bank counterparty."))
        party_field = party_type.lower()
        linked_party = cp.get(party_field)
        if linked_party and (kind_type == "NEW_PARTY" or linked_party != str(target.get("party") or "")):
            frappe.throw(_("This bank counterparty already has a different ERP party of this type. Correct the counterparty mapping before routing this movement."))
        party = _new_party(party_type, target.get("name"), target.get("vat"), target.get("country")) if kind_type == "NEW_PARTY" else str(target.get("party") or "")
        _check_link(party_type, party)
        if frappe.db.get_value(party_type, party, "disabled"):
            frappe.throw(_("Select an enabled party."))
        reference_name = str(target.get("reference_name") or target.get("sales_invoice") or "").strip()
        reference_type = str(target.get("reference_doctype") or ("Sales Invoice" if target.get("sales_invoice") else "")).strip()
        if reference_name:
            allowed = ("Purchase Invoice", "Purchase Order") if party_type == "Supplier" else ("Sales Invoice",) if doc.direction == "CREDIT" else ()
            if reference_type not in allowed:
                frappe.throw(_("Choose a supported reference for this party."))
            reference = frappe.get_doc(reference_type, reference_name)
            reference.check_permission("read")
            expected_party = reference.customer if party_type == "Customer" else reference.supplier
            if (reference.docstatus != 1 or reference.company != runtime.documents.COMPANY or reference.currency != "SAR"
                    or expected_party != party):
                frappe.throw(_("Choose a submitted SAR reference for this party and company."))
            available = (flt(reference.grand_total) - flt(reference.get("advance_paid"))) if reference_type == "Purchase Order" else flt(reference.outstanding_amount)
            if available <= 0:
                frappe.throw(_("The selected reference has no outstanding amount."))
            doc.payment_reference_doctype, doc.payment_reference = reference_type, reference_name
            doc.payment_reference_amount = min(abs(flt(doc.amount)), available)
        else:
            doc.payment_reference_doctype = doc.payment_reference = ""
            doc.payment_reference_amount = 0
        cp.set(party_field, party)
        if not cp.get("display_name") or cp.get("display_name") == "Unnamed counterparty":
            cp.display_name = frappe.db.get_value(party_type, party, PARTY_LABEL[party_type]) or party
        doc.accounting_account = ""
        resolved = {"party_type": party_type, "party": party}
    elif treatment == "JOURNAL_ENTRY" and kind_type == "EXPENSE" and doc.direction == "DEBIT":
        account = str(target.get("account") or "")
        _check_link("Account", account)
        details = frappe.db.get_value("Account", account, ["root_type", "account_type", "is_group", "disabled", "company"], as_dict=True)
        if not _expense_account_allowed(details, account, bank_gl=_bank_gl(doc)):
            frappe.throw(_("Choose an enabled, non-group account of this company other than this bank account. Receivable and payable accounts need a party: use a Payment Entry."))
        doc.accounting_account = account
        doc.payment_reference_doctype = doc.payment_reference = ""
        doc.payment_reference_amount = 0
        resolved = {"account": account}
    else:
        frappe.throw(_("Choose a party for Payment Entry or an expense account for Journal Entry."))
    _validate_business_route(cp, doc, target, treatment, resolved)
    doc.business_route = str(target.get("business_route") or "").strip()
    doc.business_purpose = str(target.get("business_purpose") or "").strip().upper()[:40]
    supply = str(target.get("supply_type") or "").upper()
    if supply and supply not in {t["code"] for t in _supply_types()}:
        frappe.throw(_("Choose a type of supply from the list."))
    doc.supply_type = supply
    remember = str(target.get("remember_default") or "0") == "1"
    if remember:
        _remember_business_route(cp, doc, target, treatment, resolved)
        recognition = _data(doc.recognition_json) or {}
        purpose = recognition.get("category") if recognition.get("am_category_status") == "MATCHED" else ""
        if target.get("business_route") and str(target.get("business_purpose") or "").upper() != purpose:
            purpose = ""
        if purpose:
            defaults = _data(cp.get("purpose_defaults_json")) or {}
            if not isinstance(defaults, dict):
                defaults = {}
            defaults[purpose] = {"treatment": treatment, "account": doc.accounting_account or "", "supply_type": supply}
            cp.purpose_defaults_json = _json(defaults)
        elif not target.get("business_route"):
            cp.default_treatment = treatment
        if treatment == "JOURNAL_ENTRY" and not purpose and not target.get("business_route"):
            cp.expense_account = doc.accounting_account
    cp.flags.bank_router_write = True
    cp.save(ignore_permissions=True)
    _learn_identifiers(doc, cp)
    doc.accounting_treatment = treatment
    doc.counterparty, doc.route_source = cp.name, "MANUAL"
    replaced = _retarget_draft(doc, doc.kind, resolved, cp, treatment)
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(), "previous_json": _json(previous),
                         "decision_json": _json({"routed": target})})
    doc.flags.snb_router_write = True
    doc.save()
    result = runtime.run("main", 0, 1, names=[doc.name], manual_draft=bool(replaced))
    if replaced and (result.get("errors") or not get_movement(name).get("erp_document")):
        frappe.throw(_("The replacement draft could not be created. The original draft was restored; review the movement and try again."))
    return {"movement": get_movement(name), "rerouted": 0}


def _verified_custody_account(account):
    account = str(account or "").strip()
    _check_link("Account", account)
    row = frappe.db.get_value("Account", account, ["company", "root_type", "account_currency", "disabled", "is_group", "parent_account"], as_dict=True)
    if not row or row.company != runtime.documents.COMPANY or row.root_type != "Asset" or row.account_currency != "SAR" or row.disabled or row.is_group:
        frappe.throw(_("Choose an enabled SAR asset account for the company."))
    parent, seen = row.parent_account, set()
    while parent and parent not in seen:
        seen.add(parent)
        number, parent = frappe.db.get_value("Account", parent, ["account_number", "parent_account"])
        if str(number) == "1322":
            return account
    frappe.throw(_("Choose a custody account under the approved 1322 ledger."))


@frappe.whitelist(methods=["POST"])
def confirm_petty_cash_custody(name, modified, account):
    """Finance explicitly chooses a custody ledger without assigning an Employee."""
    _require("write")
    from sig_warehouse.sig_warehouse.pc_funding import _require_finance
    _require_finance()
    doc = _lock(name, modified)
    recognition = _data(doc.recognition_json) or {}
    if doc.direction != "DEBIT" or doc.kind != "PETTY_CASH" or doc.erp_document or recognition.get("category") != "XXPC" or recognition.get("am_category_status") != "MATCHED":
        frappe.throw(_("Only an unlinked, confirmed XXPC bank debit can be designated for petty cash."))
    custody = _verified_custody_account(account)
    cp = _ensure_counterparty(doc, (_data(doc.signals_json) or {}).get("display_name") or "")
    if cp.get("employee"):
        frappe.throw(_("This beneficiary is linked to an Employee. Review the ownership before changing its custody treatment."))
    if cp.get("custody_account") and cp.get("custody_account") != custody:
        frappe.throw(_("This beneficiary already has a different custody account. Review the account ownership first."))
    owners = _hr_owners().get(custody) or []
    if len(owners) > 1:
        frappe.throw(_("More than one active Employee holds this custody account. Fix the Employee records first."))
    # An Employee's own custody ledger is that Employee's petty cash, not a company account: keep the link HR already records.
    owner = owners[0][0] if owners else ""
    cp.custody_account = custody
    if owner:
        cp.employee, cp.is_employee = owner, 1
    cp.flags.bank_router_write = True
    cp.save(ignore_permissions=True)
    _learn_identifiers(doc, cp)
    doc.counterparty, doc.route_source, doc.accounting_treatment, doc.accounting_account = cp.name, "MANUAL", "JOURNAL_ENTRY", custody
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(), "previous_json": "{}",
        "decision_json": _json({"petty_cash_custody": custody, "employee": owner})})
    doc.flags.snb_router_write = True
    doc.save()
    result = runtime.run("main", 0, 1, names=[doc.name], review_only=True)
    if result.get("errors"):
        frappe.throw(_("Could not review this movement; no designation was saved."))
    return get_movement(name)


@frappe.whitelist(methods=["POST"])
def confirm_petty_cash_employee(name, modified, employee, remember=0, counterparty=""):
    """Record a Finance-reviewed Employee and designate this debit for petty cash."""
    _require("write")
    from sig_warehouse.sig_warehouse.pc_funding import _active_employee, _require_finance
    _require_finance()
    doc = _lock(name, modified)
    recognition = _data(doc.recognition_json) or {}
    if doc.direction != "DEBIT" or doc.kind not in ("PETTY_CASH", "EMPLOYEE", "UNKNOWN", "EXPENSE_PAYMENT", "SUPPLIER_PAYMENT") or doc.erp_document:
        frappe.throw(_("Choose an unlinked outgoing movement to designate for petty cash."))
    employee = str(employee or "").strip()
    custody = _active_employee(employee, runtime.documents.COMPANY)
    cp = _ensure_counterparty(doc, (_data(doc.signals_json) or {}).get("display_name") or "", counterparty)
    if cp.get("is_company"):
        frappe.throw(_("This payee is a company account. Review its ownership before assigning an Employee."))
    if (cp.get("employee") and cp.get("employee") != employee) or (cp.get("custody_account") and cp.get("custody_account") != custody):
        frappe.throw(_("This beneficiary already has a different Employee or custody account. Resolve the ownership conflict first."))
    cp.employee, cp.custody_account, cp.is_employee = employee, custody, 1
    if str(remember) == "1":
        matches = [row for row in cp.get("confirmed_routes") or []
                   if row.direction == "DEBIT" and (row.purpose or "").upper() == "XXPC"]
        if len(matches) > 1:
            frappe.throw(_("Multiple petty-cash defaults exist for this payee. Review them first."))
        row = matches[0] if matches else cp.append("confirmed_routes", {})
        row.update({"route": "custody_topup", "purpose": "XXPC", "direction": "DEBIT", "account": custody,
                    "party_type": "", "party": "", "petty_cash": 1, "source": "ROUTER",
                    "confirmed_by": frappe.session.user, "confirmed_at": now_datetime()})
    cp.flags.bank_router_write = True
    cp.save(ignore_permissions=True)
    _learn_identifiers(doc, cp)
    recognition["finance_petty_cash"] = True
    doc.recognition_json = _json(recognition)
    doc.business_route, doc.business_purpose = "custody_topup", "XXPC"
    doc.counterparty, doc.route_source, doc.accounting_treatment, doc.accounting_account = cp.name, "MANUAL", "JOURNAL_ENTRY", ""
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(), "previous_json": "{}",
                         "decision_json": _json({"petty_cash_employee": employee, "custody_account": custody})})
    doc.flags.snb_router_write = True
    doc.save()
    result = runtime.run("main", 0, 1, names=[doc.name], review_only=True)
    if result.get("errors"):
        frappe.throw(_("Could not review this movement; no designation was saved."))
    movement = get_movement(name)
    if movement.get("kind") != "PETTY_CASH":
        frappe.throw(_("This movement could not be classified as petty cash; no designation was saved."))
    return movement


@frappe.whitelist()
def search_petty_cash_employees(name, query="", purpose=""):
    """Search active company Employees for a Finance decision on an eligible movement."""
    _require("read")
    from sig_warehouse.sig_warehouse.pc_funding import _require_finance
    _require_finance()

    movement = frappe.get_doc(DOCTYPE, name)
    movement.check_permission("read")
    movement.check_permission("write")
    purpose = str(purpose or "").strip()
    if purpose in EMPLOYEE_ROUTES:
        if not _can_route_employee(movement):
            frappe.throw(_("Choose an unlinked outgoing movement for this Employee purpose."))
    elif (purpose or movement.direction != "DEBIT"
            or movement.kind not in EMPLOYEE_MOVEMENT_KINDS | {"PETTY_CASH"}
            or movement.erp_document):
        frappe.throw(_("Choose an unlinked outgoing movement to designate for petty cash."))

    term = str(query or "").strip()[:80]
    if len(term) < 2:
        return []
    # `get_all` deliberately bypasses Employee User Permissions here. The explicit
    # Finance, movement read/write, active-status and company checks above keep
    # this narrow projection inside the authorized petty-cash workflow.
    pattern = f"%{term}%"
    employees = frappe.get_all(
        "Employee",
        filters={"status": "Active", "company": runtime.documents.COMPANY},
        or_filters=[["Employee", "name", "like", pattern], ["Employee", "employee_name", "like", pattern]],
        fields=["name", "employee_name"],
        order_by="employee_name asc, name asc",
        limit_page_length=20,
    )
    return [{"name": row.name, "employee_name": row.employee_name or row.name} for row in employees]


@frappe.whitelist(methods=["POST"])
def clear_petty_cash_designation(name, modified):
    """Clear a petty-cash designation before an accounting document exists."""
    _require("write")
    from sig_warehouse.sig_warehouse.pc_funding import _require_finance
    _require_finance()
    doc = _lock(name, modified)
    if doc.direction != "DEBIT" or doc.kind != "PETTY_CASH" or doc.erp_document:
        frappe.throw(_("Only an unlinked petty-cash movement can be changed."))
    recognition = _data(doc.recognition_json) or {}
    recognition["finance_petty_cash"] = False
    doc.recognition_json = _json(recognition)
    doc.business_route, doc.business_purpose = "", ""
    doc.accounting_treatment, doc.accounting_account = "", ""
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(),
                         "previous_json": _json({"petty_cash": True}), "decision_json": _json({"petty_cash": False})})
    doc.flags.snb_router_write = True
    doc.save()
    result = runtime.run("main", 0, 1, names=[doc.name], review_only=True)
    if result.get("errors"):
        frappe.throw(_("Could not review this movement; no change was saved."))
    return get_movement(name)


@frappe.whitelist(methods=["POST"])
def create_reviewed_draft(name, modified):
    """Create one draft after the reviewer has explicitly chosen its treatment."""
    _require("write")
    doc = _lock(name, modified)
    if doc.erp_document or doc.decision_type != "CREATE_DRAFT":
        frappe.throw(_("Refresh this movement and resolve its existing document or pending review first."))
    doctype = {"PAYMENT_ENTRY": "Payment Entry", "JOURNAL_ENTRY": "Journal Entry"}.get(doc.accounting_treatment)
    if not doctype or not frappe.has_permission(doctype, "create"):
        frappe.throw(_("An explicit treatment and permission to create the selected document are required."), frappe.PermissionError)
    fees = _fees_for([doc.name]).get(doc.name, [])
    if fees:
        _validate_fee_accounts(_settings(), fees)
    result = runtime.run("main", 0, 1, names=[name], manual_draft=True)
    if result.get("errors"):
        frappe.throw(_("The draft could not be created. Review the movement and its error details."))
    if doctype == "Payment Entry" and fees:
        source = _data(doc.source_json) or {}
        key = str(source.get("statement_key") or "")
        if not key or not frappe.db.exists("Journal Entry", {"custom_pc_statement_key": key + runtime.documents.FEE_MARKER_SUFFIX, "docstatus": ["<", 2]}):
            frappe.throw(_("The related fee draft could not be created. No payment draft was saved."))
    movement = get_movement(name)
    if not movement.get("erp_document"):
        frappe.throw(_("No draft was created. Review any matching documents and the selected party or account."))
    return movement


@frappe.whitelist(methods=["GET"])
def preview_linked_document(name):
    """Return the actual linked accounting draft for review using user permissions."""
    _require("read")
    movement = frappe.get_doc(DOCTYPE, name)
    movement.check_permission("read")
    doctype, document = movement.erp_doctype, movement.erp_document
    if doctype not in ("Payment Entry", "Journal Entry") or not document:
        frappe.throw(_("This movement has no supported linked accounting document."))
    entry = frappe.get_doc(doctype, document)
    entry.check_permission("read")
    if doctype == "Journal Entry":
        lines = [{"account": line.account, "debit": flt(line.debit_in_account_currency),
                  "credit": flt(line.credit_in_account_currency), "currency": line.account_currency}
                 for line in entry.accounts]
        for line in lines:
            _check_link("Account", line["account"])
    else:
        for account in (entry.paid_from, entry.paid_to):
            _check_link("Account", account)
        _check_link(entry.party_type, entry.party)
        lines = [{"account": entry.paid_from, "credit": flt(entry.paid_amount), "debit": 0},
                 {"account": entry.paid_to, "debit": flt(entry.received_amount), "credit": 0}]
    return {"doctype": doctype, "document": entry.name, "modified": str(entry.modified), "movement_modified": str(movement.modified), "docstatus": entry.docstatus,
            "posting_date": str(entry.posting_date), "lines": lines,
            "party_type": entry.get("party_type") or "", "party": entry.get("party") or "",
            "can_submit": bool(entry.has_permission("submit")) if entry.docstatus == 0 else False}


@frappe.whitelist(methods=["POST"])
def preview_route(name, target):
    """Show the accounts for a proposed route without changing the movement."""
    _require("read")
    movement = frappe.get_doc(DOCTYPE, name)
    movement.check_permission("read")
    target = _data(target) or {}
    settings = _settings()
    bank = settings.scopes.get(movement.get("account_scope_hash") or "")
    if not bank:
        frappe.throw(_("The bank account is not configured for this movement."))
    _check_link("Account", bank)
    treatment = str(target.get("treatment") or "")
    party_type = str(target.get("party_type") or "")
    party = str(target.get("party") or "")
    if treatment == "JOURNAL_ENTRY":
        account = str(target.get("account") or "")
        _check_link("Account", account)
        details = frappe.db.get_value("Account", account, ["root_type", "account_type", "is_group", "disabled", "company"], as_dict=True)
        if movement.direction != "DEBIT" or not _expense_account_allowed(details, account, bank_gl=bank):
            frappe.throw(_("Choose a valid account for this outgoing movement."))
    elif treatment == "PAYMENT_ENTRY":
        allowed = ("Customer",) if movement.direction == "CREDIT" else ("Supplier", "Customer")
        if party_type not in allowed or not party:
            frappe.throw(_("Choose a valid party for this movement."))
        _check_link(party_type, party)
        if frappe.db.get_value(party_type, party, "disabled"):
            frappe.throw(_("Choose an enabled party."))
        from erpnext.accounts.party import get_party_account
        account = get_party_account(party_type, party, runtime.documents.COMPANY)
        _check_link("Account", account)
    else:
        frappe.throw(_("Choose a supported route before previewing."))
    amount = abs(flt(movement.amount))
    debit, credit = (bank, account) if movement.direction == "CREDIT" else (account, bank)
    fees = _fees_for([movement.name]).get(movement.name, [])
    fee_lines = []
    for fee in fees:
        fee_account = settings.vat_account if fee.get("family") == "FEE_VAT" else settings.fee_account
        if fee_account:
            _check_link("Account", fee_account)
        fee_lines.append({"debit": fee_account or "", "credit": bank,
                          "amount": abs(flt(fee.get("amount"))), "family": fee.get("family")})
    return {"debit": debit, "credit": credit, "amount": amount, "currency": movement.currency,
            "party_type": party_type, "party": party, "fees": fee_lines,
            "fee_document": "Journal Entry" if treatment == "PAYMENT_ENTRY" and fees else ""}


def _draft_matches_movement(entry, movement, bank):
    """Check that a linked draft still contains the bank line being reviewed."""
    amount = flt(movement.amount)
    if entry.doctype == "Payment Entry":
        signed = -flt(entry.paid_amount) if entry.paid_from == bank else flt(entry.received_amount) if entry.paid_to == bank else None
        return signed is not None and abs(signed - amount) <= 0.005
    return any(line.account == bank and abs(flt(line.debit_in_account_currency) - flt(line.credit_in_account_currency) - amount) <= 0.005
               for line in entry.accounts)


def _fee_lines_match(entry, bank, fees, main_amount=None):
    """Match every fee to a distinct bank line, preserving repeated amounts."""
    bank_lines = [round(flt(line.credit_in_account_currency) - flt(line.debit_in_account_currency), 2)
                  for line in entry.accounts if line.account == bank]
    if main_amount is not None:
        main = round(abs(flt(main_amount)), 2)
        if main not in bank_lines:
            return False
        bank_lines.remove(main)
    for fee in fees:
        amount = round(abs(flt(fee.get("amount"))), 2)
        if amount not in bank_lines:
            return False
        bank_lines.remove(amount)
    return not any(abs(amount) > 0.005 for amount in bank_lines)


@frappe.whitelist(methods=["POST"])
def post_reviewed_draft(name, modified, reviewed_document=None, reviewed_modified=None):
    """Submit the linked draft and its fee draft after explicit review."""
    _require("write")
    movement = _lock(name, modified)
    if movement.erp_doctype not in ("Payment Entry", "Journal Entry") or not movement.erp_document:
        frappe.throw(_("This movement has no supported linked draft."))
    if movement.engine_state != "DRAFT_READY" or movement.decision_type:
        frappe.throw(_("Resolve the movement's remaining review decision before posting."))
    frappe.db.sql(f"SELECT name FROM `tab{movement.erp_doctype}` WHERE name=%s FOR UPDATE", (movement.erp_document,))
    entry = frappe.get_doc(movement.erp_doctype, movement.erp_document)
    if reviewed_document and (entry.name != reviewed_document or str(entry.modified) != str(reviewed_modified or "")):
        frappe.throw(_("The draft changed after review. Preview it again."))
    entry.check_permission("read")
    entry.check_permission("submit")
    if entry.docstatus != 0:
        frappe.throw(_("The linked entry is no longer a draft. Refresh the movement."))
    if entry.company != runtime.documents.COMPANY:
        frappe.throw(_("The linked entry belongs to a different company."))
    bank = _bank_gl(movement)
    if not bank:
        frappe.throw(_("The bank account is not configured for this movement."))
    _check_link("Account", bank)
    if not _draft_matches_movement(entry, movement, bank):
        frappe.throw(_("The draft no longer matches this movement's bank account and amount."))
    related = [movement]
    fee_movement, fee_bank = movement, bank
    if movement.get("link_method") == "OWN_TRANSFER":
        pair = (_data(movement.signals_json) or {}).get("paired_transfer") or {}
        other_name = str(pair.get("name") or "")
        if not other_name or other_name == movement.name:
            frappe.throw(_("The other bank leg is missing. Review the transfer."))
        frappe.db.sql("SELECT name FROM `tabSNB Movement Review` WHERE name=%s FOR UPDATE", (other_name,))
        other = frappe.get_doc(DOCTYPE, other_name)
        other.check_permission("write")
        other_bank = _bank_gl(other)
        if (entry.doctype != "Journal Entry" or other.erp_document != entry.name or other.erp_doctype != "Journal Entry"
                or other.direction == movement.direction or other.currency != movement.currency
                or abs(abs(flt(other.amount)) - abs(flt(movement.amount))) > 0.005
                or not other_bank or other_bank == bank or not _draft_matches_movement(entry, other, other_bank)):
            frappe.throw(_("The paired bank leg no longer matches this transfer draft."))
        _check_link("Account", other_bank)
        related.append(other)
        if other.direction == "DEBIT":
            fee_movement, fee_bank = other, other_bank
    if entry.doctype == "Journal Entry" and movement.get("accounting_account"):
        if not any(line.account == movement.accounting_account and abs(flt(line.debit_in_account_currency) - abs(flt(movement.amount))) <= 0.005
                   for line in entry.accounts):
            frappe.throw(_("The draft no longer uses the selected account."))
    if movement.get("kind") == "PETTY_CASH" and movement.get("counterparty"):
        cp = frappe.db.get_value(COUNTERPARTY, movement.counterparty, ["employee", "custody_account", "am_party"], as_dict=True)
        cp_employee, cp_custody, _source = _payee_employee(cp)
        if cp_employee:
            from sig_warehouse.sig_warehouse.pc_funding import _active_employee
            custody = _active_employee(cp_employee, runtime.documents.COMPANY)
            if (entry.doctype != "Journal Entry" or not entry.get("custom_pc_top_up")
                    or entry.get("custom_pc_employee") != cp_employee or custody != cp_custody
                    or not any(line.account == custody and abs(flt(line.debit_in_account_currency) - abs(flt(movement.amount))) <= 0.005
                               for line in entry.accounts)):
                frappe.throw(_("The draft no longer matches the confirmed Employee petty-cash funding."))
    if entry.doctype == "Payment Entry" and movement.get("counterparty"):
        if entry.party_type not in PARTY_DOCTYPES:
            frappe.throw(_("The draft has an unsupported party type."))
        expected_party = frappe.db.get_value(COUNTERPARTY, movement.counterparty, entry.party_type.lower())
        if not expected_party or expected_party != entry.party:
            frappe.throw(_("The draft party does not match the reviewed counterparty."))
        if movement.get("payment_reference") and not any(
                line.reference_doctype == movement.payment_reference_doctype and line.reference_name == movement.payment_reference
                for line in entry.references):
            frappe.throw(_("The draft no longer contains the selected invoice or order."))
    entries = [entry]
    fees = _fees_for([fee_movement.name]).get(fee_movement.name, [])
    fee_entry = entry
    if entry.doctype == "Journal Entry" and not fees and movement.get("link_method") != "OWN_TRANSFER" and not _fee_lines_match(entry, bank, [], movement.amount):
        frappe.throw(_("The journal contains additional bank lines. Review the entry before posting."))
    if fees and entry.doctype == "Journal Entry" and not _fee_lines_match(entry, fee_bank, fees, fee_movement.amount):
        frappe.throw(_("The journal does not include all related bank fee lines."))
    if fees and entry.doctype == "Payment Entry":
        source = _data(movement.source_json) or {}
        key = str(source.get("statement_key") or "")
        fee_name = frappe.db.get_value("Journal Entry", {"custom_pc_statement_key": key + runtime.documents.FEE_MARKER_SUFFIX,
                                                        "docstatus": ["<", 2]}, "name") if key else None
        if not fee_name:
            frappe.throw(_("The related fee journal is missing. Review fees before posting."))
        frappe.db.sql("SELECT name FROM `tabJournal Entry` WHERE name=%s FOR UPDATE", (fee_name,))
        fee_entry = frappe.get_doc("Journal Entry", fee_name)
        fee_entry.check_permission("read")
        if (fee_entry.company != runtime.documents.COMPANY or fee_entry.docstatus not in (0, 1)
                or fee_entry.get("custom_pc_statement_key") != key + runtime.documents.FEE_MARKER_SUFFIX):
            frappe.throw(_("The related fee journal is not valid for this company."))
        if fee_entry.docstatus == 0:
            fee_entry.check_permission("submit")
        if not _fee_lines_match(fee_entry, bank, fees):
            frappe.throw(_("The fee journal no longer matches the bank charges."))
        if fee_entry.docstatus == 0:
            entries.append(fee_entry)
    fee_movements = []
    for fee in sorted(fees, key=lambda row: row["name"]):
        frappe.db.sql("SELECT name FROM `tabSNB Movement Review` WHERE name=%s FOR UPDATE", (fee["name"],))
        fee_movement_doc = frappe.get_doc(DOCTYPE, fee["name"])
        fee_movement_doc.check_permission("write")
        if fee_movement_doc.parent_movement != fee_movement.name:
            frappe.throw(_("A related fee moved to another bank transaction. Refresh and review."))
        if fee_movement_doc.erp_document and (fee_movement_doc.erp_doctype != fee_entry.doctype or fee_movement_doc.erp_document != fee_entry.name):
            frappe.throw(_("A related fee is linked to a different document. Review it before posting."))
        fee_movements.append(fee_movement_doc)
    savepoint = "bank_router_post_reviewed"
    frappe.db.savepoint(savepoint)
    try:
        for document in entries:
            document.submit()
        for reviewed in related:
            reviewed.engine_state, reviewed.decision_type = "POSTED", ""
            reviewed.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(),
                                      "previous_json": _json({"docstatus": 0}),
                                      "decision_json": _json({"posted": [{"doctype": d.doctype, "name": d.name} for d in entries]})})
            reviewed.flags.snb_router_write = True
            reviewed.save()
        for reviewed in fee_movements:
            reviewed.erp_doctype, reviewed.erp_document = fee_entry.doctype, fee_entry.name
            reviewed.link_method = "MARKER" if entry.doctype == "Payment Entry" else "LEDGER"
            reviewed.engine_state, reviewed.decision_type = "POSTED", ""
            reviewed.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(),
                                      "previous_json": "{}", "decision_json": _json({"posted_fee_document": fee_entry.name})})
            reviewed.flags.snb_router_write = True
            reviewed.save()
    except Exception:
        frappe.db.rollback(save_point=savepoint)
        frappe.db.release_savepoint(savepoint)
        raise
    frappe.db.release_savepoint(savepoint)
    return {"posted": [{"doctype": d.doctype, "name": d.name} for d in entries]}


@frappe.whitelist(methods=["POST"])
def decide_business_route(name, modified, target, mode):
    """Save a route and create a draft, with optional explicit submission."""
    if mode not in ("draft", "post"):
        frappe.throw(_("Choose Draft or Post."))
    target = _data(target) or {}
    reviewed_preview = target.get("reviewed_preview")
    if reviewed_preview and _data(reviewed_preview) != preview_route(name, target):
        frappe.throw(_("The proposed accounts changed. Review them again."))
    route = str(target.get("business_route") or "")
    if route not in business_routes.ROUTES:
        frappe.throw(_("Choose a business purpose first."))
    treatment = str(target.get("treatment") or "")
    doctype = {"JOURNAL_ENTRY": "Journal Entry", "PAYMENT_ENTRY": "Payment Entry"}.get(treatment)
    if not doctype or not frappe.has_permission(doctype, "create"):
        frappe.throw(_("You need permission to create the selected document."), frappe.PermissionError)
    if mode == "post" and not frappe.has_permission(doctype, "submit"):
        frappe.throw(_("You need permission to submit the selected document."), frappe.PermissionError)
    result = route_movement(name, modified, target)
    movement = result.get("movement") or {}
    if not movement.get("erp_document"):
        if movement.get("decision_type") != "CREATE_DRAFT":
            frappe.throw(_("The movement still needs review before a draft can be created."))
        movement = create_reviewed_draft(name, movement.get("modified"))
    if movement.get("doc_status") != 0:
        frappe.throw(_("The linked document is not a draft. Refresh and review the movement."))
    if movement.get("erp_doctype") != doctype or movement.get("engine_state") != "DRAFT_READY" or movement.get("decision_type"):
        frappe.throw(_("Resolve the linked document and remaining review decisions before continuing."))
    if mode == "draft":
        return {"movement": movement, "status": "draft"}
    try:
        posted = post_reviewed_draft(name, movement.get("modified"))
    except Exception as error:
        return {"movement": movement, "status": "draft", "post_error": str(error)}
    return {"movement": movement, "status": "posted", "posted": posted.get("posted", [])}


@frappe.whitelist(methods=["POST"])
def create_and_post_reviewed_draft(name, modified):
    """Create a previously reviewed draft and submit it on explicit request."""
    _require("write")
    doc = _lock(name, modified)
    doctype = {"JOURNAL_ENTRY": "Journal Entry", "PAYMENT_ENTRY": "Payment Entry"}.get(doc.accounting_treatment)
    if not doctype or not frappe.has_permission(doctype, "submit"):
        frappe.throw(_("You need permission to submit the selected document."), frappe.PermissionError)
    movement = create_reviewed_draft(name, modified)
    if movement.get("erp_doctype") != doctype or movement.get("engine_state") != "DRAFT_READY" or movement.get("doc_status") != 0:
        frappe.throw(_("The created document still needs review."))
    try:
        posted = post_reviewed_draft(name, movement["modified"])
    except Exception as error:
        return {"status": "draft", "movement": movement, "post_error": str(error)}
    return {"status": "posted", "movement": movement, "posted": posted["posted"]}


@frappe.whitelist(methods=["POST"])
def create_and_post_own_transfer(name, modified):
    """Create and submit one journal for a reviewed pair of company bank legs."""
    _require("write")
    if not frappe.has_permission("Journal Entry", "submit"):
        frappe.throw(_("You need permission to submit a Journal Entry."), frappe.PermissionError)
    result = create_own_transfer_draft(name, modified)
    selected = frappe.get_doc(DOCTYPE, name)
    pair = (_data(selected.signals_json) or {}).get("paired_transfer") or {}
    debit_name = selected.name if selected.direction == "DEBIT" else pair.get("name")
    movement = get_movement(debit_name)
    try:
        posted = post_reviewed_draft(debit_name, movement["modified"])
    except Exception as error:
        return {"status": "draft", "journal": result["journal"], "post_error": str(error)}
    return {"status": "posted", "journal": result["journal"], "posted": posted["posted"]}


@frappe.whitelist(methods=["POST"])
def bulk_confirm_routes(items, mode):
    """Create drafts or post explicitly selected, still-valid confirmation rows."""
    _require("write")
    rows = _data(items)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100 or mode not in ("draft", "post"):
        frappe.throw(_("Choose Draft or Post for between one and 100 movements."))
    names = [str(row.get("name") or "") for row in rows if isinstance(row, dict)]
    if len(names) != len(rows) or not all(names) or len(set(names)) != len(names):
        frappe.throw(_("Each selected movement must appear once."))
    outcomes = []
    for index, row in enumerate(rows):
        savepoint = f"bank_router_bulk_{index}"
        frappe.db.savepoint(savepoint)
        try:
            doc = frappe.get_doc(DOCTYPE, row["name"])
            doc.check_permission("write")
            if str(doc.modified) != str(row.get("modified") or ""):
                frappe.throw(_("This movement changed. Refresh and review it again."))
            settings = _settings()
            candidate = _confirmation_candidate(doc, settings)
            if not candidate:
                frappe.throw(_("This movement is no longer ready for confirmation."))
            if row.get("reviewed_accounts") is not None and row.get("reviewed_accounts") != [candidate["debit"], candidate["credit"]]:
                frappe.throw(_("The proposed accounts changed. Refresh and review them again."))
            if row.get("reviewed_fees") is not None and row.get("reviewed_fees") != _confirmation_fees(candidate, settings):
                frappe.throw(_("The related fees changed. Refresh and review them again."))
            if candidate["kind"] == "own_transfer":
                result = create_own_transfer_draft(doc.name, str(doc.modified))
                status, error = "draft", ""
                if mode == "post":
                    pair = _data(doc.signals_json).get("paired_transfer") or {}
                    debit_name = doc.name if doc.direction == "DEBIT" else pair.get("name")
                    debit = get_movement(debit_name)
                    try:
                        post_reviewed_draft(debit_name, debit["modified"])
                        status = "posted"
                    except Exception as exc:
                        error = str(exc)
                outcome = {"name": doc.name, "status": status, "document": result["journal"], "error": error}
            else:
                biller = str((_data(doc.signals_json) or {}).get("biller_code") or "")
                identifier = frappe.db.get_value(IDENTIFIER, runtime.identity_key("SADAD_CODE", biller),
                                                 ["counterparty", "status"], as_dict=True) if biller else None
                counterparty = identifier.counterparty if identifier and identifier.status == "ACTIVE" else doc.get("counterparty") or ""
                route = candidate["kind"]
                result = decide_business_route(doc.name, str(doc.modified), {"business_route": route, "business_purpose": route,
                    "type": "EXPENSE", "treatment": "JOURNAL_ENTRY", "account": candidate["account"],
                    "counterparty": counterparty, "remember_default": "0"}, mode)
                outcome = {"name": doc.name, "status": result["status"], "document": result["movement"].get("erp_document"),
                           "error": result.get("post_error", "")}
            outcomes.append(outcome)
        except Exception as exc:
            frappe.db.rollback(save_point=savepoint)
            outcomes.append({"name": row["name"], "status": "held", "error": str(exc)})
        finally:
            frappe.db.release_savepoint(savepoint)
    return {"items": outcomes}


@frappe.whitelist(methods=["POST"])
def create_own_transfer_draft(name, modified):
    """Create one journal only after both unique bank legs and duplicate checks pass."""
    _require("write")
    if not frappe.has_permission("Journal Entry", "create"):
        frappe.throw(_("You need permission to create a Journal Entry."), frappe.PermissionError)
    first = frappe.get_doc(DOCTYPE, name)
    first.check_permission("write")
    if str(first.modified) != str(modified):
        frappe.throw(_("This movement changed. Refresh and try again."))
    signals = _data(first.signals_json) or {}
    paired = signals.get("paired_transfer") or {}
    other_name = str(paired.get("name") or "")
    if first.kind != "OWN_TRANSFER" or not other_name or other_name == name:
        frappe.throw(_("This movement does not have a unique paired company-bank transfer."))
    # Lock in stable order so concurrent reviews cannot create duplicate journals.
    for locked in sorted((name, other_name)):
        frappe.db.sql("SELECT name FROM `tabSNB Movement Review` WHERE name=%s FOR UPDATE", (locked,))
    first, second = frappe.get_doc(DOCTYPE, name), frappe.get_doc(DOCTYPE, other_name)
    first.check_permission("write")
    second.check_permission("write")
    if str(first.modified) != str(modified):
        frappe.throw(_("This movement changed. Refresh and try again."))
    if first.erp_document or second.erp_document:
        frappe.throw(_("A transfer leg already has a linked accounting document; review it first."))
    settings = _settings()
    index, children = runtime.load_index()
    pairs = runtime.pair_own_transfers(index, settings)
    if pairs.get(name, {}).get("name") != other_name or pairs.get(other_name, {}).get("name") != name:
        frappe.throw(_("The transfer no longer has one unique opposite bank leg."))
    if first.direction == second.direction or {first.direction, second.direction} != {"DEBIT", "CREDIT"}:
        frappe.throw(_("The paired movements must have opposite directions."))
    debit, credit = (first, second) if first.direction == "DEBIT" else (second, first)
    if abs(abs(flt(debit.amount)) - abs(flt(credit.amount))) > 0.005 or debit.currency != "SAR" or credit.currency != "SAR":
        frappe.throw(_("The paired movements must have the same SAR amount."))
    from_account = settings.scopes.get(debit.account_scope_hash or "")
    to_account = settings.scopes.get(credit.account_scope_hash or "")
    if not from_account or not to_account or from_account == to_account:
        frappe.throw(_("Both company bank accounts must be configured separately."))
    for account in (from_account, to_account):
        _check_link("Account", account)
        row = frappe.db.get_value("Account", account, ["company", "account_type", "disabled", "is_group", "account_currency"], as_dict=True)
        if not row or row.company != runtime.documents.COMPANY or row.account_type != "Bank" or row.disabled or row.is_group or row.account_currency != "SAR":
            frappe.throw(_("Both accounts must be enabled SAR company bank accounts."))
    source = _data(debit.source_json) or {}
    statement_key = source.get("statement_key") or debit.source_key
    if frappe.db.exists("Journal Entry", {"custom_pc_statement_key": statement_key, "docstatus": ["<", 2]}):
        frappe.throw(_("A Journal Entry already uses this bank statement key."))
    # Amount/date matches are not proof of a duplicate, but require review
    # before creation to avoid booking a historical transfer twice.
    ledger = runtime.Ledger(settings, min(runtime.getdate(debit.event_date), runtime.getdate(credit.event_date)),
                            max(runtime.getdate(debit.event_date), runtime.getdate(credit.event_date)))
    from_candidates = {row["name"] for row in ledger.candidates(from_account, runtime.getdate(debit.event_date))
                       if row["doctype"] == "Journal Entry" and abs(flt(row["amount"]) + abs(flt(debit.amount))) <= 0.005}
    to_candidates = {row["name"] for row in ledger.candidates(to_account, runtime.getdate(credit.event_date))
                     if row["doctype"] == "Journal Entry" and abs(flt(row["amount"]) - abs(flt(credit.amount))) <= 0.005}
    if from_candidates & to_candidates:
        frappe.throw(_("A Journal Entry already moves the same amount between these accounts near this date. Review it first."))
    if not frappe.has_permission("Payment Entry", "read"):
        frappe.throw(_("Payment Entry read access is required to check for an existing internal transfer."), frappe.PermissionError)
    day_start = min(runtime.getdate(debit.event_date), runtime.getdate(credit.event_date)) - runtime.dt.timedelta(days=7)
    day_end = max(runtime.getdate(debit.event_date), runtime.getdate(credit.event_date)) + runtime.dt.timedelta(days=7)
    existing_pe = frappe.db.exists("Payment Entry", {"payment_type": "Internal Transfer", "docstatus": ["<", 2],
        "paid_from": from_account, "paid_to": to_account, "paid_amount": ["between", [abs(flt(debit.amount)) - 0.005, abs(flt(debit.amount)) + 0.005]],
        "posting_date": ["between", [day_start, day_end]]})
    if existing_pe:
        frappe.throw(_("An internal Payment Entry already moves the same amount between these accounts near this date. Review it first."))
    fees = _fees_for([debit.name]).get(debit.name, [])
    if fees:
        _validate_fee_accounts(settings, fees)
    body = runtime.documents.own_transfer_journal({"key": statement_key, "amount": flt(debit.amount),
        "date": debit.event_date, "reference": source.get("reference") or ""}, from_account, to_account,
        fees, settings.fee_account, settings.vat_account)
    journal = frappe.get_doc(body)
    journal.insert()
    for doc in (debit, credit):
        doc.erp_doctype, doc.erp_document, doc.link_method = "Journal Entry", journal.name, "OWN_TRANSFER"
        doc.business_route, doc.business_purpose = "own_transfer", ""
        doc.engine_state, doc.decision_type = "DRAFT_READY", ""
        doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(),
            "previous_json": "{}", "decision_json": _json({"own_transfer_journal": journal.name, "paired_movement": credit.name if doc.name == debit.name else debit.name})})
        doc.flags.snb_router_write = True
        doc.save()
    return {"journal": journal.name, "movements": [debit.name, credit.name]}


@frappe.whitelist(methods=["POST"])
def clear_missing_document(name, modified):
    """Clear only a document proven absent, preserving its identity in the audit."""
    _require("write")
    doc = _lock(name, modified)
    doctype, document = doc.erp_doctype, doc.erp_document
    if doctype not in ("Payment Entry", "Journal Entry") or not document:
        frappe.throw(_("This movement has no supported linked document."))
    if not frappe.has_permission(doctype, "read"):
        frappe.throw(_("You need permission to read the linked document type."), frappe.PermissionError)
    if frappe.db.exists(doctype, document):
        frappe.throw(_("The linked document still exists. Review it before unlinking."))
    candidates = _data(doc.candidates_json) or {}
    candidates["rejected"] = sorted(set(candidates.get("rejected") or []) | {document})
    hint = _data(doc.erp_hint_json) or {}
    if hint.get("linked_doc") == document:
        hint["linked_doc"] = ""
        hint["readback_status"] = "NOT_LINKED"
    doc.candidates_json, doc.erp_hint_json = _json(candidates), _json(hint)
    doc.erp_doctype = doc.erp_document = doc.link_method = ""
    doc.engine_state, doc.decision_type = "PENDING", ""
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(),
                         "previous_json": _json({"missing_document": document, "doctype": doctype}),
                         "decision_json": _json({"cleared_missing_document": True})})
    doc.flags.snb_router_write = True
    doc.save()
    return get_movement(name)


@frappe.whitelist(methods=["POST"])
def bulk_clear_missing_documents(items):
    """Clear an explicit page of absent documents; any unsafe row aborts the request."""
    _require("write")
    rows = _data(items)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100:
        frappe.throw(_("Choose between 1 and 100 movements."))
    names = [str(r.get("name") or "") for r in rows if isinstance(r, dict)]
    if len(names) != len(rows) or any(not n for n in names) or len(set(names)) != len(names):
        frappe.throw(_("Each selected movement must be unique."))
    for item in rows:
        if not item.get("modified"):
            frappe.throw(_("Refresh the movements before clearing links."))
        clear_missing_document(item["name"], item["modified"])
    return {"cleared": len(rows)}


@frappe.whitelist(methods=["POST"])
def unlink_movement(name, modified):
    """The automatic link is wrong: remember that and look again. The document is never offered for this line again."""
    _require("write")
    doc = _lock(name, modified)
    if not doc.erp_document:
        frappe.throw(_("This movement has no linked document."))
    cands = _data(doc.candidates_json) or {}
    cands.setdefault("rejected", [])
    cands["rejected"] = sorted(set(cands["rejected"]) | {doc.erp_document})
    doc.candidates_json = _json(cands)
    doc.erp_doctype = doc.erp_document = doc.link_method = ""
    doc.engine_state = "PENDING"
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(), "previous_json": _json({"unlinked": cands["rejected"][-1]}), "decision_json": "{}"})
    doc.flags.snb_router_write = True
    doc.save()
    runtime.run("main", 0, 5, names=[doc.name])
    return get_movement(name)


@frappe.whitelist(methods=["POST"])
def pick_document(name, modified, doctype, document):
    """Choose one of the offered candidates for a line with several plausible documents."""
    _require("write")
    doc = _lock(name, modified)
    offered = {(c["doctype"], c["name"]) for c in (_data(doc.candidates_json) or {}).get("documents", [])}
    if (doctype, document) not in offered:
        frappe.throw(_("That document was not offered for this movement."))
    claimed = frappe.db.sql("SELECT name FROM `tabSNB Movement Review` WHERE erp_doctype=%s AND erp_document=%s AND name!=%s FOR UPDATE",
                            (doctype, document, name))
    if claimed:
        frappe.throw(_("This document is already linked to another movement. Refresh and review the match."))
    doc.erp_doctype, doc.erp_document, doc.link_method = doctype, document, "MANUAL"
    doc.append("audit", {"reviewer": frappe.session.user, "reviewed_at": now_datetime(), "previous_json": "{}", "decision_json": _json({"linked": document})})
    doc.flags.snb_router_write = True
    doc.save()
    runtime.run("main", 0, 5, names=[doc.name])
    return get_movement(name)


def _verified_employee_proposals(rows, get_cp):
    """Payees not yet tied to an Employee whose Sheet Am label is verified against ERP: {counterparty: proposal}."""
    found, conflicts = {}, set()
    for r in rows:
        cp = get_cp(r["counterparty"]) if r.get("counterparty") else None
        if not cp or cp.get("employee") or cp.get("custody_account") or cp.get("is_company") or cp.get("supplier") or cp.get("customer"):
            continue
        mapping = (_data(r.get("recognition_json")) or {}).get("am_beneficiary_mapping") or {}
        match = _verified_payee_custody(mapping, cp.get("am_key"))
        if not match:
            continue
        if r["counterparty"] in found and any(found[r["counterparty"]].get(k) != match.get(k) for k in ("employee", "account")):
            conflicts.add(r["counterparty"])
            continue
        entry = found.setdefault(r["counterparty"], {**match, "counterparty": r["counterparty"], "payee": cp.get("display_name") or "", "movements": []})
        entry["movements"].append(r["name"])
    for name in conflicts:
        found.pop(name, None)
    return found


@frappe.whitelist(methods=["POST"])
def bulk_confirm_verified_employees(apply=0):
    """Tie every payee whose Sheet Am Employee label is verified against ERP to that Employee and custody ledger, in one decision.

    Dry run unless apply=1. Only the Employee and custody account are stored: an untagged payment still asks Finance per line.
    """
    _require("write")
    from sig_warehouse.sig_warehouse.pc_funding import _active_employee, _require_finance
    _require_finance()
    rows = frappe.get_list(DOCTYPE, filters={"engine_state": "NEEDS_YOU", "direction": "DEBIT",
                          "kind": ["in", ["PETTY_CASH", "UNKNOWN", "EXPENSE_PAYMENT", "EMPLOYEE"]]},
                          fields=["name", "counterparty", "recognition_json"], limit_page_length=0)
    cache = {}

    def get_cp(name):
        if name not in cache:
            cache[name] = frappe.db.get_value(COUNTERPARTY, name, ["display_name", "am_key", "employee", "custody_account", "is_company", "supplier", "customer"], as_dict=True)
        return cache[name]
    found = _verified_employee_proposals(rows, get_cp)
    summary = [{"counterparty": p["counterparty"], "payee": p["payee"], "employee": p["employee"], "name": p["name"], "account": p["account"],
                "lines": len(p["movements"])} for p in found.values()]
    if str(apply) not in ("1", "true", "True"):
        return {"applied": 0, "payees": summary}
    done, names = 0, []
    for cp_name, p in found.items():
        if _active_employee(p["employee"], runtime.documents.COMPANY) != p["account"]:
            continue                                   # ownership changed since it was read
        cp = frappe.get_doc(COUNTERPARTY, cp_name)
        if cp.employee or cp.custody_account:
            continue
        cp.employee, cp.custody_account = p["employee"], p["account"]
        cp.flags.bank_router_write = True
        cp.save(ignore_permissions=True)
        done += 1
        names += p["movements"]
    for start in range(0, len(names), 100):
        runtime.run("main", 0, 100, names=names[start:start + 100], review_only=True)
    return {"applied": done, "payees": summary}


NAME_FORMATS = ("IPS_LOCAL", "LARGE_LOCAL", "INTERNAL_SNB")


def _exact_name_confirmations(rows, owners):
    """Unidentified lines whose statement name is held by exactly one payee: {(format, name): {counterparty, kind, value, movements}}.

    owners maps a normalized name to the set of active payees holding it. A line that two payees claim is left alone.
    """
    found, claimed = {}, {}
    for r in rows:
        signals = _data(r.get("signals_json")) or {}
        fmt = signals.get("format") or ""
        if fmt not in NAME_FORMATS:
            continue
        for kind, value in signals.get("identifiers") or []:
            key = hint_key("NAME", value)
            holders = owners.get(key) or set()
            if kind != "NAME" or len(key) < 4 or len(holders) != 1:
                continue
            cp = next(iter(holders))
            claimed.setdefault(r["name"], set()).add(cp)
            entry = found.setdefault((fmt, key), {"counterparty": cp, "kind": "NAME_" + fmt, "value": str(value), "movements": []})
            entry["movements"].append(r["name"])
    for entry in found.values():
        entry["movements"] = [m for m in entry["movements"] if len(claimed[m]) == 1]
    return {k: v for k, v in found.items() if v["movements"]}


def _plan_routes(items):
    """Validate reviewed route decisions for payees. Returns (ready, held); nothing is written."""
    ready, held = [], []
    for item in items:
        route = str(item.get("route") or "")
        direction = str(item.get("direction") or "DEBIT").upper()
        purpose = str(item.get("purpose") or "").strip().upper()[:40]
        account = str(item.get("account") or "")
        name = str(item.get("counterparty") or "")
        why = ""
        if business_routes.ROUTES.get(route) != direction:
            why = "unknown route or wrong direction"
        elif not frappe.db.get_value(COUNTERPARTY, name, "status") == "ACTIVE":
            why = "payee is not active"
        else:
            details = frappe.db.get_value("Account", account, ["company", "disabled", "is_group"], as_dict=True) if account else None
            if not details or details.company != runtime.documents.COMPANY or details.disabled or details.is_group:
                why = "account is not an enabled leaf account of this company"
        if not why:
            existing = [r for r in frappe.get_doc(COUNTERPARTY, name).get("confirmed_routes") or []
                        if r.direction == direction and (r.purpose or "").strip().upper() == purpose]
            if existing and (existing[0].route, existing[0].account or "") != (route, account):
                why = "a different route is already confirmed for this purpose"
            elif existing:
                continue
        (held if why else ready).append({**item, "route": route, "direction": direction, "purpose": purpose, **({"why": why} if why else {})})
    return ready, held


@frappe.whitelist(methods=["POST"])
def bulk_prepare_payees(apply=0, routes=None):
    """Prepare payees Finance has already decided on. Dry run unless apply=1; nothing is drafted, linked or submitted.

    1. A statement name that exactly one active payee holds is confirmed for that payee (NAME_<format>), so the next run
       identifies the payee; name-only Local transfers no longer ask who the payee is on every line.
    2. `routes` ([{counterparty, route, purpose, account, treatment}]) are remembered as that payee's confirmed route, like
       the first reviewed decision would; an existing different route is never overwritten.
    """
    _require("write")
    from sig_warehouse.sig_warehouse.pc_funding import _require_finance
    _require_finance()
    commit = str(apply) in ("1", "true", "True")
    items = _data(routes) or []
    if not isinstance(items, list) or len(items) > 100 or not all(isinstance(i, dict) for i in items):
        frappe.throw(_("Give at most 100 route decisions."))
    active = {r.name for r in frappe.get_all(COUNTERPARTY, filters={"status": "ACTIVE"}, fields=["name"], limit_page_length=0)}
    owners = {}
    for r in frappe.get_all(IDENTIFIER, filters={"status": ["!=", "REVOKED"], "kind": ["like", "NAME%"]},
                            fields=["counterparty", "normalized"], limit_page_length=0):
        if r.counterparty in active:
            owners.setdefault(r.normalized, set()).add(r.counterparty)
    rows = frappe.get_list(DOCTYPE, filters={"direction": "DEBIT", "counterparty": ["is", "not set"], "engine_state": ["in", ["NEEDS_YOU", "PENDING"]]},
                           fields=["name", "signals_json"], limit_page_length=0)
    names = _exact_name_confirmations(rows, owners)
    ready, held = _plan_routes(items)
    summary = {"names": [{"counterparty": v["counterparty"], "kind": v["kind"], "value": v["value"], "lines": len(v["movements"])} for v in names.values()],
               "routes": ready, "held": held}
    if not commit:
        return {"applied": 0, **summary}
    created, touched = 0, []
    for entry in names.values():
        key = runtime.identity_key(entry["kind"], entry["value"])
        owner = frappe.db.exists(IDENTIFIER, key) and frappe.db.get_value(IDENTIFIER, key, "counterparty")
        if owner and owner != entry["counterparty"]:
            held.append({**entry, "movements": len(entry["movements"]), "why": "name already belongs to another payee"})
            continue
        if not owner:
            ident = frappe.get_doc({"doctype": IDENTIFIER, "identity_key": key, "counterparty": entry["counterparty"], "kind": entry["kind"],
                                    "value": entry["value"][:140], "normalized": hint_key(entry["kind"], entry["value"]), "status": "ACTIVE",
                                    "source": "ROUTER", "first_seen": frappe.utils.nowdate()})
            ident.flags.bank_router_write = True
            ident.insert(ignore_permissions=True)
            created += 1
        touched += entry["movements"]
    remembered = 0
    for item in ready:
        cp = frappe.get_doc(COUNTERPARTY, item["counterparty"])
        _remember_business_route(cp, types.SimpleNamespace(direction=item["direction"]),
                                 {"business_route": item["route"], "business_purpose": item["purpose"]},
                                 item.get("treatment") or "JOURNAL_ENTRY", {"account": item["account"]})
        cp.flags.bank_router_write = True
        cp.save(ignore_permissions=True)
        remembered += 1
    for start in range(0, len(touched), 100):
        runtime.run("main", 0, 100, names=touched[start:start + 100], review_only=True)
    return {"applied": 1, "identifiers_created": created, "routes_remembered": remembered, **summary, "held": held}


@frappe.whitelist(methods=["POST"])
def bulk_confirm_unique_matches(items):
    """Link only rows already showing exactly one eligible ledger candidate; never create a document."""
    _require("write")
    items = _data(items)
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        frappe.throw(_("Select between 1 and 100 movements."))
    results = []
    for item in items:
        if not isinstance(item, dict) or not item.get("name"):
            results.append({"name": "", "status": "INVALID"})
            continue
        doc = frappe.get_doc(DOCTYPE, item["name"])
        doc.check_permission("write")
        candidates = (_data(doc.candidates_json) or {}).get("documents", [])
        if doc.engine_state != "NEEDS_YOU" or doc.decision_type != "PICK_DOCUMENT" or len(candidates) != 1:
            results.append({"name": doc.name, "status": "HELD", "reason": "not a unique offered document"})
            continue
        c = candidates[0]
        try:
            pick_document(doc.name, str(doc.modified), c["doctype"], c["name"])
            results.append({"name": doc.name, "status": "LINKED", "document": c["name"]})
        except Exception as error:
            results.append({"name": doc.name, "status": "FAILED", "reason": str(error)[:220]})
    return {"results": results, "linked": sum(r["status"] == "LINKED" for r in results),
            "held": sum(r["status"] == "HELD" for r in results)}


@frappe.whitelist(methods=["POST"])
def save_note(name, modified, notes):
    _require("write")
    doc = _lock(name, modified)
    doc.notes = str(notes or "").strip()[:2000]
    doc.flags.snb_router_write = True
    doc.save()
    return get_movement(name)


@frappe.whitelist()
def list_counterparties(query="", start=0, limit=50):
    _require("read")
    term = str(query or "").strip()
    return frappe.get_list(COUNTERPARTY, or_filters={"display_name": ["like", f"%{term}%"]} if term else None,
                           fields=["name", "display_name", "status", "supplier", "customer", "expense_account", "default_treatment", "is_company", "is_employee", "handler"],
                           order_by="display_name asc", start=max(0, int(start)), page_length=min(100, max(1, int(limit))))


@frappe.whitelist()
def get_supplier_payment_references(name, supplier, company):
    """Permission-filtered submitted SAR PO/PI references for one debit (unchanged from the earlier release)."""
    _require("read")
    movement = frappe.get_doc(DOCTYPE, name)
    movement.check_permission("read")
    if movement.direction != "DEBIT":
        frappe.throw(_("Payment references are available only for outgoing bank movements."))
    supplier, company = str(supplier or "").strip(), str(company or "").strip()
    if not supplier or not company:
        return {"purchase_orders": [], "purchase_invoices": []}
    _check_link("Supplier", supplier)
    _check_link("Company", company)
    common = {"supplier": supplier, "company": company, "currency": movement.currency, "docstatus": 1}
    orders = frappe.get_list("Purchase Order", filters=common, fields=["name", "transaction_date", "currency", "grand_total", "advance_paid", "status"],
                             order_by="transaction_date desc", page_length=100)
    invoices = frappe.get_list("Purchase Invoice", filters={**common, "outstanding_amount": [">", 0]},
                               fields=["name", "posting_date", "currency", "grand_total", "outstanding_amount", "status"],
                               order_by="posting_date desc", page_length=100)
    return {"purchase_orders": orders, "purchase_invoices": invoices}
