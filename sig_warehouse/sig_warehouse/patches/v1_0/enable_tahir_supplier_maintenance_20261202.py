"""Give Tahir the existing narrow Supplier maintenance role through his profile."""

import frappe


def execute():
    user_name = "tahir.shahzad@sigtele.com"
    profile_name = "Warehouse Manager + PC Reviewer"
    role = "SIG Supplier Maintainer"
    user = frappe.get_doc("User", user_name)
    if user.role_profile_name != profile_name:
        frappe.throw("Tahir's role profile changed; review Supplier access before migration.")
    users = frappe.get_all("User", filters={"role_profile_name": profile_name}, pluck="name")
    if set(users) != {user_name}:
        frappe.throw("Tahir's role profile is shared; review its users before migration.")
    if not frappe.db.exists("Role", role):
        frappe.throw("The Supplier Maintainer role is missing.")
    perms = frappe.get_all("Custom DocPerm", filters={"role": role}, fields=["parent", "read", "write", "create", "delete", "export", "submit", "cancel", "amend", "share"])
    if len(perms) != 1 or perms[0].parent != "Supplier" or any(int(perms[0].get(p) or 0) != 1 for p in ("read", "write", "create")) or any(int(perms[0].get(p) or 0) for p in ("delete", "export", "submit", "cancel", "amend", "share")):
        frappe.throw("Supplier Maintainer permissions changed; review before migration.")
    profile = frappe.get_doc("Role Profile", profile_name)
    if role not in {r.role for r in profile.roles}:
        profile.append("roles", {"role": role})
        profile.save(ignore_permissions=True)
    user.reload()
    if role not in {r.role for r in user.roles}:
        user.save(ignore_permissions=True)
    if role not in {r.role for r in frappe.get_doc("User", user_name).roles}:
        frappe.throw("Tahir's Supplier role did not persist.")
