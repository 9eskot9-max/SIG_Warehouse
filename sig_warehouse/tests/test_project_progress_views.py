"""Project Progress filters each view in SQL, so the row limit cannot hide open cycles, and reports the total."""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace


_PP_KEYS = ("frappe", "sig_warehouse.sig_warehouse.cycle_rules", "sig_warehouse.sig_warehouse.operations_workbench")


def _run(view, total=675, allowed=True, extra_rows=None):
    """Run the page module with stubs, then restore sys.modules so other tests see nothing new."""
    saved = {k: sys.modules.get(k) for k in _PP_KEYS}
    try:
        return _run_inner(view, total, allowed, extra_rows)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def _run_inner(view, total, allowed, extra_rows):
    frappe = ModuleType("frappe")
    frappe.whitelist = lambda: lambda function: function
    frappe.utils = SimpleNamespace(nowdate=lambda: "2026-12-01")
    seen = []

    def sql(query, values=(), as_dict=False):
        seen.append((query, values))
        if query.startswith("SELECT COUNT(*)"):
            return [[total]]
        if "INVOICE_GENERATED" in query:
            return [SimpleNamespace(cycle="C1", at="2026-11-20 10:00:00")]
        return extra_rows if extra_rows is not None and "FROM `tabSIG Site Cycle` sc" in query else []

    frappe.db = SimpleNamespace(sql=sql)
    sys.modules["frappe"] = frappe
    rules = ModuleType("sig_warehouse.sig_warehouse.cycle_rules")
    rules.derive_cycle_state = lambda row: ("", None)
    sys.modules["sig_warehouse.sig_warehouse.cycle_rules"] = rules
    ops = ModuleType("sig_warehouse.sig_warehouse.operations_workbench")
    def gate():
        if not allowed:
            raise PermissionError("denied")

    ops._require_cycle_dashboard_access = gate
    sys.modules["sig_warehouse.sig_warehouse.operations_workbench"] = ops
    source = Path(__file__).resolve().parents[1] / "sig_warehouse" / "project_progress.py"
    spec = importlib.util.spec_from_file_location("project_progress_views_under_test", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    result = module.get_progress(view=view)
    count_query, count_values = next(q for q in seen if q[0].startswith("SELECT COUNT(*)"))
    main_query = next(q for q, _ in seen if "FROM `tabSIG Site Cycle` sc WHERE" in q and not q.startswith("SELECT COUNT"))
    return result, count_query, count_values, main_query


def test_current_view_is_open_cycles_only_and_reports_total():
    result, count_query, _, main_query = _run("current")
    assert "IFNULL(sc.terminal, 0) = 0" in count_query and "IFNULL(sc.terminal, 0) = 0" in main_query
    assert "LIMIT 1500" in main_query
    assert result["total"] == 675 and result["truncated"] is True


def test_each_view_filters_in_sql():
    assert "IFNULL(sc.terminal, 0) = 1" in _run("history")[1]
    assert "`tabToDo`" in _run("followup")[1]
    assert "delay_reason" in _run("blockers")[1]
    _, query, values, _ = _run("review")
    assert "AMBIGUOUS" in query and values[-1] == "%AMBIGUOUS%"


def test_current_view_excludes_parked_cycles():
    _, count_query, _, main_query = _run("current")
    assert "<> 'Parked'" in count_query and "<> 'Parked'" in main_query
    assert "<> 'Parked'" not in _run("history")[1]


def test_page_data_requires_the_operations_audience():
    import pytest
    with pytest.raises(PermissionError):
        _run("current", allowed=False)


def test_rows_carry_the_first_invoice_date_from_evidence():
    row = SimpleNamespace(name="C1", site_key="S1", site="S1", project="P", po="", wo="", scope_id="", stage="4 - Invoicing", terminal=0,
                          closed_on=None, gross_value=0, delay_reason="", delay_note="", cycle_flags="", resolution_state="", stage_due_on=None,
                          last_event_at=None, last_event_code="", asbuilt_at=None, pimp_at=None, tcn_at=None, mir_at=None, first_visit_at=None,
                          mapping_at=None, boq_at=None, tags_at=None, photos_at=None, warranty_at=None, ho_at=None, get=lambda k, d=None: None)
    row.get = lambda key, default=None: getattr(row, key, default)
    result, *_ = _run("current", extra_rows=[row])
    assert result["rows"][0]["invoice_at"] == "2026-11-20 10:00:00"
