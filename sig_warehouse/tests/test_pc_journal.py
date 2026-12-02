"""Offline accounting boundaries; native Frappe/DB/UAT are separate release checks."""

import datetime as dt
import importlib
import json
from pathlib import Path
import sys
import types

import pytest

from sig_warehouse.sig_warehouse import pc_clearance_rules as rules
from sig_warehouse.sig_warehouse.employee_phones import PhoneDirectory


ROOT = Path(__file__).resolve().parents[1]
STAMP = "2026-10-19 13:00:00"


class Denied(Exception):
    pass


def test_hamid_non_finance_scope_preserves_own_and_finance_boundaries(app):
    module, _, _, _ = app
    actor = Record(name="HR-EMP-00006")
    context = {"user": "hamid.j@sigtele.com", "actor": actor,
               "scopes": {"employees": {}}, "scope_error": ""}
    assert module._in_scope(Record(name="HR-EMP-00100", department="Operations - SIG"), context)
    assert not module._in_scope(Record(name="HR-EMP-00101", department="Accounts - SIG"), context)
    assert not module._in_scope(Record(name="HR-EMP-00102", department=None), context)
    assert not module._in_scope(Record(name="HR-EMP-00006", department="Warehousing - SIG"), context)
    context["scope_error"] = "Invalid routing"
    assert not module._in_scope(Record(name="HR-EMP-00100", department="Operations - SIG"), context)


class Record(dict):
    __getattr__ = dict.get

    def set(self, key, value):
        self[key] = value

    def check_permission(self, ptype):
        self.trace.append(("permission", self.doctype, ptype))
        if self.doctype == "SIG PC Transaction" and ptype == "read" and self.fake.deny_read:
            raise Denied("Native receipt read denied")

    def insert(self, **kwargs):
        assert kwargs == {}, "Accounting insertion must use native permissions"
        assert getattr(self.fake.flags, "sig_pc_journal_create_receipt", None) == self.custom_pc_receipt
        if self.fake.deny_insert:
            raise Denied("Native Journal Entry create denied")
        self["name"], self["docstatus"] = "JE-PC-1", 0
        self.fake.journals[self.name] = self
        self.trace.append(("insert", self.doctype))
        return self

    def save(self, **kwargs):
        assert kwargs == {"ignore_permissions": True}
        self.trace.append(("save", self.doctype))
        self["modified"] = "2026-10-19 13:05:00"
        return self

    def add_comment(self, comment_type, text):
        self.trace.append(('comment', comment_type, text))


@pytest.fixture
def app(monkeypatch):
    fake = types.ModuleType("frappe")
    fake.whitelist = lambda **kwargs: lambda fn: fn
    fake.PermissionError = Denied
    fake.session = types.SimpleNamespace(user="reviewer@example.com")
    fake.flags = types.SimpleNamespace()
    fake.deny_insert, fake.deny_read, fake.journals, fake.trace, fake.legacy = False, False, {}, [], []

    def throw(message, exc=None):
        raise (exc or RuntimeError)(message)

    fake.throw = throw
    utils = types.ModuleType("frappe.utils")
    utils.cint = lambda value: int(value or 0)
    utils.get_datetime = lambda value: dt.datetime.fromisoformat(str(value))
    utils.now_datetime = lambda: dt.datetime(2026, 10, 19, 13, 5)
    utils.escape_html = lambda text: str(text).replace('<', '&lt;').replace('>', '&gt;')
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setitem(sys.modules, "frappe.utils", utils)
    module = importlib.import_module("sig_warehouse.sig_warehouse.pc_journal")
    monkeypatch.setattr(module, "frappe", fake)

    def record(**values):
        out = Record(values)
        out.fake, out.trace = fake, fake.trace
        return out

    employee = record(name="HR-EMP-00019", employee_name="Asif Nawaz Muhammad Nawaz",
                      status="Active", cell_number="+966598366060", user_id="asif@example.com")
    actor = record(name="HR-EMP-00007", employee_name="Waleed", status="Active")
    scopes = json.loads((ROOT / "sig_warehouse/pc_review_scopes.json").read_text())
    context = {"user": fake.session.user, "roles": {"SIG PC Clearance"}, "actor": actor,
               "employees": [employee, actor], "phones": PhoneDirectory([employee, actor]),
               "scopes": scopes}
    receipt = record(doctype="SIG PC Transaction", name="RECEIPT-1", source_id="SOURCE-1",
                     employee_name="966598366060", transaction_date="2026-10-19", amount=250,
                     transaction_category="Hotel Rent", has_vat=1, merchant="Hotel",
                     supplier_vat_number="123456789012345", invoice_number="INV-1", details="Room",
                     closure_status="Needs Review", modified=STAMP,
                     source_media_url="https://cdnydm.com/original.jpeg")
    fake.receipt, fake.context = receipt, context

    def get_doc(spec, name=None):
        if isinstance(spec, dict):
            assert spec["doctype"] == "Journal Entry", "No supplier, invoice or payment creation"
            return record(**spec)
        if spec == "SIG PC Transaction":
            return receipt
        if spec == "Journal Entry":
            return fake.journals[name]
        raise AssertionError("Unexpected document lookup: " + spec)

    def sql(query, args):
        fake.trace.append(("sql", query, args))
        if "from `tabSIG PC Transaction` where" in query:
            return [(receipt.name,)]
        if "je.user_remark" in query:
            return fake.legacy
        return []

    fake.get_doc = get_doc
    fake.db = types.SimpleNamespace(sql=sql, exists=lambda *args: False,
                                    escape=lambda value: "'" + value.replace("'", "''") + "'")
    # Archive behavior has its own tests; accounting tests use an already archived receipt.
    monkeypatch.setattr(module, "ensure_archived", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "_context", lambda user=None: context)
    monkeypatch.setattr(module, "_cycles", lambda employee, context: [])
    monkeypatch.setattr(module, "_accounts", lambda *args: ("SIG", "EXPENSE", "CUSTODY", "Main", "VAT" if args[-1] else None))
    return module, fake, receipt, context


