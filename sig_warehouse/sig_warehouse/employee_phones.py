"""Resolve employee senders without changing the primary outbound mobile."""

from collections import defaultdict
from datetime import date
import re
from typing import NamedTuple


TABLE = "SIG Employee Inbound Phone"
FIELD = "custom_sig_inbound_phones"
MAX_ALTERNATES = 3
PURPOSES = {"pc": "for_petty_cash", "visits": "for_field_visits", "attendance": "for_attendance"}


def phone_key(value):
    raw = str(value or "").strip()
    if "@" in raw:
        raw, domain = raw.rsplit("@", 1)
        if domain.lower() not in ("c.us", "s.whatsapp.net"):
            return ""
    if not re.fullmatch(r"[+0-9 ().-]+", raw):
        return ""
    digits = re.sub(r"[^0-9]", "", raw)
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) == 10 and digits.startswith("05"):
        digits = "966" + digits[1:]
    elif len(digits) == 9 and digits.startswith("5"):
        digits = "966" + digits
    return digits if re.fullmatch(r"[1-9][0-9]{8,14}", digits) else ""


def day_key(value):
    return str(value or "")[:10]


class PhoneEntry(NamedTuple):
    employee: dict
    purposes: frozenset
    valid_from: str = ""
    valid_through: str = ""

    def applies(self, day):
        if not day:
            return not self.valid_from and not self.valid_through
        return (not self.valid_from or day >= self.valid_from) and (not self.valid_through or day <= self.valid_through)


class PhoneDirectory:
    def __init__(self, employees):
        self.entries = defaultdict(list)
        self.employees = {
            row.name: row for row in employees
            if row.status == "Active" and not str(row.employee_name or "").casefold().startswith("whatsapp sender ")
        }
        for row in self.employees.values():
            self.add(row.name, row.cell_number, PURPOSES)

    def add(self, employee, phone, purposes, valid_from=None, valid_through=None):
        key = phone_key(phone)
        if key and employee in self.employees:
            self.entries[key].append(PhoneEntry(
                self.employees[employee], frozenset(purposes), day_key(valid_from), day_key(valid_through)
            ))

    def matches(self, phone, purpose, when=None):
        candidates = {}
        allowed = set()
        for entry in self.entries.get(phone_key(phone), ()):
            if entry.applies(day_key(when)):
                candidates[entry.employee.name] = entry.employee
                if purpose in entry.purposes:
                    allowed.add(entry.employee.name)
        return list(candidates.values()) if allowed else []

    def resolve(self, phone, purpose, when=None):
        matches = self.matches(phone, purpose, when)
        return matches[0] if len(matches) == 1 else None

def active_employees():
    import frappe

    return frappe.get_all("Employee", filters={"status": "Active"},
                          fields=["name", "employee_name", "status", "cell_number", "user_id"],
                          limit_page_length=0)


def load_directory(employees=None, *, exclude_field_mapping=None, replacing_employee=None):
    """Use existing PC Contacts and field mappings in their original workflows."""
    import frappe

    directory = PhoneDirectory(active_employees() if employees is None else employees)
    if not directory.employees:
        return directory
    ids = list(directory.employees)
    explicit = set()
    if frappe.db.exists("DocType", TABLE):
        rows = frappe.get_all(TABLE,
                              filters={"parenttype": "Employee", "parentfield": FIELD, "parent": ["in", ids]},
                              fields=["parent", "phone", "valid_from", "valid_through", *PURPOSES.values()],
                              limit_page_length=0)
        for row in rows:
            if row.parent == replacing_employee:
                continue
            explicit.add((row.parent, phone_key(row.phone)))
            directory.add(row.parent, row.phone, [p for p, field in PURPOSES.items() if row.get(field)],
                          row.valid_from, row.valid_through)

    def add_legacy(employee, phone, purpose):
        if (employee, phone_key(phone)) not in explicit:
            directory.add(employee, phone, [purpose])

    links = frappe.get_all("Dynamic Link",
                           filters={"link_doctype": "Employee", "link_name": ["in", ids], "parenttype": "Contact"},
                           fields=["parent", "link_name"], limit_page_length=0)
    contact_employees = defaultdict(set)
    for link in links:
        contact_employees[link.parent].add(link.link_name)
    if contact_employees:
        phones = frappe.get_all("Contact Phone", filters={"parent": ["in", list(contact_employees)],
                                "parenttype": "Contact", "parentfield": "phone_nos"},
                                fields=["parent", "phone"], limit_page_length=0)
        for row in phones:
            for employee in contact_employees[row.parent]:
                add_legacy(employee, row.phone, "pc")
    if frappe.db.exists("DocType", "SIG Field Reporter Map"):
        for row in frappe.get_all("SIG Field Reporter Map", fields=["name", "employee", "reporter_phone"],
                                  limit_page_length=0):
            if row.name != exclude_field_mapping:
                add_legacy(row.employee, row.reporter_phone, "visits")
    return directory


