"""Visit type from the TCN: TCN-MDT column I (Remarks) labels the field visits it planned.

RV80 sends Remarks as planned_activity on each TCN_GENERATED event. A field visit whose
leader did not type a type takes it from the TCN of the same site whose planned window
covers the visit day (one day of slack before the window and seven days after it, since crews often
arrive days after a weekly TCN). Different types on equally close TCNs
leave the visit unlabelled for review instead of guessing.
"""
from datetime import datetime, timedelta

INSTALL_CODES = {"FF", "HVAC", "DC", "MODULE", "BB", "LIFELOADDC", "LIVELOADDC", "LDP", "CIVIL", "CB"}
SLACK_DAYS = 1
AFTER_DAYS = 7


def category(code):
    """Remarks code -> SIG Field Visit activity, the same map RV80 uses for the CSV Purpose Reason."""
    code = str(code or "").strip().upper()
    if code == "PAT":
        return "PAT"
    if code == "SURVEY":
        return "SURVEY"
    if code in INSTALL_CODES:
        return "INSTALL"
    if code.startswith("DM") and code[2:] in INSTALL_CODES:
        return "DISMANTLE"
    return None


def match(tcns, visit_day):
    """tcns: [{"activity", "start", "end"}] (dates or datetimes). -> (activity, scope, note)."""
    return match_with_start(tcns, visit_day)[:3]


def match_with_start(tcns, visit_day):
    """Like match, plus the start date of the nearest matched TCN (for showing where a type came from)."""
    best, hits, starts = None, [], []
    for t in tcns:
        code = str(t.get("activity") or "").strip().upper()
        if not code or not t.get("start"):
            continue
        start = _day(t["start"])
        end = max(_day(t.get("end") or t["start"]), start)
        if not start - timedelta(days=SLACK_DAYS) <= visit_day <= end + timedelta(days=AFTER_DAYS):
            continue
        gap = (start - visit_day).days if visit_day < start else max((visit_day - end).days, 0)
        if best is None or gap < best:
            best, hits, starts = gap, [code], [start]
        elif gap == best:
            hits.append(code)
            starts.append(start)
    if not hits:
        return None, "", "", None
    codes = sorted(set(hits))
    kinds = {category(c) for c in codes}
    first = min(starts)
    if None in kinds:
        return None, "+".join(codes), "TCN_ACTIVITY_UNMAPPED:" + "+".join(c for c in codes if not category(c)), first
    if len(kinds) > 1:
        return None, "+".join(codes), "TCN_ACTIVITY_AMBIGUOUS:" + "+".join(codes), first
    return kinds.pop(), "+".join(codes), "", first


def resolve(site_key, start_at):
    """Live lookup for one visit. -> (activity, scope, note)."""
    import frappe
    day = _day(start_at)
    rows = frappe.get_all("SIG Evidence Event",
                          filters={"event_code": "TCN_GENERATED", "site_key": site_key,
                                   "planned_activity": ["is", "set"]},
                          fields=["planned_activity", "occurred_at", "tcn_window_start", "tcn_window_end"],
                          limit_page_length=0)
    return match([{"activity": r.planned_activity, "start": r.tcn_window_start or r.occurred_at,
                   "end": r.tcn_window_end or r.occurred_at} for r in rows], day)


def _day(value):
    if isinstance(value, str):
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    return value.date() if hasattr(value, "date") else value
