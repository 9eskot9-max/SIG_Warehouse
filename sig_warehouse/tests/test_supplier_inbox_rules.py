"""Offline checks for the supplier invoice inbox rules (no Frappe needed)."""

from sig_warehouse.sig_accounting import supplier_inbox_rules as rules


def item(**kw):
    base = {"name": "A", "supplier": "Suhaili", "invoice_number": "INV-0042", "invoice_date": "2026-11-20",
            "total_amount": 1401.85, "vat_amount": 182.85, "supplier_vat_number": "300000000000003",
            "receipts": ["MAT-PRE-1"], "source_media_url": "https://cdn/x.jpg"}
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
    reasons = rules.exceptions(item(total_amount=34500, vat_amount=4500))
    assert "needs_po" in reasons and not rules.can_create_draft(reasons)


def test_unmatched_and_unknown_supplier_block():
    reasons = rules.exceptions(item(supplier=None, receipts=[]))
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


ROWS = [{"name": "r1", "item_code": "CBL-NYY-4X16", "item_name": "Cable NYY 4x16 mm", "pending_qty": 50, "rate": 42.0},
        {"name": "r2", "item_code": "LUG-16", "item_name": "Copper lug 16 mm", "pending_qty": 20, "rate": 3.5}]


def test_ocr_lines_derive_missing_figures():
    lines = rules.ocr_lines('{"lines": [{"description": "Cable", "qty": 2, "net_amount": 100}, {"description": "x", "unit_price": 5, "amount": 20}, "junk"]}')
    assert lines[0]["rate"] == 50 and lines[1]["qty"] == 4
    assert rules.ocr_lines("not json") == [] and rules.ocr_lines(None) == []


def test_pairing_is_one_to_one_by_words_qty_and_price():
    lines = [{"description": "COPPER LUG 16MM", "qty": 20, "rate": 3.5, "amount": 70},
             {"description": "NYY cable 4x16", "qty": 50, "rate": 42, "amount": 2100}]
    pairs = rules.pair_lines(lines, ROWS)
    assert [(p["line"], p["row"]) for p in pairs] == [(0, "r2"), (1, "r1")]
    assert rules.line_reasons(lines, ROWS, pairs, net=2170) == []
    # Nothing in common: no pair, so the line is flagged instead of guessed
    odd = [{"description": "Transport charges", "qty": 1, "rate": 300, "amount": 300}]
    assert rules.pair_lines(odd, ROWS) == []
    assert rules.line_reasons(odd, ROWS, [], net=300) == ["unpaired_line"]
    # One line and one receipt line always pair
    assert rules.pair_lines(odd, ROWS[:1])[0]["row"] == "r1"


def test_line_tolerance_qty_and_zero_value_receipt():
    pair = [{"line": 0, "row": "r1"}]
    within = [{"description": "cable", "qty": 50, "rate": 42.8, "amount": 2140}]   # +1.9%, SAR 40
    assert rules.line_reasons(within, ROWS, pair) == []
    over_pct = [{"description": "cable", "qty": 50, "rate": 43.0, "amount": 2150}]  # +2.4%
    assert rules.line_reasons(over_pct, ROWS, pair) == ["price_variance"]
    big = [{"name": "r9", "item_code": "GEN", "item_name": "Generator", "pending_qty": 1, "rate": 15000.0}]
    assert rules.line_reasons([{"description": "gen", "qty": 1, "rate": 15250, "amount": 15250}], big, [{"line": 0, "row": "r9"}]) == ["price_variance"]  # 1.7% but SAR 250
    too_many = [{"description": "cable", "qty": 60, "rate": 42, "amount": 2520}]
    assert rules.line_reasons(too_many, ROWS, pair) == ["over_qty"]
    zero = [dict(ROWS[0], rate=0)]
    assert rules.line_reasons(within, zero, pair) == ["zero_value_receipt"]
    assert "over_qty" in rules.BLOCKING and "price_variance" in rules.MANAGER_ONLY


def test_auto_post_only_for_exact_small_invoices():
    lines = [{"description": "cable", "qty": 1, "rate": 1219, "amount": 1219}]
    ok, why = rules.auto_post_check(item(), [], True, lines)
    assert ok and why == []
    ok, why = rules.auto_post_check(item(total_amount=11500, vat_amount=1500), [], True, lines)
    assert not ok and why == ["over_auto_limit"]
    ok, why = rules.auto_post_check(item(), ["price_variance"], False, [])
    assert why == ["supplier_not_by_vat", "no_lines_read", "price_variance"]
