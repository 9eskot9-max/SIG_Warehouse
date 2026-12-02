"""2 Dec 2026 system audit fixes: one closed shape, invoice submit/cancel hooks, app-owned scheduled jobs."""
import importlib
import sys
import types

import pytest


def _fake_frappe(monkeypatch, **extra):
    fake = types.ModuleType("frappe")
    fake.whitelist = lambda *a, **k: (lambda fn: fn)
    fake.session = types.SimpleNamespace(user="finance@example.com")
    fake.utils = types.SimpleNamespace(now=lambda: "2026-12-02 10:00:00")
    fake.log_error = lambda **kw: fake.logged.append(kw)
    fake.get_traceback = lambda: "trace"
    fake.logged = []
    for key, value in extra.items():
        setattr(fake, key, value)
    monkeypatch.setitem(sys.modules, "frappe", fake)
    for name in ("tawal_invoice_hooks", "tawal_invoice_evidence", "payment_state"):
        sys.modules.pop("sig_warehouse.sig_warehouse." + name, None)
    return fake


def test_close_and_reopen_shapes_are_complete():
    from sig_warehouse.sig_warehouse.cycle_close import close_fields, reopen_fields
    closed = close_fields("2026-12-02 10:00:00", "u", "Cancelled")
    assert (closed["terminal"], closed["sig_lifecycle"], closed["sig_close_outcome"], closed["stage"]) == (1, "Closed", "Cancelled", "5 - Closed")
    assert closed["closed_on"] == "2026-12-02" and closed["last_event_code"] == "SITE_CLOSED"
    reopened = reopen_fields("4 - Invoicing")
    assert (reopened["terminal"], reopened["sig_lifecycle"], reopened["sig_close_outcome"]) == (0, "Open", "")


def _doc(customer="Telecommunications Towers Company / Tawal", test=0):
    data = {"customer": customer, "custom_tawal_test": test,
            "items": [{"custom_source_row_key": "R1", "amount": 100}, {"custom_source_row_key": "R2", "amount": 50}]}
    return types.SimpleNamespace(name="SIG-SINV-26-170", get=lambda key, default=None: data.get(key, default))


def test_submit_closes_every_reserved_cycle_and_survives_a_failure(monkeypatch):
    links = [types.SimpleNamespace(cycle="C1", source_row_key="R1"), types.SimpleNamespace(cycle="C2", source_row_key="R2")]
    fake = _fake_frappe(monkeypatch, get_all=lambda *a, **k: links)
    hooks = importlib.import_module("sig_warehouse.sig_warehouse.tawal_invoice_hooks")
    calls = []

    def closer(cycle, invoice, key, seq, amount, user, now, batch):
        calls.append((cycle, invoice, key, seq, amount, batch))
        if cycle == "C1":
            raise RuntimeError("boom")
        return True
    monkeypatch.setattr(hooks, "close_invoice_cycle", closer)
    hooks.close_cycles_on_submit(_doc())
    assert [c[0] for c in calls] == ["C1", "C2"] and calls[1][4] == 50 and calls[1][5] == "TAWAL-SIG-SINV-26-170-C"
    assert len(fake.logged) == 1     # the failure is logged, never raised into the submit


@pytest.mark.parametrize("doc", [_doc("Other Customer"), _doc(test=1)])
def test_submit_ignores_other_customers_and_test_invoices(monkeypatch, doc):
    _fake_frappe(monkeypatch, get_all=lambda *a, **k: pytest.fail("must not look up links"))
    hooks = importlib.import_module("sig_warehouse.sig_warehouse.tawal_invoice_hooks")
    hooks.close_cycles_on_submit(doc)
    hooks.reopen_cycles_on_cancel(doc)


def test_cancel_reopens_only_closed_cycles_closed_by_that_invoice(monkeypatch):
    cycles = {n: types.SimpleNamespace(terminal=t, invoice_at=inv, comments=[], saved=0,
                                       get=lambda key, n=n: cycles[n].invoice_at if key == "invoice_at" else None)
              for n, t, inv in (("C1", 1, "2026-11-24"), ("C2", 0, None), ("C3", 1, None))}
    for c in cycles.values():
        c.update = lambda values, c=c: c.__dict__.update(values)
        c.save = lambda **kw: None
        c.add_comment = lambda kind, text, c=c: c.comments.append(text)
    seen = {}

    def get_all(doctype, filters=None, **kw):
        seen.update(filters)
        return [types.SimpleNamespace(cycle=n) for n in ("C1", "C2", "C3")]
    _fake_frappe(monkeypatch, get_all=get_all, get_doc=lambda doctype, name: cycles[name])
    hooks = importlib.import_module("sig_warehouse.sig_warehouse.tawal_invoice_hooks")
    hooks.reopen_cycles_on_cancel(_doc())
    assert seen["artifact_ref"] == ["like", "TAWAL_INVOICE_ROW_CLOSE|SIG-SINV-26-170|%"]
    assert (cycles["C1"].terminal, cycles["C1"].sig_lifecycle, cycles["C1"].stage) == (0, "Open", "4 - Invoicing")
    assert (cycles["C3"].terminal, cycles["C3"].stage) == (0, "3 - Handover")
    assert cycles["C2"].comments == [] and len(cycles["C1"].comments) == 1


