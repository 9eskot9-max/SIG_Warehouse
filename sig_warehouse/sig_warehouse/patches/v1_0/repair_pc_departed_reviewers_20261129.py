"""Retire two departed employees from the published PC routing matrix."""

import copy
import json

import frappe

from sig_warehouse.sig_warehouse.pc_clearance_rules import compile_scopes
from sig_warehouse.sig_warehouse.pc_review_routing import active_employees, effective_scopes, load_matrix


DEPARTED = {
    "HR-EMP-00024": "Mahmoud Kamal Mahmoud Muhammad",
    "HR-EMP-00038": "MOHAMMAD FAROOQ ANSARY",
}


def execute():
    with frappe.cache().lock("sig_people_routing_publish", timeout=60):
        frappe.db.sql("SELECT value FROM tabSingles WHERE doctype=%s AND field='revision' FOR UPDATE", ("SIG People Routing Setup",))
        doc = frappe.get_single("SIG People Routing Setup")
        matrix = load_matrix()
        rows = {row["employee"]: row for row in matrix["employees"]}
        if not any(employee in rows for employee in DEPARTED):
            effective_scopes(matrix, active_employees())
            return
        for employee, name in DEPARTED.items():
            person = frappe.db.get_value("Employee", employee, ["employee_name", "status"], as_dict=True)
            if not person or person.employee_name != name or person.status != "Left" or employee not in rows or rows[employee].get("employee_name") != name:
                frappe.throw("PC departed-reviewer repair stopped: Employee identity or status changed.")

        before = compile_scopes(matrix)["employees"]
        revised = copy.deepcopy(matrix)
        revised["employees"] = [row for row in revised["employees"] if row["employee"] not in DEPARTED]
        for group in revised["review_groups"].values():
            group["reviewers"] = [name for name in group["reviewers"] if name not in DEPARTED.values()]
        after = effective_scopes(revised, active_employees())["employees"]
        expected = {employee: sorted(set(reviewers) - set(DEPARTED))
                    for employee, reviewers in before.items() if employee not in DEPARTED}
        if expected != after:
            frappe.throw("PC departed-reviewer repair stopped: unexpected scope changes.")

        history = json.loads(doc.history_json or "[]")
        history.append({"revision": int(doc.revision or 0), "matrix": matrix,
                        "saved_by": frappe.session.user, "saved_at": str(frappe.utils.now_datetime()),
                        "reason": "Retire departed PC reviewers and restore active reviewer scopes"})
        doc.revision = int(doc.revision or 0) + 1
        revised["routing_version"] = "people-setup-" + str(doc.revision)
        doc.configuration_json = json.dumps(revised, ensure_ascii=False, sort_keys=True)
        doc.history_json = json.dumps(history, ensure_ascii=False, sort_keys=True)
        previous = frappe.flags.sig_people_routing_service
        frappe.flags.sig_people_routing_service = True
        try:
            doc.save(ignore_permissions=True)
        finally:
            frappe.flags.sig_people_routing_service = previous
