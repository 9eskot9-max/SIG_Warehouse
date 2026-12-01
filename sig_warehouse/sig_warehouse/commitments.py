"""TCN commitments: every approved TCN window checked against recorded field sessions.

The approved TCN is the plan of record, so this needs no saved plan: a window is *met* when the site was
visited from one day before its start to one day after its end, *late* when the first visit came up to
seven days after the end, *missed* when no visit came and that week has passed, and *pending* while the
visit can still come. Pure functions; the endpoint in field_planner_api feeds them.
"""
from collections import Counter, OrderedDict
from datetime import date, datetime, timedelta

from sig_warehouse.sig_warehouse.tcn_activity import category

LATE_DAYS = 7
EARLY_DAYS = 1
INCIDENT_STREAM = "tiinc"


def _day(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def week_start(day):
    """Sunday of the week holding ``day`` (the field week starts on Sunday)."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def windows(tcns, since, today):
    """Distinct (site, start, end, code) windows starting from ``since`` until ``today``."""
    seen, out = set(), []
    for t in tcns:
        start = _day(t.get("start") or t.get("occurred_at"))
        end = _day(t.get("end")) or start
        site = t.get("site_key") or t.get("site")
        if not site or not start or start < since or start > today:
            continue
        end = max(end, start)
        key = (site, start, end)
        if key in seen:
            continue
        seen.add(key)
        out.append({"site": site, "start": start, "end": end, "code": str(t.get("planned_activity") or t.get("code") or "")})
    return out


def judge(window, visits, today):
    """-> (result, leader, visit_day) for one window. ``visits`` are (day, leader) for the same site."""
    lo = window["start"] - timedelta(days=EARLY_DAYS)
    hits = sorted(v for v in visits if lo <= v[0] <= window["end"] + timedelta(days=LATE_DAYS))
    ontime = [v for v in hits if v[0] <= window["end"] + timedelta(days=1)]
    if ontime:
        return "met", ontime[0][1], ontime[0][0]
    if hits:
        return "late", hits[0][1], hits[0][0]
    if window["end"] + timedelta(days=LATE_DAYS) >= today:
        return "pending", "", None
    return "missed", "", None


def review(tcns, sessions, today, since, leader_names=None, max_listed=200):
    """Summarise windows by week and leader, plus this week's visits per leader and the incident share.

    sessions: [{"site_key", "employee", "stream", "start_at"}]. leader_names maps employee id -> display name.
    """
    names = leader_names or {}
    today, since = _day(today), _day(since)
    visits = {}
    for s in sessions:
        d = _day(s.get("start_at"))
        if d and s.get("site_key"):
            visits.setdefault(s["site_key"], []).append((d, s.get("employee") or ""))
    weeks, team, listed = OrderedDict(), {}, []
    for w in sorted(windows(tcns, since, today), key=lambda w: (w["start"], w["site"])):
        result, leader, visit_day = judge(w, visits.get(w["site"], []), today)
        weeks.setdefault(week_start(w["start"]).isoformat(), Counter())[result] += 1
        if leader and result in ("met", "late"):
            team.setdefault(names.get(leader, leader), Counter())[result] += 1
        listed.append({"site": w["site"], "week": week_start(w["start"]).isoformat(), "code": w["code"], "type": category(w["code"]),
                       "start": w["start"].isoformat(), "end": w["end"].isoformat(), "result": result,
                       "leader": names.get(leader, leader) if leader else "", "visit": visit_day.isoformat() if visit_day else ""})
    this_week = week_start(today)
    week_visits, week_incident = Counter(), Counter()
    for s in sessions:
        d = _day(s.get("start_at"))
        if d and d >= this_week:
            who = names.get(s.get("employee"), s.get("employee") or "")
            week_visits[who] += 1
            if s.get("stream") == INCIDENT_STREAM:
                week_incident[who] += 1
    missed = [c for c in reversed(listed) if c["result"] == "missed"][:max_listed]
    return {"weeks": {k: dict(v) for k, v in weeks.items()}, "team": {k: dict(v) for k, v in team.items()},
            "missed": missed, "week_visits": dict(week_visits), "week_incident": dict(week_incident),
            "since": since.isoformat(), "week_start": this_week.isoformat()}
