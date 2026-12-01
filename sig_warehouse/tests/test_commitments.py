"""TCN commitments: met, late, missed and pending, by week and leader."""
import importlib.util
import sys
from datetime import date
from pathlib import Path
from types import ModuleType

_base = Path(__file__).resolve().parents[1] / "sig_warehouse"
_KEYS = ("sig_warehouse", "sig_warehouse.sig_warehouse", "sig_warehouse.sig_warehouse.tcn_activity")


def _load_isolated(name, path):
    """Load a module that imports the package, then restore sys.modules so other tests see nothing new."""
    saved = {k: sys.modules.get(k) for k in _KEYS}
    try:
        tcn_spec = importlib.util.spec_from_file_location("tcn_activity_for_commitments", _base / "tcn_activity.py")
        tcn_module = importlib.util.module_from_spec(tcn_spec)
        tcn_spec.loader.exec_module(tcn_module)
        package = ModuleType("sig_warehouse.sig_warehouse")
        package.tcn_activity = tcn_module
        sys.modules.setdefault("sig_warehouse", ModuleType("sig_warehouse"))
        sys.modules["sig_warehouse.sig_warehouse"] = package
        sys.modules["sig_warehouse.sig_warehouse.tcn_activity"] = tcn_module
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


c = _load_isolated("commitments_under_test", _base / "commitments.py")

TODAY = date(2026, 12, 2)  # Wednesday; its week starts Sunday 29 Nov


def tcn(site, start, end=None, code="PAT"):
    return {"site_key": site, "start": start, "end": end or start, "planned_activity": code}


def visit(site, day, who="E1", stream="ti5g"):
    return {"site_key": site, "employee": who, "stream": stream, "start_at": day}


def result_of(tcns, sessions, today=TODAY):
    weeks = c.review(tcns, sessions, today, "2026-11-01", {"E1": "Leader One"})["weeks"]
    assert len(weeks) == 1
    return next(iter(weeks.values()))


def test_visit_inside_the_window_is_met():
    assert result_of([tcn("S1", "2026-11-10")], [visit("S1", "2026-11-10")]) == {"met": 1}


def test_visit_the_day_before_or_after_still_counts_as_on_time():
    assert result_of([tcn("S1", "2026-11-10")], [visit("S1", "2026-11-09")]) == {"met": 1}
    assert result_of([tcn("S1", "2026-11-10")], [visit("S1", "2026-11-11")]) == {"met": 1}


def test_visit_up_to_a_week_after_is_late():
    assert result_of([tcn("S1", "2026-11-10")], [visit("S1", "2026-11-17")]) == {"late": 1}


def test_no_visit_is_missed_once_the_week_has_passed_and_pending_before():
    assert result_of([tcn("S1", "2026-11-10")], []) == {"missed": 1}
    assert result_of([tcn("S1", "2026-11-28")], []) == {"pending": 1}


def test_other_sites_visits_do_not_count():
    assert result_of([tcn("S1", "2026-11-10")], [visit("S2", "2026-11-10")]) == {"missed": 1}


def test_duplicate_tcns_for_the_same_window_count_once():
    assert result_of([tcn("S1", "2026-11-10"), tcn("S1", "2026-11-10", code="DC")], []) == {"missed": 1}


def test_leaders_are_credited_for_met_and_late_windows_only():
    out = c.review([tcn("S1", "2026-11-10"), tcn("S2", "2026-11-10"), tcn("S3", "2026-11-10")],
                   [visit("S1", "2026-11-10"), visit("S2", "2026-11-16")], TODAY, "2026-11-01", {"E1": "Leader One"})
    assert out["team"] == {"Leader One": {"met": 1, "late": 1}}
    assert [m["site"] for m in out["missed"]] == ["S3"]


def test_this_weeks_load_shows_the_incident_share():
    out = c.review([], [visit("S1", "2026-12-01"), visit("S2", "2026-12-02", stream="tiinc"), visit("S3", "2026-11-20")],
                   TODAY, "2026-11-01", {"E1": "Leader One"})
    assert out["week_visits"] == {"Leader One": 2} and out["week_incident"] == {"Leader One": 1}
    assert out["week_start"] == "2026-11-29"


def test_windows_before_the_start_date_or_in_the_future_are_ignored():
    assert c.review([tcn("S1", "2026-10-20"), tcn("S1", "2026-12-20")], [], TODAY, "2026-11-01")["weeks"] == {}