def confirm(app, **kwargs):
    module, fake, receipt, _ = app
    return module.confirm_receipt(receipt.name, expected_modified=STAMP, **kwargs)


def test_vat_split_uses_inclusive_amount_and_balances():
    vat = rules.inclusive_vat('115.00')
    lines = rules.journal_lines('115.00', 'EXPENSE', 'CUSTODY', 'Main', 'VAT', vat)
    assert [line['account'] for line in lines] == ['EXPENSE', 'VAT', 'CUSTODY']
    assert [lines[0]['debit_in_account_currency'], lines[1]['debit_in_account_currency'],
            lines[2]['credit_in_account_currency']] == [100.0, 15.0, 115.0]


def test_no_vat_keeps_gross_expense():
    lines = rules.journal_lines('115.00', 'EXPENSE', 'CUSTODY', 'Main')
    assert len(lines) == 2
    assert lines[0]['debit_in_account_currency'] == lines[1]['credit_in_account_currency'] == 115.0


def test_vat_rounding_is_decimal_half_up():
    assert str(rules.inclusive_vat('0.23')) == '0.03'
    assert str(rules.inclusive_vat('250.00')) == '32.61'


def test_recovered_archive_keeps_original_and_records_match_evidence(app, monkeypatch):
    module, fake, receipt, _ = app
    seen = []
    monkeypatch.setattr(module, 'ensure_archived', lambda doc, employee, **kw: seen.append(kw))
    result = module.archive_recovered_receipt(receipt.name, 'Amount and date match', recovery_url='https://cdnydm.com/forwarded.jpeg')
    assert result['ok'] is True
    assert receipt.source_media_url.endswith('original.jpeg')
    assert seen == [{'recovery_source_url': 'https://cdnydm.com/forwarded.jpeg', 'capture_message_id': None, 'capture_sender': None}]
    assert any(t[0] == 'comment' and 'Amount and date match' in t[2] for t in fake.trace)


def test_recovered_archive_rejects_foreign_host_and_existing_archive(app):
    module, _, receipt, _ = app
    with pytest.raises(RuntimeError, match='cdnydm'):
        module.archive_recovered_receipt(receipt.name, 'matched', recovery_url='https://other.example/image.jpg')
    receipt.sync_archive_locator = 'https://sigtele.com/existing'
    with pytest.raises(RuntimeError, match='already has an archive'):
        module.archive_recovered_receipt(receipt.name, 'matched', recovery_url='https://cdnydm.com/image.jpg')


def test_recovered_archive_accepts_only_one_capture_selector(app, monkeypatch):
    module, _, receipt, _ = app
    seen = []
    monkeypatch.setattr(module, 'ensure_archived', lambda doc, employee, **kw: seen.append(kw))
    with pytest.raises(RuntimeError, match='exactly one'):
        module.archive_recovered_receipt(receipt.name, 'matched')
    with pytest.raises(RuntimeError, match='exactly one'):
        module.archive_recovered_receipt(receipt.name, 'matched', recovery_url='https://cdnydm.com/a', capture_message_id='m1')
    module.archive_recovered_receipt(receipt.name, 'matched', capture_message_id='false_123@lid')
    assert seen == [{'recovery_source_url': None, 'capture_message_id': 'false_123@lid', 'capture_sender': '966598366060'}]