def _check_conflict(directory, employee, phone, start="", end=""):
    import frappe

    for entry in directory.entries.get(phone, ()):
        if entry.employee.name == employee:
            continue
        if max(start or date.min.isoformat(), entry.valid_from or date.min.isoformat()) <= min(
            end or date.max.isoformat(), entry.valid_through or date.max.isoformat()
        ):
            frappe.throw("This phone is already assigned to another active Employee for these dates.")


def _check_limit(directory, employee, primary, proposed):
    import frappe

    assigned = {phone for phone, entries in directory.entries.items()
                if any(entry.employee.name == employee for entry in entries)}
    if len((assigned | set(proposed)) - {primary}) > MAX_ALTERNATES:
        frappe.throw("An Employee may have up to three additional inbound phones, including existing mappings.")


def validate_employee(doc, method=None):
    import frappe

    rows = doc.get(FIELD) or []
    previous = doc.get_doc_before_save()
    def values(items):
        return [(str(row.phone or ""), day_key(row.valid_from), day_key(row.valid_through),
                 *(bool(row.get(field)) for field in PURPOSES.values())) for row in items]

    before = values(previous.get(FIELD) or []) if previous else []
    after = values(rows)
    if previous and before == after and previous.cell_number == doc.cell_number and previous.status == doc.status:
        return
    if before != after and not {"HR Manager", "System Manager"}.intersection(frappe.get_roles()):
        frappe.throw("Only HR Managers and System Managers can edit inbound phone numbers.", frappe.PermissionError)
    if len(rows) > MAX_ALTERNATES:
        frappe.throw("An Employee may have up to three additional inbound phones.")
    primary = phone_key(doc.cell_number)
    directory = load_directory(replacing_employee=doc.name)
    # The directory still contains the saved primary. Exclude it from the
    # proposal when only the primary field supplied it.
    old_primary = phone_key(previous.cell_number) if previous else ""
    if old_primary and old_primary != primary:
        entries = directory.entries.get(old_primary, [])
        directory.entries[old_primary] = [
            entry for entry in entries
            if entry.employee.name != doc.name or entry.purposes != frozenset(PURPOSES)
        ]
    if primary and doc.status == "Active":
        _check_conflict(directory, doc.name, primary)
    seen = {primary}
    for row in rows:
        phone = phone_key(row.phone)
        if not phone or phone in seen:
            frappe.throw("Enter a valid inbound phone different from the primary mobile and the other inbound phones.")
        if not any(row.get(field) for field in PURPOSES.values()):
            frappe.throw("Select at least one workflow for each additional inbound phone.")
        start, end = day_key(row.valid_from), day_key(row.valid_through)
        if start and end and start > end:
            frappe.throw("The last valid day must be on or after the first valid day.")
        if doc.status == "Active":
            _check_conflict(directory, doc.name, phone, start, end)
        row.phone = "+" + phone
        seen.add(phone)
    if doc.status == "Active":
        _check_limit(directory, doc.name, primary, seen)


def validate_field_mapping(doc, method=None):
    """Keep the existing field assignment entry point within the shared ownership rules."""
    import frappe

    phone = phone_key(doc.reporter_phone)
    directory = load_directory(exclude_field_mapping=doc.name)
    if not phone or doc.employee not in directory.employees:
        frappe.throw("Select a valid phone and an active Employee.")
    _check_conflict(directory, doc.employee, phone)
    _check_limit(directory, doc.employee, phone_key(directory.employees[doc.employee].cell_number), [phone])
