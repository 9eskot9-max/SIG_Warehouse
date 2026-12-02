app_name = "sig_warehouse"
app_title = "SIG Warehouse"
app_publisher = "SIG"
app_description = "ERP-native warehouse workbench: dispatch, returns and custody for ERPNext"
app_email = "it@sigtele.com"
app_license = "mit"

# Frappe v16 desktop (apps) screen. On v15 this hook feeds the /apps page and is harmless.
add_to_apps_screen = [
    {
        "name": "sig_warehouse",
        "logo": "/assets/sig_warehouse/images/sig-mark.png",
        "title": "SIG",
        "route": "/desk/sig-hub",
    }
]

before_migrate = "sig_warehouse.sig_operations.excel_setup.prepare_roles"
before_install = "sig_warehouse.sig_operations.excel_setup.prepare_roles"
after_install = [
    "sig_warehouse.sig_warehouse.patches.v1_0.add_excel_setup.execute",
    "sig_warehouse.sig_warehouse.patches.v1_0.add_employee_inbound_phones.execute",
]

# Capture the effective date at the migration that first deploys the 10-day policy.
after_migrate = "sig_warehouse.after_migrate.run"

# 2026-09-22: doctype_js used to ALSO register stock_entry.js here, while
# app_include_js (below) already loads the exact same file on every desk
# page. Frappe evaluates both hooks independently - a Stock Entry form was
# loading this file twice, so its frappe.ui.form.on('Stock Entry', ...)
# handler (and therefore every "Declare ..." button) was registered twice.
# app_include_js alone is sufficient (it is what actually makes the file
# reach the Kanban board too) and carries the cache-busting ?v= query, so
# doctype_js is dropped rather than kept as a second copy.
doctype_js = {
    "Journal Entry": "public/js/pc_journal_receipt.js",
    "Request for Quotation": "public/js/rfq_whatsapp.js",
    "SIG PC Transaction": "public/js/pc_transaction.js",
    "SIG Client Collection Draft": "public/js/client_collection_draft.js",
    "SIG Warehouse Intake": "public/js/warehouse_intake.js",
    "SIG Field Ops Settings": "public/js/field_ops_settings.js",
    "SIG Candidate Intake": "public/js/sig_candidate_intake.js",
    "SIG PC Sender Staging": "public/js/sig_pc_sender_staging.js",
}

# The legacy short names remain valid for old bookmarks; they use the same
# native draft-JE writer. Overrides run before Server Script dispatch in v15.
override_whitelisted_methods = {
    "sig_pc_close_transaction": "sig_warehouse.sig_warehouse.pc_journal.confirm_receipt",
    "sig_pc_create_pc_journal_draft": "sig_warehouse.sig_warehouse.pc_journal.confirm_receipt",
    "sig_pc_reject_transaction": "sig_warehouse.sig_warehouse.pc_journal.reject_receipt",
    # Keep the established API route while moving invoice evidence allocation
    # into app-owned, reviewable code. The implementation enforces the same
    # Sales Invoice read boundary as the former API Server Script.
    "register_tawal_invoice_evidence": "sig_warehouse.sig_warehouse.tawal_invoice_evidence.register_tawal_invoice_evidence",
    "register_attendance": "sig_warehouse.sig_hr.whatsapp_attendance.register_attendance",
}
permission_query_conditions = {
    "SIG PC Transaction": "sig_warehouse.sig_warehouse.pc_journal.transaction_query_conditions",
    "Journal Entry": "sig_warehouse.sig_warehouse.pc_journal.journal_entry_query_conditions",
    "SIG PM Weekly Review": "sig_warehouse.sig_operations.pm_weekly.get_permission_query_conditions",
}
has_permission = {
    "SIG PC Transaction": "sig_warehouse.sig_warehouse.pc_journal.transaction_permission",
    "Journal Entry": "sig_warehouse.sig_warehouse.pc_journal.journal_entry_permission",
    "SIG PM Weekly Review": "sig_warehouse.sig_operations.pm_weekly.has_permission",
}