def test_cross_sender_recovery_requires_finance_and_configured_forwarder(app, monkeypatch):
    module, fake, receipt, context = app
    fake.conf = {'sig_pc_capture_forwarders': ['966562360067']}
    seen = []
    monkeypatch.setattr(module, 'ensure_archived', lambda doc, employee, **kw: seen.append(kw))
    with pytest.raises(Denied):
        module.archive_recovered_receipt(receipt.name, 'matched', capture_message_id='m1', capture_sender='966562360067')
    context['roles'] = {'Accounts User'}
    with pytest.raises(Denied):
        module.archive_recovered_receipt(receipt.name, 'matched', capture_message_id='m1', capture_sender='966511111111')
    module.archive_recovered_receipt(receipt.name, 'matched', capture_message_id='m1', capture_sender='966562360067')
    assert seen[0]['capture_sender'] == '966562360067'


def test_confirm_creates_one_unsubmitted_native_journal_and_links_original(app):
    result = confirm(app)
    _, fake, receipt, _ = app
    journal = fake.journals[result["journal_entry"]]
    assert journal.docstatus == 0
    assert journal.custom_pc_receipt == receipt.name
    assert journal.custom_pc_source_key == rules.source_key(receipt.source_id)
    assert len(journal.accounts) == 3
    assert journal.accounts[0]["debit_in_account_currency"] == 217.39
    assert journal.accounts[1]["account"] == "VAT"
    assert journal.accounts[1]["debit_in_account_currency"] == 32.61
    assert journal.accounts[2]["credit_in_account_currency"] == 250
    assert "Input VAT is separated" in journal.user_remark
    assert receipt.source_media_url.endswith("original.jpeg")
    assert receipt.journal_status == "Draft" and receipt.closure_status == "Closed"
    assert not receipt.purchase_invoice and not receipt.payment_entry and not receipt.supplier
    assert receipt.reviewed_by == "reviewer@example.com"
    assert [(t[0], t[1]) for t in fake.trace if t[0] in ("insert", "save")] == [
        ("insert", "Journal Entry"), ("save", "SIG PC Transaction")]


def test_native_journal_permission_denial_does_not_confirm_receipt(app):
    _, fake, receipt, _ = app
    fake.deny_insert = True
    with pytest.raises(Denied, match="Native Journal Entry"):
        confirm(app)
    assert receipt.closure_status == "Needs Review" and not receipt.journal_entry
    assert not fake.journals
    assert not any(t[0] == "save" for t in fake.trace)
    assert not hasattr(fake.flags, "sig_pc_journal_create_receipt")


def test_confirmation_runs_funding_hook_with_reviewer_employee_default(app, monkeypatch):
    _, fake, receipt, context = app
    funding = importlib.import_module("sig_warehouse.sig_warehouse.pc_funding")
    monkeypatch.setattr(funding, "frappe", fake)
    fake.get_roles = lambda: context["roles"]
    fake.new_doc = lambda doctype, as_dict: {
        "custom_pc_employee": context["actor"].name, "custom_pc_top_up": 0,
    }
    original_insert = Record.insert
    def insert_with_frappe_defaults_and_hook(journal, **kwargs):
        journal.update(fake.new_doc(journal.doctype, as_dict=True))
        journal.get_doc_before_save = lambda: None
        funding.validate_journal_entry(journal)
        return original_insert(journal, **kwargs)
    monkeypatch.setattr(Record, "insert", insert_with_frappe_defaults_and_hook)
    result = confirm(app)
    assert fake.journals[result["journal_entry"]].docstatus == 0
    assert receipt.closure_status == "Closed"


def test_exact_retry_returns_same_journal(app):
    first = confirm(app)
    again = confirm(app)
    assert again["existing"] and again["journal_entry"] == first["journal_entry"]
    assert len(app[1].journals) == 1


def test_retry_with_changed_amount_does_not_create_another_journal(app):
    confirm(app)
    with pytest.raises(RuntimeError, match="already has a journal"):
        confirm(app, amount="251.00")
    assert len(app[1].journals) == 1


@pytest.mark.parametrize("field", ["purchase_invoice", "payment_entry", "journal_entry"])
def test_existing_accounting_link_is_never_replaced(app, field):
    module, fake, receipt, _ = app
    receipt[field] = "EXISTING"
    if field == "journal_entry":
        fake.journals["EXISTING"] = Record(docstatus=0)
    with pytest.raises(RuntimeError, match="already has"):
        confirm(app)
    assert receipt[field] == "EXISTING"
    assert "JE-PC-1" not in fake.journals


def test_stale_receipt_is_rejected_before_accounting(app):
    app[2].modified = "2026-10-19 13:01:00"
    with pytest.raises(RuntimeError, match="changed after"):
        confirm(app)
    assert not app[1].journals


def test_pending_review_queue_excludes_pre_october_transactions(app, monkeypatch):
    module, fake, _, _ = app
    seen = []
    monkeypatch.setattr(fake, "get_list", lambda doctype, **kwargs: (seen.append((doctype, kwargs)) or []), raising=False)
    assert module.pending_receipts() == []
    assert seen[0][1]["filters"] == {
        "closure_status": ["in", ["Draft", "Needs Review"]],
        "pc_removed": 0,
        "transaction_date": [">=", "2026-10-01"],
    }


