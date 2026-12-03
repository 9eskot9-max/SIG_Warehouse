"""Offline checks for the supplier invoice inbox rules (no Frappe needed)."""

from sig_warehouse.sig_accounting import supplier_inbox_rules as rules


def item(**kw):
    base = {"name": "A", "supplier": "Suhaili", "invoice_number": "INV-0042", "invoice_date": "2026-11-20",
            "total_amount": 1401.85, "vat_amount": 182.85, "supplier_vat_number": "300000000000003",
            "purchase_receipt": "MAT-PRE-1", "source_media_url": "https://cdn/x.jpg"}
    base.update(kw)
    return base


def test_clean_invoice_has_no_reasons():
    assert rules.exceptions(item()) == []
    assert rules.can_create_draft([])


def test_vat_tolerates_one_halala_rounding():
    # The Wafeq trial receipt: 78.30 net, 11.74 VAT printed (15% = 11.745)
    assert rules.vat_consistent(90.04, 11.74)
    assert not rules.vat_consistent(1000, 100)


def test_no_po_limit_is_before_vat():
    assert not rules.needs_po(23000, 3000)        # 20,000 net: receipt is enough
    assert rules.needs_po(23000.12, 3000)
    reasons = rules.exceptions(item(total_amount=34500, vat_amount=4500, purchase_receipt="MAT-PRE-1"))
    assert "needs_po" in reasons and not rules.can_create_draft(reasons)


def test_unmatched_and_unknown_supplier_block():
    reasons = rules.exceptions(item(supplier=None, purchase_receipt=None))
    assert {"unknown_supplier", "no_receipt_or_po"} <= set(reasons)
    assert not rules.can_create_draft(reasons)
    # Warnings alone do not block
    assert rules.can_create_draft(rules.exceptions(item(invoice_number="", supplier_vat_number="")))


def test_duplicates():
    me = item()
    assert rules.duplicate_reasons(me, [item(name="B", invoice_number="inv 42", source_media_url="https://cdn/z.jpg")]) == [{"kind": "same_invoice_number", "name": "B"}]
    assert rules.duplicate_reasons(me, [item(name="B", invoice_number="X", supplier="Other")]) == [{"kind": "same_file", "name": "B"}]
    other = item(name="B", invoice_number="X", source_media_url="https://cdn/y.jpg")
    assert rules.duplicate_reasons(me, [other]) == [{"kind": "same_supplier_date_amount", "name": "B"}]
    assert rules.duplicate_reasons(me, [me]) == []
    assert rules.duplicate_reasons(me, [], [{"name": "PI-1", "supplier": "Suhaili", "bill_no": "INV-42"}]) == [{"kind": "invoice_in_erp", "name": "PI-1"}]
    assert "possible_duplicate" in rules.exceptions(me, duplicates=[{"kind": "same_file", "name": "B"}])


def test_suggested_basis_needs_exactly_one_exact_document():
    docs = {"receipts": [{"doctype": "Purchase Receipt", "name": "R1", "exact": True}, {"doctype": "Purchase Receipt", "name": "R2", "exact": False}],
            "orders": [{"doctype": "Purchase Order", "name": "P1", "exact": True}]}
    assert rules.suggested_basis(1401.85, 182.85, docs) == ("Purchase Receipt", "R1")
    assert rules.suggested_basis(34500, 4500, docs) == ("Purchase Order", "P1")
    docs["receipts"][1]["exact"] = True
    assert rules.suggested_basis(1401.85, 182.85, docs) is None
    assert rules.suggested_basis(1, 0, None) is None


def test_bank_match_rank():
    me = item()
    assert rules.bank_match_rank(me, {"amount": -1401.85, "party_type": "Supplier", "party": "Suhaili"}) == 2
    assert rules.bank_match_rank(me, {"amount": 1402.2, "counterparty_supplier": "Suhaili"}) == 2
    assert rules.bank_match_rank(me, {"amount": 1401.85, "party_type": "Employee", "party": "Suhaili"}) == 1
    assert rules.bank_match_rank(me, {"amount": 1500}) == 0