# Root cause of the 2026-09-18 freeze found and fixed (isolated offline
# repro against 216 mock cards, no live server involved): sig_setup_kanban_
# updates wrote $badge.text(count) unconditionally on every call. .text()
# replaces the DOM text node even when the value is unchanged - a real
# childList mutation - and this ran inside a MutationObserver watching
# childList:true, so every write re-triggered the observer, forever. This
# line predates this session's availability-dot work entirely; it was only
# ever exposed once two earlier, unrelated bugs (wrong hook, then a
# TDZ ordering crash) stopped preventing the script from running at all.
# Fixed by only writing when the value actually changes - repro confirmed
# clean afterward (2 update() calls total, matching expectations, vs 2000+
# before).
#
# NOT using doctype_list_js for material_request_list.js (2026-09-19):
# confirmed live that Frappe only reliably evaluates a doctype's __list_js
# when its full meta happens to already be cached - e.g. switching from the
# plain List view to the Kanban sub-view client-side works, because the
# List view's own load already pulled it in - but a direct page load or a
# plain reload of the Kanban URL itself does not reliably trigger it, so
# the whole enhancement (including the availability dots) silently doesn't
# run on a fresh visit. app_include_js loads unconditionally on every desk
# page instead, sidestepping that lazy-meta dependency entirely; the file's
# own sig_maybe_setup_kanban() already checks frappe.get_route() before
# doing anything, so it is a safe no-op everywhere except this one board.
# Version query forces Desk clients/CDNs to fetch the current bundle after a
# deploy; the unversioned app-included URL can remain cached for a long time.
#
# 2026-09-22 performance/correctness pass (see docs/kanban_dispatch_queue_
# fix_handoff.md and MASTER-ERP-INTEGRATION.md §0.2e for the measured
# before/after): all three files are now wrapped in their own IIFE so
# identically-named functions across them can never collide again (this is
# what caused the toolbar "Dispatch / Return" button to silently call the
# wrong dialog and throw); material_request_list.js no longer polls a
# 1-second setInterval or text-scans ~4,300 elements per tick, and the
# availability check is cached with a TTL instead of re-fetching every MR on
# every board redraw.
app_include_js = [
    "/assets/sig_warehouse/js/sig_flat_navigation.js?v=20261202-1",
    "/assets/sig_warehouse/js/fa_icon_shim.js?v=20261101-1",
    "/assets/sig_warehouse/js/material_request_list.js?v=20261111-dq-1",
    "/assets/sig_warehouse/js/material_request.js?v=20261111-dq-1",
    "/assets/sig_warehouse/js/stock_entry.js?v=20260929-2",
    "/assets/sig_warehouse/js/warehouse_workspace_redirect.js?v=20261128-1",
    "/assets/sig_warehouse/js/print_download.js?v=20261106-share-3",
    "/assets/sig_warehouse/js/site_cycle_connections.js?v=20261026-1",
]

app_include_css = ["/assets/sig_warehouse/css/sig_flat_navigation.css?v=20261112-1"]

# Field visit feed (gate F1: shadow; see docs/field_visit_feed_design.md). Runs every 15 minutes; mode is
# SIG Field Ops Settings.feed_mode (Off / Shadow / Live) and defaults to Shadow.
scheduler_events = {
    "daily": [
        "sig_warehouse.sig_warehouse.return_closure.close_expired_return_windows",
        "sig_warehouse.sig_hr.onboarding_refresh.run_daily_refresh",
        "sig_warehouse.sig_hr.expiry_todos.sync_expiry_todos",
    ],
    "cron": {
        "*/15 * * * *": ["sig_warehouse.sig_warehouse.field_feed.run_feed",
                         "sig_warehouse.sig_accounting.tawal_router.run_scheduled"],
        "*/5 * * * *": ["sig_warehouse.sig_operations.app_connections.dispatch_pending"],
    },
    # HR email request replies (WhatsApp Inbox -> SIG Employee Onboarding.proposed_email, for HR review only).
    "hourly": [
        "sig_warehouse.sig_operations.pm_weekly.run_scheduled",
        "sig_warehouse.sig_operations.no_visit_nudge.run_scheduled",
        "sig_warehouse.sig_hr.email_request.collect_email_replies",
        "sig_warehouse.sig_hr.candidate_intake.collect_candidate_replies",
        "sig_warehouse.sig_warehouse.pc_task_queue.sync_pc_review_todos",
        "sig_warehouse.sig_warehouse.payment_state.refresh_payment_states",
    ],
}