def test_status_report_reads_only_docstatus_of_the_matching_linked_journal(app, monkeypatch):
    module, fake, _, _ = app
    tx = Record(name="RECEIPT-1", employee_name="966598366060", transaction_date="2026-10-19",
                amount=250, transaction_category="Hotel Rent", closure_status="Closed",
                reviewed_by="manager@example.com", reviewed_at="2026-10-19 13:05:00",
                journal_entry="JE-1")
    seen = []
    monkeypatch.setattr(fake, "get_list", lambda doctype, **kwargs: (seen.append((doctype, kwargs)) or [tx]), raising=False)
    fake.context["matrix"] = {
        "employees": [{"employee": "HR-EMP-00019", "pc_review_group": "colocation"}],
        "review_groups": {"colocation": {"label": "Colocation", "lead": "PM lead"}},
    }
    fake.db.get_value = lambda doctype, filters, fields, **kwargs: (
        Record(docstatus=1) if doctype == "Journal Entry" and filters == {
            "name": "JE-1", "custom_pc_receipt": "RECEIPT-1"} else "Manager Name"
    )
    result = module.transaction_status_report(employee="HR-EMP-00019", from_date="2026-10-01", to_date="2026-10-31")
    assert result[0]["journal_status"] == "Submitted"
    assert result[0]["finance_status"] == "Posted"
    assert result[0]["reviewed_by"] == "Manager Name"
    assert result[0]["employee_name"] == "Asif Nawaz Muhammad Nawaz"
    assert result[0]["review_group"] == "Colocation"
    assert result[0]["review_group_lead"] == "PM lead"
    assert seen[0][0] == "SIG PC Transaction"
    assert seen[0][1]["filters"] == {
        "transaction_date": ["between", ["2026-10-01", "2026-10-31"]], "pc_removed": 0}


def test_status_report_clamps_requested_range_to_october(app, monkeypatch):
    module, fake, _, _ = app
    seen = []
    monkeypatch.setattr(fake, "get_list", lambda doctype, **kwargs: (seen.append(kwargs) or []), raising=False)
    result = module.transaction_status_report(from_date="2026-09-01", to_date="2026-10-31")
    assert result == []
    assert seen[0]["filters"] == {
        "transaction_date": ["between", ["2026-10-01", "2026-10-31"]], "pc_removed": 0}


def test_status_report_returns_empty_for_range_before_october(app, monkeypatch):
    module, fake, _, _ = app
    seen = []
    monkeypatch.setattr(fake, "get_list", lambda doctype, **kwargs: (seen.append(kwargs) or []), raising=False)
    assert module.transaction_status_report(from_date="2026-09-01", to_date="2026-09-30") == []
    assert seen == []


def test_status_report_does_not_trust_a_mismatched_journal_link(app, monkeypatch):
    module, fake, _, _ = app
    tx = Record(name="RECEIPT-1", employee_name="Asif", transaction_date="2026-10-19",
                amount=250, transaction_category="Hotel Rent", closure_status="Closed",
                reviewed_by=None, reviewed_at=None, journal_entry="JE-OTHER")
    monkeypatch.setattr(fake, "get_list", lambda doctype, **kwargs: [tx], raising=False)
    fake.db.get_value = lambda doctype, filters, fields, **kwargs: None
    result = module.transaction_status_report()
    assert result[0]["journal_status"] == "Link mismatch"
    assert result[0]["journal_entry"] is None
    assert result[0]["finance_status"] == "Journal link mismatch"


def test_confirm_requires_original_evidence(app):
    app[2].source_media_url = ""
    with pytest.raises(RuntimeError, match="original receipt"):
        confirm(app)
    assert not app[1].journals


def test_cycle_membership_uses_only_the_employee_funding_interval(app):
    cycle_membership = importlib.import_module("sig_warehouse.sig_warehouse.pc_funding").cycle_membership
    cycles = [
        {"cycle_key": "FUND-1", "funding_date": "2026-10-03", "end_date": "2026-10-16",
         "same_day_ambiguous": False},
        {"cycle_key": "FUND-2", "funding_date": "2026-10-17", "end_date": None,
         "same_day_ambiguous": False},
    ]
    assert cycle_membership({"transaction_date": "2026-10-16"}, cycles)["cycle_key"] == "FUND-1"
    assert cycle_membership({"transaction_date": "2026-10-17"}, cycles)["cycle_key"] == "FUND-2"
    assert cycle_membership({"transaction_date": "2026-10-02"}, cycles)["cycle_allocation_status"] == "Before first funding"


