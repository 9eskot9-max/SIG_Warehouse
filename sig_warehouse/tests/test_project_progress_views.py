"""Project Progress filters each view in SQL, so the row limit cannot hide open cycles, and reports the total."""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace


def _run(view, total=675):
    frappe = ModuleType("frappe")
    frappe.whitelist = lambda: lambda function: function
    frappe.utils = SimpleNamespace(nowdate=lambda: "2026-12-01")
    seen = []

    def sql(query, values=(), as_dict=False):
        seen.append((query, values))
        return [[total]] if query.startswith("SELECT COUNT(*)") else []

    frappe.db = SimpleNamespace(sql=sql)
    sys.modules["frappe"] = frappe
    rules = ModuleType("sig_warehouse.sig_warehouse.cycle_rules")
    rules.derive_cycle_state = lambda row: ("", None)
    sys.modules["sig_warehouse.sig_warehouse.cycle_rules"] = rules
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