override_doctype_dashboards = {
    "Project": "sig_warehouse.sig_warehouse.dashboards.project",
    "Material Request": "sig_warehouse.sig_warehouse.dashboards.material_request",
    "Stock Entry": "sig_warehouse.sig_warehouse.dashboards.stock_entry",
    "Delivery Note": "sig_warehouse.sig_warehouse.dashboards.delivery_note",
    "Purchase Receipt": "sig_warehouse.sig_warehouse.dashboards.purchase_receipt",
    "Sales Order": "sig_warehouse.sig_warehouse.dashboards.sales_order",
    "Sales Invoice": "sig_warehouse.sig_warehouse.dashboards.sales_invoice",
    "Purchase Order": "sig_warehouse.sig_warehouse.dashboards.purchase_order",
    "Purchase Invoice": "sig_warehouse.sig_warehouse.dashboards.purchase_invoice",
    "Payment Entry": "sig_warehouse.sig_warehouse.dashboards.payment_entry",
    "Journal Entry": "sig_warehouse.sig_warehouse.dashboards.journal_entry",
    "Asset": "sig_warehouse.sig_warehouse.dashboards.asset",
    "SIG Site Cycle": "sig_warehouse.sig_warehouse.dashboards.site_cycle",
    "SIG Field Visit": "sig_warehouse.sig_warehouse.dashboards.field_visit",
    "SIG Tawal Invoice Link": "sig_warehouse.sig_warehouse.dashboards.tawal_invoice_link",
    "SIG Evidence Event": "sig_warehouse.sig_warehouse.dashboards.evidence_event",
    "SIG Field Session": "sig_warehouse.sig_warehouse.dashboards.field_session",
    "Asset Movement": "sig_warehouse.sig_warehouse.dashboards.asset_movement",
}

doc_events = {
    "Employee": {
        "validate": "sig_warehouse.sig_warehouse.employee_phones.validate_employee",
    },
    "Sales Invoice": {
        "on_submit": "sig_warehouse.sig_warehouse.tawal_invoice_hooks.close_cycles_on_submit",
        "on_cancel": "sig_warehouse.sig_warehouse.tawal_invoice_hooks.reopen_cycles_on_cancel",
    },
    "SIG Field Reporter Map": {
        "validate": "sig_warehouse.sig_warehouse.employee_phones.validate_field_mapping",
    },
    "Address": {
        "validate": "sig_warehouse.sig_warehouse.address_links.validate_address",
    },
    "ToDo": {
        "after_insert": "sig_warehouse.sig_operations.app_connections.on_todo_after_insert",
        "on_update": "sig_warehouse.sig_operations.app_connections.on_todo_after_update",
    },
    "Journal Entry": {
        "before_insert": "sig_warehouse.sig_warehouse.pc_journal.guard_legacy_cycle",
        "validate": "sig_warehouse.sig_warehouse.pc_funding.validate_journal_entry",
        "on_update_after_submit": "sig_warehouse.sig_warehouse.pc_funding.prevent_funding_edits_after_submit",
    },
    "Stock Entry": {
        # Child-line custom_site is the authoritative allocation.  A
        # single-site entry gets a header summary at insert time so normal
        # Stock Entry search/filtering finds it too; multi-site entries stay
        # header-blank rather than being assigned a misleading first site.
        "before_insert": "sig_warehouse.sig_warehouse.site_material_issue.sync_stock_entry_site_summary",
        "on_submit": "sig_warehouse.sig_warehouse.rollup.on_stock_entry_submit",
        "on_cancel": "sig_warehouse.sig_warehouse.rollup.on_stock_entry_cancel",
    },
    "Material Request": {
        "validate": "sig_warehouse.sig_warehouse.rollup.set_display_title",
        "on_submit": "sig_warehouse.sig_warehouse.rollup.on_material_request_submit",
        "on_cancel": "sig_warehouse.sig_warehouse.rollup.on_material_request_cancel",
        "on_update_after_submit": "sig_warehouse.sig_warehouse.rollup.on_material_request_update_after_submit",
    },
    "Request for Quotation": {
        "validate": "sig_warehouse.sig_warehouse.rfq_whatsapp.sync_supplier_contacts",
    },
}

# Verification QR (sig_verify): register the app-owned submit hook for configured doctypes.
from sig_warehouse.sig_verify.registry import VERIFIABLE as _SIG_VERIFIABLE  # noqa: E402

for _doctype in _SIG_VERIFIABLE:
    _events = doc_events.setdefault(_doctype, {})
    _handlers = _events.get('on_submit', [])
    if isinstance(_handlers, str):
        _handlers = [_handlers]
    _events['on_submit'] = [*_handlers, 'sig_warehouse.sig_verify.events.on_submit']

# SIG Letters: helpers used by the app-owned infographic print format.
jinja = {
    "methods": [
        "sig_warehouse.sig_letters.render.table_data",
        "sig_warehouse.sig_letters.render.items_list",
        "sig_warehouse.sig_letters.render.heading_parts",
        "sig_warehouse.sig_letters.render.inline_html",
    ]
}

# Multi-colour rail icons for the SIG dock (sig-finance, sig-warehouse, sig-operations, sig-hr).
app_include_icons = ["/assets/sig_warehouse/icons/sig-icons.svg"]