def test_date_only_receipt_on_same_day_as_multiple_fundings_waits_for_allocation(app):
    cycle_membership = importlib.import_module("sig_warehouse.sig_warehouse.pc_funding").cycle_membership
    cycles = [
        {"cycle_key": "FUND-1", "funding_date": "2026-10-17", "end_date": "2026-10-16",
         "same_day_ambiguous": True},
        {"cycle_key": "FUND-2", "funding_date": "2026-10-17", "end_date": None,
         "same_day_ambiguous": True},
    ]
    result = cycle_membership({"transaction_date": "2026-10-17"}, cycles)
    assert result["cycle_key"] is None
    assert result["cycle_allocation_status"] == "Awaiting allocation"


@pytest.mark.parametrize("case", ["unmatched", "ambiguous", "inactive", "unassigned", "self", "no_role"])
def test_sender_and_reviewer_boundaries(app, case):
    _, fake, receipt, context = app
    employee = context["employees"][0]
    if case == "unmatched":
        receipt.employee_name = "966500000000"
    elif case == "ambiguous":
        context["phones"].employees["OTHER"] = Record(name="OTHER", status="Active")
        context["phones"].add("OTHER", receipt.employee_name, ["pc"])
    elif case == "inactive":
        employee.status = "Left"
    elif case == "unassigned":
        context["actor"].name = "HR-EMP-00013"
    elif case == "self":
        context["actor"] = employee
    elif case == "no_role":
        context["roles"] = {"Employee"}
    with pytest.raises((RuntimeError, Denied)):
        confirm(app)
    assert not fake.journals


def test_legacy_cycle_overlap_is_held_but_different_period_is_allowed(app):
    app[1].legacy = [("OLD", "[SIGPC clearance] Asif | SIG-PC-ASIF-2026-10-01-2026-10-31-hash")]
    with pytest.raises(RuntimeError, match="covers this receipt date"):
        confirm(app)
    app[1].legacy = [("OLD", "[SIGPC clearance] Asif | SIG-PC-ASIF-2026-09-01-2026-09-30-hash")]
    assert confirm(app)["ok"]


def test_rejection_cannot_bypass_existing_draft(app):
    module, fake, receipt, _ = app
    receipt.purchase_invoice = "OLD-PI"
    with pytest.raises(RuntimeError, match="without accounting"):
        module.reject_receipt(receipt.name, expected_modified=STAMP, notes="Duplicate")
    assert receipt.closure_status == "Needs Review" and not fake.journals


def test_stored_employee_scopes_match_approved_roster():
    folder = ROOT / "sig_warehouse"
    source = json.loads((folder / "pc_review_assignments.json").read_text(encoding="utf-8-sig"))
    stored = json.loads((folder / "pc_review_scopes.json").read_text())
    assert stored == rules.compile_scopes(source)
    assert len(stored["employees"]) == 58
    assert "HR-EMP-00007" in stored["employees"]["HR-EMP-00019"]
    assert all(employee not in reviewers for employee, reviewers in stored["employees"].items())


@pytest.mark.parametrize("value", [None, True, "NaN", "Infinity", "-1", "0", "0.001", "1000000000", "bad"])
def test_invalid_amounts_never_form_journal_lines(value):
    with pytest.raises(ValueError):
        rules.journal_lines(value, "EXPENSE", "CUSTODY", "Main")


def test_cycle_dates_fail_closed_on_unknown_format():
    with pytest.raises(ValueError):
        rules.legacy_cycle_period("[SIGPC clearance] unknown interval")


def test_native_query_scopes_before_pagination_and_direct_read_agrees(app):
    module, fake, receipt, context = app
    fake.get_all = lambda *args, **kwargs: [receipt, Record(name="OTHER", employee_name="966500000000")]
    condition = module.transaction_query_conditions()
    assert receipt.name in condition and "OTHER" not in condition
    assert module.transaction_permission(receipt) is True  # native read still required
    assert module.transaction_permission(Record(employee_name="966500000000")) is False
    context["actor"].name = "HR-EMP-00013"
    assert module.transaction_query_conditions() == "1=0"
    assert module.transaction_permission(receipt) is False


def test_native_finance_access_is_preserved(app):
    module, _, receipt, context = app
    context["roles"] = {"Accounts User"}
    assert module.transaction_query_conditions() == ""
    assert module.transaction_permission(receipt) is True


def test_historical_phone_does_not_grant_scope_for_later_receipts(app):
    module, fake, receipt, context = app
    receipt["employee_name"] = "966550000002"
    employee = context["employees"][0]
    context["phones"].add(employee.name, receipt.employee_name, ["pc"], valid_through="2026-10-31")
    later = Record(receipt, name="AFTER-RETIREMENT", transaction_date="2026-11-01")
    fake.get_all = lambda *args, **kwargs: [receipt, later]
    assert module.transaction_permission(receipt) is True
    assert module.transaction_permission(later) is False
    assert receipt.name in module.transaction_query_conditions()
    assert later.name not in module.transaction_query_conditions()


