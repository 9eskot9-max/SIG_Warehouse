from datetime import datetime
import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
import sys

import pytest

from sig_warehouse.sig_warehouse import employee_phones, field_sessions


class Row(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__


def employee(name, phone=None, status="Active", **fields):
    return Row(name=name, employee_name=name, cell_number=phone, status=status, **fields)


def test_current_alternate_and_historical_matching_use_distinct_purposes():
    first = employee("First", "+966550000001")
    second = employee("Second")
    directory = employee_phones.PhoneDirectory([first, second, employee("Former", "0550000003", "Left")])
    directory.add("First", "0550000002", ["pc", "visits"], valid_through="2026-09-30")
    directory.add("Second", "0550000002", ["visits"], valid_from="2026-10-01")
    assert directory.resolve("0550000001", "attendance") is first
    assert directory.resolve("966550000002@c.us", "pc", "2026-09-30") is first
    assert directory.resolve("0550000002", "visits", "2026-10-01") is second
    assert directory.resolve("0550000002", "pc", "2026-10-01") is None
    assert directory.resolve("0550000002", "attendance", "2026-09-30") is None
    assert directory.resolve("0550000003", "attendance", "2026-10-01") is None
    assert directory.resolve("966550000001@lid", "pc") is None
    assert directory.resolve("+155550000001", "pc") is None


def test_conflicts_between_legacy_sources_fail_closed():
    first, second = employee("First", "+966550000001"), employee("Second")
    directory = employee_phones.PhoneDirectory([first, second])
    directory.add(first.name, "0550000001", ["pc"])
    assert directory.resolve("0550000001", "pc") is first
    directory.add(second.name, "0550000001", ["visits"])
    assert directory.resolve("0550000001", "pc") is None
    assert directory.resolve("0550000001", "visits") is None


def test_retiring_a_legacy_phone_does_not_restore_its_undated_contact_link(monkeypatch):
    fake = ModuleType("frappe")
    fake.db = SimpleNamespace(exists=lambda *args: True)
    first = employee("First", "0550000001")
    records = {
        employee_phones.TABLE: [Row(parent=first.name, phone="0550000002", for_petty_cash=1,
                                    for_field_visits=1, valid_through="2026-09-30")],
        "Dynamic Link": [Row(parent="Contact-1", link_name=first.name)],
        "Contact Phone": [Row(parent="Contact-1", phone="0550000002")],
        "SIG Field Reporter Map": [Row(name="Map-1", employee=first.name, reporter_phone="0550000002")],
    }
    fake.get_all = lambda doctype, **kw: records[doctype]
    monkeypatch.setitem(sys.modules, "frappe", fake)
    directory = employee_phones.load_directory([first])
    assert directory.resolve("0550000002", "pc", "2026-09-30") is first
    assert directory.resolve("0550000002", "visits", "2026-09-30") is first
    assert directory.resolve("0550000002", "pc", "2026-10-01") is None
    assert directory.resolve("0550000002", "visits", "2026-10-01") is None


def test_employee_can_save_three_alternates_but_a_legacy_number_counts_toward_limit(monkeypatch):
    first = employee("First", "0550000001")
    rows = [Row(phone=f"055000000{i}", for_petty_cash=1) for i in (2, 3, 4)]
    first[employee_phones.FIELD] = rows
    first.get_doc_before_save = lambda: None
    fake = ModuleType("frappe")
    fake.get_roles = lambda: ["HR Manager"]

    def throw(message, exc=ValueError):
        raise exc(message)

    fake.throw = throw
    fake.PermissionError = PermissionError
    monkeypatch.setitem(sys.modules, "frappe", fake)
    directory = employee_phones.PhoneDirectory([first])
    monkeypatch.setattr(employee_phones, "load_directory", lambda **kw: directory)
    employee_phones.validate_employee(first)
    assert [row.phone for row in rows] == ["+966550000002", "+966550000003", "+966550000004"]

    directory.add(first.name, "0550000005", ["visits"])
    with pytest.raises(ValueError, match="up to three"):
        employee_phones.validate_employee(first)
    fake.get_roles = lambda: ["Employee"]
    with pytest.raises(PermissionError, match="Only HR Managers"):
        employee_phones.validate_employee(first)


def test_visit_start_and_end_pair_across_two_verified_phones():
    first = employee("First", "0550000001")
    directory = employee_phones.PhoneDirectory([first])
    directory.add(first.name, "0550000002", ["visits"])
    start = dict(msg_key="S", at=datetime(2026, 10, 1, 8), stream="ti5g", group="group",
                 reporter="966550000001", reporter_name="First", kind="START", site="ZRW957",
                 activity_code="UNSPECIFIED", activity_raw="", text="")
    end = dict(start, msg_key="E", at=datetime(2026, 10, 1, 9), reporter="966550000002", kind="END")

    def resolve(phone, when):
        match = directory.resolve(phone, "visits", when)
        return match.name if match else None

    sessions, exceptions = field_sessions.assemble([start, end], end["at"], resolve_reporter=resolve)
    assert exceptions == []
    assert sessions[0]["reporter"] == start["reporter"]
    assert sessions[0]["end_msg"] == "E"
    assert sessions[0]["status"] == "COMPLETED"
    assert sessions[0]["diagnostics"] == []
    duplicate = dict(start, msg_key="D", at=datetime(2026, 10, 1, 8, 2), reporter=end["reporter"])
    sessions, exceptions = field_sessions.assemble([start, duplicate, end], end["at"], resolve_reporter=resolve)
    assert len(sessions) == 1
    assert [(event["code"], event["msg_key"]) for event in exceptions] == [("DUPLICATE_START_OTHER_PHONE", "D")]


def test_attendance_only_accepts_an_alternate_approved_for_attendance(monkeypatch):
    first = employee("First", "0550000001")
    directory = employee_phones.PhoneDirectory([first])
    directory.add(first.name, "0550000002", ["pc"])
    directory.add(first.name, "0550000003", ["attendance"])
    inserted = []
    fake = ModuleType("frappe")
    fake.whitelist = lambda **kw: lambda fn: fn
    fake.db = SimpleNamespace(get_value=lambda *a, **kw: None)
    def get_doc(doc):
        def insert(**kwargs):
            inserted.append(doc)
            return SimpleNamespace(name="CHECKIN-1")
        return SimpleNamespace(insert=insert)
    fake.get_doc = get_doc
    utils = ModuleType("frappe.utils")
    utils.get_datetime = datetime.fromisoformat
    utils.now_datetime = datetime.now
    monkeypatch.setitem(sys.modules, "frappe", fake)
    monkeypatch.setitem(sys.modules, "frappe.utils", utils)
    path = Path(__file__).resolve().parents[1] / "sig_hr" / "whatsapp_attendance.py"
    spec = importlib.util.spec_from_file_location("offline_whatsapp_attendance", path)
    attendance = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(attendance)
    monkeypatch.setattr(attendance, "load_directory", lambda: directory)

    refused = attendance._register_attendance("0550000002", "in", "2026-10-01 08:00:00", "M1")
    assert refused["reason"] == "PHONE_NOT_IN_ERP"
    assert inserted == []
    accepted = attendance._register_attendance("0550000003", "in", "2026-10-01 08:00:00", "M2")
    assert accepted["result"] == "created"
    assert accepted["checkin"] == "CHECKIN-1"
    assert inserted[0]["employee"] == first.name and inserted[0]["custom_source_id"] == "M2"