@pytest.mark.parametrize("row, expected", [
    ({"docstatus": 0}, ("Draft", "")),
    ({"docstatus": 2}, ("Cancelled", "")),
    ({"docstatus": 1, "is_return": 1}, ("Return", "")),
    ({"docstatus": 1, "grand_total": 100, "outstanding_amount": 0}, ("Paid", "Confirmed")),
    ({"docstatus": 1, "grand_total": 100, "outstanding_amount": 40}, ("Partly Paid", "Confirmed")),
    ({"docstatus": 1, "grand_total": 100, "outstanding_amount": 100}, ("Unpaid", "Unlinked")),
    ({"docstatus": 1, "grand_total": 100, "outstanding_amount": 40, "custom_link_confidence": "Approximate-Legacy"},
     ("Partly Paid", "Approximate-Legacy")),
])
def test_payment_state_rules(monkeypatch, row, expected):
    _fake_frappe(monkeypatch)
    from sig_warehouse.sig_warehouse.payment_state import expected_state
    assert expected_state(row) == expected


def test_refresh_writes_only_stale_rows(monkeypatch):
    rows = [types.SimpleNamespace(name="A", docstatus=1, is_return=0, grand_total=100, outstanding_amount=0,
                                  custom_payment_state="Unpaid", custom_link_confidence="Unlinked",
                                  get=lambda k, d=None: {"docstatus": 1, "is_return": 0, "grand_total": 100, "outstanding_amount": 0,
                                                         "custom_link_confidence": "Unlinked"}.get(k, d)),
            types.SimpleNamespace(name="B", docstatus=1, is_return=0, grand_total=100, outstanding_amount=100,
                                  custom_payment_state="Unpaid", custom_link_confidence="Unlinked",
                                  get=lambda k, d=None: {"docstatus": 1, "is_return": 0, "grand_total": 100, "outstanding_amount": 100,
                                                         "custom_link_confidence": "Unlinked"}.get(k, d))]
    written = []
    db = types.SimpleNamespace(set_value=lambda dt, name, values, update_modified=True: written.append((name, values)),
                               commit=lambda: None)
    _fake_frappe(monkeypatch, get_all=lambda *a, **k: rows, db=db)
    from sig_warehouse.sig_warehouse.payment_state import refresh_payment_states
    assert refresh_payment_states() == 1
    assert written == [("A", {"custom_payment_state": "Paid", "custom_link_confidence": "Confirmed"})]


def test_expiry_description_and_priority(monkeypatch):
    fake = _fake_frappe(monkeypatch)
    utils = types.ModuleType("frappe.utils")
    utils.getdate, utils.today = lambda v: v, lambda: "2026-12-02"
    monkeypatch.setitem(sys.modules, "frappe.utils", utils)
    fake.utils = utils
    sys.modules.pop("sig_warehouse.sig_hr.expiry_todos", None)
    from sig_warehouse.sig_hr.expiry_todos import describe
    emp = {"name": "HR-EMP-1", "employee_name": "Ali", "custom_iqama_number": "123"}
    assert describe("Iqama", "f", emp, "2026-12-10", 8)[0] == "High"
    assert describe("Iqama", "f", emp, "2026-12-30", 28)[0] == "Medium"
    assert "OVERDUE 3d" in describe("Passport", "f", emp, "2026-11-29", -3)[1]
    assert "EXPIRES TODAY" in describe("Passport", "f", emp, "2026-12-02", 0)[1]


def test_repair_outcome_only_from_invoice_closures(monkeypatch):
    _fake_frappe(monkeypatch)
    from sig_warehouse.sig_warehouse.patches.v1_0.structural_fixes_20261202 import invoice_outcome
    assert invoice_outcome(["Tawal Invoice Backfill"]) == "Completed"
    assert invoice_outcome(["operations_workbench", "TAWAL_INVOICE_ROW_CLOSE"]) == "Completed"
    assert invoice_outcome(["sig_close_cycles"]) == "" and invoice_outcome([]) == ""