def test_pc_clearance_journal_access_is_receipt_scoped_and_create_is_endpoint_only(app):
    module, fake, receipt, context = app
    fake.get_all = lambda *args, **kwargs: [receipt, Record(name="OTHER", employee_name="966500000000")]
    condition = module.journal_entry_query_conditions()
    assert "custom_pc_receipt" in condition and receipt.name in condition
    assert "OTHER" not in condition
    fake.db.get_value = lambda doctype, name, fields, as_dict: (
        receipt if doctype == "SIG PC Transaction" and name == receipt.name else None)
    linked = Record(custom_pc_receipt=receipt.name)
    assert module.journal_entry_permission(linked, ptype="read") is True
    assert module.journal_entry_permission(Record(custom_pc_receipt="OTHER"), ptype="read") is False
    assert module.journal_entry_permission(Record(custom_pc_receipt=receipt.name), ptype="create") is False
    fake.flags.sig_pc_journal_create_receipt = receipt.name
    assert module.journal_entry_permission(linked, ptype="create") is True
    assert module.journal_entry_permission(Record(custom_pc_receipt=receipt.name), ptype="write") is True
    context["actor"].name = "HR-EMP-00013"
    assert module.journal_entry_permission(linked, ptype="read") is False


def test_pc_clearance_create_without_document_is_denied(app):
    module, _, _, _ = app
    assert module.journal_entry_permission(None, ptype="create") is False


def test_legacy_cycle_writer_detects_receipt_path_overlap(app):
    module, fake, _, _ = app
    original_sql = fake.db.sql

    def sql(query, args):
        if "inner join `tabSIG PC Transaction`" in query:
            assert args == ("CUSTODY", "2026-10-01", "2026-10-31")
            return [("JE-PC-1",)]
        return original_sql(query, args)

    fake.db.sql = sql
    cycle = Record(user_remark="[SIGPC clearance] Asif | SIG-PC-ASIF-2026-10-01-2026-10-31-hash",
                   accounts=[Record(account="CUSTODY", credit_in_account_currency=250)])
    with pytest.raises(RuntimeError, match="old cycle export"):
        module.guard_legacy_cycle(cycle)


@pytest.fixture
def migration(monkeypatch, app):
    fake = app[1]
    custom = types.ModuleType("frappe.custom.doctype.custom_field.custom_field")
    records, writes = {}, []

    def add_fields(definitions, update):
        assert update is True and set(definitions) == {"Journal Entry"}
        writes.append("fields")
        for field in definitions["Journal Entry"]:
            records[("Custom Field", "Journal Entry-" + field["fieldname"])] = Record(field)

    custom.create_custom_fields = add_fields
    monkeypatch.setitem(sys.modules, "frappe.custom.doctype.custom_field.custom_field", custom)
    module = importlib.import_module("sig_warehouse.sig_warehouse.patches.v1_0.stage_pc_journal_clearance")
    monkeypatch.setattr(module, "frappe", fake)

    class Script(Record):
        def save(self, **kwargs):
            assert kwargs == {"ignore_permissions": True}
            writes.append(self.name)

    for name in module.OLD_ENDPOINTS:
        records[("Server Script", name)] = Script(name=name, script_type="API", api_method=name, disabled=0)
    records[("Client Script", "SIG PC Transaction Review")] = Script(
        name="SIG PC Transaction Review", dt="SIG PC Transaction", enabled=1)
    fake.db.exists = lambda doctype, name: (doctype == "DocType" and name == "SIG PC Transaction") or (doctype, name) in records
    fake.get_doc = lambda doctype, name: records[(doctype, name)]
    fake.clear_cache = lambda **kwargs: None
    fake.cache = lambda: types.SimpleNamespace(delete_value=lambda key: None)
    return module, records, writes


def test_migration_is_repeatable_and_never_changes_permission_rows(migration):
    module, records, writes = migration
    module.execute()
    assert len(records) == 7
    assert set(key[0] for key in records) == {"Server Script", "Client Script", "Custom Field"}
    assert records[("Custom Field", "Journal Entry-custom_pc_receipt")]["unique"] == 1
    assert records[("Custom Field", "Journal Entry-custom_pc_source_key")]["unique"] == 1
    assert len(writes) == 5
    module.execute()
    assert writes.count("fields") == 2
    assert len(writes) == 6  # no repeated Server/Client Script writes


def test_migration_discovers_conflicting_endpoint_before_any_schema_write(migration):
    module, records, writes = migration
    records[("Server Script", "sig_pc_close_transaction")].api_method = "unexpected"
    with pytest.raises(RuntimeError, match="Unexpected legacy"):
        module.execute()
    assert writes == []


