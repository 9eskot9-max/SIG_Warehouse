"""Post-migrate reconciliation for SIG Warehouse's repeatable site invariants."""


def run():
    from sig_warehouse.sig_warehouse.permissions import (
        reconcile_payment_terms_template_permissions,
    )
    from sig_warehouse.sig_warehouse.return_closure import initialize_return_policy_start

    initialize_return_policy_start()
    reconcile_payment_terms_template_permissions()
    set_desk_home_page()


def set_desk_home_page():
    """An empty /desk route renders the Page in this default; land everyone on My Page (role All)."""
    import frappe

    if frappe.db.exists("Page", "sig-hub") and frappe.db.get_default("desktop:home_page") != "sig-hub":
        frappe.db.set_default("desktop:home_page", "sig-hub")
        frappe.clear_cache()