def test_migration_refuses_conflicting_unique_origin_contract(migration):
    module, records, writes = migration
    records[("Custom Field", "Journal Entry-custom_pc_receipt")] = Record(
        fieldtype="Data", unique=0, read_only=0)
    with pytest.raises(RuntimeError, match="contract differs"):
        module.execute()
    assert writes == []


def test_pc_je_permission_patch_updates_only_clearance_row_and_is_repeatable(monkeypatch, app):
    module = importlib.import_module(
        "sig_warehouse.sig_warehouse.patches.v1_0.scope_pc_clearance_journal_entry_permissions")
    rows = [Record(name="perm-" + role, role=role,
                   **dict(zip(module.PERM_FIELDS, values)))
            for role, values in module.CUSTOM_BASELINE.items()]
    by_name = {row.name: row for row in rows}
    writes, clears = [], []

    fake = app[1]
    def get_permissions(*args, **kwargs):
        assert kwargs["filters"] == {"parent": "Journal Entry"}
        assert "parenttype" not in kwargs["filters"]
        return rows
    fake.get_all = get_permissions
    fake.get_doc = lambda doctype, name: by_name[name]
    fake.clear_cache = lambda **kwargs: clears.append(kwargs)
    for row in rows:
        row.save = lambda **kwargs: (writes.append(row.role)
                                     if kwargs == {"ignore_permissions": True}
                                     else (_ for _ in ()).throw(AssertionError(kwargs)))
    monkeypatch.setattr(module, "frappe", fake)
    module.execute()
    assert writes == ["SIG PC Clearance"]
    assert by_name["perm-SIG PC Clearance"].write == 0
    assert by_name["perm-SIG PC Clearance"].export == 0
    assert by_name["perm-Accounts User"].write == 1
    module.execute()
    assert writes == ["SIG PC Clearance"]


def test_pc_je_permission_patch_fails_closed_on_matrix_drift(monkeypatch, app):
    module = importlib.import_module(
        "sig_warehouse.sig_warehouse.patches.v1_0.scope_pc_clearance_journal_entry_permissions")
    rows = [Record(name="perm-" + role, role=role,
                   **dict(zip(module.PERM_FIELDS, values)))
            for role, values in module.CUSTOM_BASELINE.items()]
    rows[0]["submit"] = 0
    writes = []
    fake = app[1]
    fake.get_all = lambda *args, **kwargs: rows
    fake.get_doc = lambda *args: writes.append("get_doc")
    monkeypatch.setattr(module, "frappe", fake)
    with pytest.raises(RuntimeError, match="matrix changed"):
        module.execute()
    assert writes == []


@pytest.mark.parametrize("role", ["System Manager", "Accounts User", "Accounts Manager"])
def test_journal_finance_roles_are_not_restricted_by_pc_hook(app, role):
    module, _, _, context = app
    context["roles"] = {"SIG PC Clearance", role}
    assert module.journal_entry_permission(Record(), user="reviewer@example.com", ptype="create") is True


@pytest.mark.parametrize("role", ["SIG Finance Viewer", "Auditor"])
def test_journal_viewer_and_auditor_read_remains_broad(app, role):
    module, _, _, context = app
    context["roles"] = {"SIG PC Clearance", role}
    assert module.journal_entry_permission(Record(), user="reviewer@example.com", ptype="read") is True
    assert module.journal_entry_permission(Record(name="JE-1"), user="reviewer@example.com", ptype="write") is False


def test_frappe_keyword_filter_preserves_ptype_for_both_hooks(app):
    import inspect
    module, fake, receipt, _ = app
    fake.db.get_value = lambda doctype, name, fields, as_dict: receipt if name == receipt.name else None
    def frappe_call(method, **kwargs):
        accepted = inspect.signature(method).parameters
        return method(**{key: value for key, value in kwargs.items() if key in accepted})
    linked = Record(custom_pc_receipt=receipt.name)
    assert frappe_call(module.transaction_permission, doc=receipt, ptype="read", user="reviewer@example.com", debug=False) is True
    assert frappe_call(module.journal_entry_permission, doc=linked, ptype="create", user="reviewer@example.com", debug=False) is False
    fake.flags.sig_pc_journal_create_receipt = receipt.name
    assert frappe_call(module.journal_entry_permission, doc=linked, ptype="create", user="reviewer@example.com", debug=False) is True


def test_incident_group_is_additional_reviewer_for_capex_employees_named_by_owner():
    folder = ROOT / "sig_warehouse"
    stored = json.loads((folder / "pc_review_scopes.json").read_text())["employees"]
    capex_only = stored["HR-EMP-00051"]
    for employee in ("HR-EMP-00026", "HR-EMP-00045"):
        assert set(capex_only) < set(stored[employee])  # still every Capex reviewer, plus Incident reviewers
        assert {"HR-EMP-00028", "HR-EMP-00034"} <= set(stored[employee])
    assert not {"HR-EMP-00028", "HR-EMP-00034"} & set(capex_only)


def test_petty_cash_materials_do_not_post_to_the_stock_consumption_account():
    # 5121 receives warehouse issues; the accountant moved 24 of 25 material receipts to 5126 by hand before submitting.
    assert rules.CATEGORY_ACCOUNTS["Construction/Operational Material"] == "5126"


def test_remove_and_restore_preserve_state_and_audit(app):
    module, fake, receipt, _ = app
    module.set_receipt_removed(receipt.name, expected_modified=STAMP, reason="Duplicate copy")
    assert receipt.pc_removed == 1
    assert receipt.closure_status == "Removed"
    assert receipt.pc_removed_reason == "Duplicate copy"
    assert not fake.journals
    assert any(item[0] == "comment" for item in fake.trace)
    # The lightweight Record fake stores attribute assignments separately from dict.get.
    receipt["pc_removed"] = receipt.pc_removed
    receipt["pc_removed_prior_status"] = receipt.pc_removed_prior_status
    with pytest.raises(RuntimeError, match="Only pending"):
        module.confirm_receipt(receipt.name, expected_modified=receipt.modified, transaction_category="Hotel Rent")
    module.set_receipt_removed(receipt.name, expected_modified=receipt.modified, restore=1)
    assert receipt.pc_removed == 0
    assert receipt.closure_status == "Needs Review"


def test_remove_requires_reason_and_current_version(app):
    module, _, receipt, _ = app
    with pytest.raises(RuntimeError, match="reason"):
        module.set_receipt_removed(receipt.name, expected_modified=STAMP, reason="  ")
    with pytest.raises(RuntimeError, match="Reload"):
        module.set_receipt_removed(receipt.name, expected_modified="2026-10-18 13:00:00", reason="Duplicate")
    assert not receipt.get("pc_removed")


@pytest.mark.parametrize("field", ["journal_entry", "purchase_invoice", "payment_entry"])
def test_removal_never_changes_linked_accounting_records(app, field):
    module, _, receipt, _ = app
    receipt[field] = "LINKED"
    with pytest.raises(RuntimeError, match="without accounting"):
        module.set_receipt_removed(receipt.name, expected_modified=STAMP, reason="Duplicate")
    assert not receipt.get("pc_removed")


def test_removed_list_uses_scoped_get_list(app, monkeypatch):
    module, fake, _, _ = app
    calls = []
    monkeypatch.setattr(fake, "get_list", lambda doctype, **kwargs: calls.append((doctype, kwargs)) or [], raising=False)
    assert module.removed_receipts() == []
    assert calls[0][1]["filters"] == {"pc_removed": 1}

def test_remove_denies_out_of_scope_and_self(app):
    module, _, receipt, context = app
    context["actor"] = context["employees"][0]
    with pytest.raises(Denied, match="own receipts"):
        module.set_receipt_removed(receipt.name, expected_modified=STAMP, reason="Duplicate")
    assert not receipt.get("pc_removed")


def test_remove_does_not_require_an_erp_employee_match(app):
    module, fake, receipt, context = app
    context["roles"] = {"Accounts Manager"}
    receipt.employee_name = "WhatsApp sender +966500000000"
    result = module.set_receipt_removed(receipt.name, expected_modified=STAMP,
                                        reason="Unmatched sender duplicate")
    assert result == {"ok": True, "removed": True}
    assert receipt.pc_removed == 1
    assert ("permission", "SIG PC Transaction", "read") in fake.trace


def test_remove_still_requires_existing_receipt_read_access(app):
    module, fake, receipt, context = app
    context["roles"] = {"Accounts Manager"}
    receipt.employee_name = "WhatsApp sender +966500000000"
    fake.deny_read = True
    with pytest.raises(Denied, match="Native receipt read denied"):
        module.set_receipt_removed(receipt.name, expected_modified=STAMP,
                                   reason="Unmatched sender duplicate")
    assert not receipt.get("pc_removed")


def test_remove_denies_unlisted_journal(app):
    module, fake, receipt, _ = app
    fake.db.exists = lambda doctype, filters: doctype == "Journal Entry" and filters.get("custom_pc_receipt") == receipt.name
    with pytest.raises(RuntimeError, match="linked journal"):
        module.set_receipt_removed(receipt.name, expected_modified=STAMP, reason="Duplicate")
    assert not receipt.get("pc_removed")


def test_removed_receipts_cannot_be_rejected(app):
    module, _, receipt, _ = app
    receipt["pc_removed"] = 1
    with pytest.raises(RuntimeError, match="Only pending"):
        module.reject_receipt(receipt.name, expected_modified=STAMP, notes="Duplicate")
