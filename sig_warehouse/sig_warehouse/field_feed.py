"""Field visit feed runner (gate F1: SHADOW). See docs/field_visit_feed_design.md.

Every 15 minutes: pull new Inbox rows from the Google sheet by row cursor, store the
relevant group messages (SIG Field Message), assemble sessions with field_sessions,
and upsert them into SIG Field Session. In Shadow mode nothing else is written: no
SIG Field Visit, no evidence event, no Site Cycle change. Live posting is gate F2.

Mode is set on SIG Field Ops Settings.feed_mode (Off / Shadow / Live). In Live mode (gate
F2) each COMPLETED, PENDING session is posted as a FIELD_VISIT_COMPLETED event through the
existing register_evidence_event endpoint (one code path to SIG Field Visit / Site Cycle),
its SIG Site is created and linked when missing, and a stale feed raises a ToDo.
"""
import hashlib
import traceback
from datetime import datetime, timedelta, timezone

import frappe
from sig_warehouse.sig_warehouse.project_family import resolve_project_family, normalize_family

from sig_warehouse.sig_warehouse import field_sessions as fs
from sig_warehouse.sig_warehouse.employee_phones import load_directory

BACKFILL_FROM = "2026-09-12"           # first run backfills from here (ERP visits end 2026-09-13 09:15)
ERP_LAST_VISIT = "2026-09-13 09:15:33"  # sessions starting at/before this already exist in ERP (E0 restore)
MAX_ROWS_PER_RUN = 1500                 # keeps one run well inside the scheduler timeout during backfill
WINDOW_HOURS = 72                       # re-assembly window; results are trusted from window start + 24 h
RIYADH = timezone(timedelta(hours=3))
POST_BATCH = 25                          # sessions posted per run
STALE_HOURS = 24                         # no Inbox row at all for this long raises an alert
# Owner decision 2026-11-15: a Start without an End is still a visit (end estimated).
POSTABLE_STATUS = ("COMPLETED", "AUTO_CLOSED")
# group stream -> the project label the RV80 evidence events used on Site Cycles (5g / Capex-9 / incident)
STREAM_PROJECT = {"ti5g": "5g", "ticpx": "Capex-9", "ticpx2": "Capex", "tiinc": "incident"}


def _now():
    return datetime.now(timezone.utc).astimezone(RIYADH).replace(tzinfo=None)


def _visit_reporter(directory):
    def resolve(phone, when):
        employee = directory.resolve(phone, "visits", when)
        return employee.name if employee else None
    return resolve


def _store_messages(rows):
    """Insert relevant messages not seen before; returns (stored, last message time)."""
    stored, last_at = 0, None
    for msg in rows:
        if frappe.db.exists("SIG Field Message", msg["msg_key"]):
            continue
        frappe.get_doc({
            "doctype": "SIG Field Message", "msg_key": msg["msg_key"], "stream": msg["stream"], "group": msg["group"],
            "occurred_at": fs.fmt(msg["at"]), "reporter": msg["reporter"], "reporter_name": msg["reporter_name"],
            "kind": msg["kind"], "site_key": msg["site"], "activity_code": msg["activity_code"],
            "activity_raw": msg["activity_raw"], "text": (msg["text"] or "")[:200],
        }).insert(ignore_permissions=True)
        stored += 1
        last_at = fs.fmt(msg["at"]) if last_at is None or fs.fmt(msg["at"]) > last_at else last_at
    return stored, last_at


def _load_window(since):
    out = []
    for r in frappe.get_all(
            "SIG Field Message", filters={"occurred_at": [">=", since], "kind": ["in", ["START", "END", "MEDIA"]]},
            fields=["msg_key", "stream", "group", "occurred_at", "reporter", "reporter_name", "kind", "site_key",
                    "activity_code", "activity_raw", "text"], limit_page_length=0):
        out.append({"msg_key": r.msg_key, "at": fs.parse_ts(str(r.occurred_at)), "stream": r.stream, "group": r.group,
                    "reporter": r.reporter or "", "reporter_name": r.reporter_name or r.reporter or "",
                    "kind": r.kind, "site": r.site_key, "activity_raw": r.activity_raw,
                    "activity_code": r.activity_code, "text": r.text or ""})
    return out


def _upsert_sessions(sessions, trusted_from, sites, directory, *, correct_posted=False):
    n = 0
    for s in sessions:
        if fs.fmt(s["start_at"]) < trusted_from:
            continue
        diags = list(s["diagnostics"])
        matches = directory.matches(s["reporter"], "visits", s["start_at"])
        emp = matches[0].name if len(matches) == 1 else None
        if len(matches) > 1:
            diags.append("AMBIGUOUS_EMPLOYEE_PHONE")
        elif not emp:
            diags.append("NO_EMPLOYEE_FOR_PHONE")
        started = fs.fmt(s["start_at"])
        if "UNRESOLVED_SITE" in diags or "AMBIGUOUS_EMPLOYEE_PHONE" in diags:
            disposition = "REVIEW"
        elif started <= ERP_LAST_VISIT and s["status"] != "OPEN":
            disposition = "IN_ERP_WINDOW"
        elif "AMBIGUOUS_SESSION_OWNER" in diags or "END_REPORTER_DIFFERENT" in diags or "BARE_END_PROJECT_FALLBACK" in diags:
            disposition = "REVIEW"
        else:
            disposition = "PENDING"
        values = {
            "stream": s["stream"], "group": s["group"], "site_key": s["site"],
            "site": s["site"] if s["site"] in sites else None, "reporter": s["reporter"],
            "reporter_name": s["reporter_name"], "employee": emp, "start_at": started,
            "end_at": fs.fmt(s["end_at"]) if s["end_at"] else None, "status": s["status"],
            "hours": s["hours"] if s["hours"] is not None else 0,
            "activity_code": s["activity_code"], "photo_count": s["photos"], "diagnostics": ",".join(diags),
            "disposition": disposition, "start_msg": s["start_msg"], "end_msg": s["end_msg"],
        }
        existing_name = frappe.db.exists("SIG Field Session", s["session_key"])
        if not existing_name:
            existing_name = frappe.db.get_value("SIG Field Session",
                                                {"stream": s["stream"], "group": s["group"],
                                                 "start_msg": s["start_msg"]}, "name")
        if existing_name:
            existing = frappe.db.get_value("SIG Field Session", existing_name,
                                           ["posted", "corrected_by", "diagnostics"], as_dict=True)
            if existing.corrected_by:
                continue
            if existing.posted:
                if correct_posted and disposition == "PENDING" and values["status"] == "COMPLETED":
                    n += int(_correct_estimated_visit(existing_name, values))
                continue
            # A held cycle-attribution session is re-queued: posting now records it without a cycle.
            frappe.db.set_value("SIG Field Session", existing_name, values, update_modified=False)
        else:
            frappe.get_doc(dict(doctype="SIG Field Session", session_key=s["session_key"], **values)).insert(
                ignore_permissions=True)
        n += 1
    return n


def _record_assembly_exceptions(exceptions, trusted_from):
    for event in exceptions:
        if event["at"] < trusted_from:
            continue
        if frappe.db.exists("SIG Field Message", event["msg_key"]):
            frappe.db.set_value("SIG Field Message", event["msg_key"], "diagnostic", event["code"],
                                update_modified=False)
        if event["code"] == "DUPLICATE_START_OTHER_PHONE":
            # The old phone-based assembler may already have created another
            # session for this Start. Hold only unposted, uncorrected rows.
            for row in frappe.get_all("SIG Field Session", filters={
                "start_msg": event["msg_key"], "posted": 0,
                "disposition": ["in", ["PENDING", "REVIEW"]],
            }, fields=["name", "corrected_by", "diagnostics"], limit_page_length=0):
                if row.corrected_by:
                    continue
                diags = set(filter(None, (row.diagnostics or "").split(",")))
                diags.add(event["code"])
                frappe.db.set_value("SIG Field Session", row.name,
                                    {"disposition": "REVIEW", "diagnostics": ",".join(sorted(diags))},
                                    update_modified=False)


def _correct_estimated_visit(session_name, values):
    """Apply a trusted End to a posted estimate without creating another event."""
    session = frappe.get_doc("SIG Field Session", session_name, for_update=True)
    if (session.corrected_by or not session.posted or session.status != "AUTO_CLOSED"
            or not session.visit or not values["end_msg"] or not values["end_at"]
            or str(session.start_at)[:19] != values["start_at"]
            or session.site_key != values["site_key"] or session.reporter != values["reporter"]
            or session.employee != values["employee"]):
        return False
    if not frappe.db.exists("SIG Field Visit", session.visit):
        return False
    visit = frappe.get_doc("SIG Field Visit", session.visit, for_update=True)
    if visit.status != "AUTO_CLOSED" or visit.site_key != session.site_key or str(visit.start_at)[:19] != values["start_at"]:
        return False
    elapsed = fs.parse_ts(values["end_at"]) - fs.parse_ts(values["start_at"])
    if not timedelta(0) < elapsed <= timedelta(hours=fs.CAP_HOURS):
        return False
    hours = round(elapsed.total_seconds() / 3600, 2)
    resolved = ("START_WITHOUT_END", "HARD_CAP_24H", "LATE_END")
    session_diagnostics = [code for code in (session.diagnostics or "").split(",") if code and code not in resolved]
    visit_diagnostics = [code for code in (visit.diagnostic or "").split(",") if code and code not in resolved]
    frappe.db.set_value("SIG Field Visit", visit.name, {
        "status": "COMPLETED", "end_at": values["end_at"], "duration_hours": hours,
        "diagnostic": ",".join(visit_diagnostics + ["LATE_END"]),
    })
    if visit.cycle:
        cycle = frappe.get_doc("SIG Site Cycle", visit.cycle, for_update=True)
        started = values["start_at"]
        first_visit = str(cycle.first_visit_at or "")[:19]
        last_visit = str(cycle.last_visit_at or "")[:19]
        mir = str(cycle.mir_at or "")[:19]
        checkpoint = "unclassified_visits" if not mir else ("impl_visits" if started >= mir else "survey_visits")
        changes = {
            "sessions_auto_closed": max(0, int(cycle.sessions_auto_closed or 0) - 1),
            "sessions_completed": int(cycle.sessions_completed or 0) + 1,
            "on_site_hours": float(cycle.on_site_hours or 0) + hours,
            "first_visit_at": min(first_visit, started) if first_visit else started,
            "last_visit_at": max(last_visit, started),
            checkpoint: int(cycle.get(checkpoint) or 0) + 1,
        }
        if checkpoint == "impl_visits":
            first_impl = str(cycle.first_impl_visit_at or "")[:19]
            changes["first_impl_visit_at"] = min(first_impl, started) if first_impl else started
        visit_dates = frappe.get_all("SIG Field Visit", filters={"cycle": cycle.name, "status": "COMPLETED"},
                                     pluck="start_at", limit_page_length=0)
        changes["visit_days"] = len({str(at)[:10] for at in visit_dates if at})
        frappe.db.set_value("SIG Site Cycle", cycle.name, changes)
    frappe.db.set_value("SIG Field Session", session.name, {
        "status": "COMPLETED", "end_at": values["end_at"], "hours": hours, "end_msg": values["end_msg"],
        "diagnostics": ",".join(session_diagnostics + ["LATE_END"]),
    })
    return True


# ------------------------------------------------------------------ F2: posting
def _batch_id(session_key):
    return "FEED-" + hashlib.sha1(session_key.encode("utf-8")).hexdigest()[:20]


def _call_evidence(payload):
    """Run the register_evidence_event API Server Script in-process with these params."""
    old = frappe.local.form_dict
    frappe.local.form_dict = frappe._dict(payload)
    try:
        frappe.response.pop("message", None)
        frappe.get_doc("Server Script", "register_evidence_event").execute_method()
        return frappe.response.get("message") or {}
    finally:
        frappe.local.form_dict = old


def _ensure_site(site):
    if frappe.db.exists("SIG Site", site):
        return False
    frappe.get_doc({"doctype": "SIG Site", "site_id": site, "site_name": site}).insert(ignore_permissions=True)
    return True


def post_session(name, force=False, cycle_hint=None):
    """Post one PENDING/COMPLETED SIG Field Session. Returns a small result dict.

    force=True skips the status/disposition eligibility gate - used only for a named,
    owner-approved one-off batch of pre-feed historical sessions that have no evidence
    anywhere in ERP (AUTO_CLOSED/OPEN, never PENDING/COMPLETED because they predate the
    live feed). Owner decision 2026-09-23: the estimated end/duration on these does not
    need to be exact, only that the visit happened - see sig_field_post_historical below,
    the only caller that ever passes force=True. The live feed itself never does.
    """
    s = frappe.get_doc("SIG Field Session", name)
    # A recorded visit without a cycle can be allocated later with an explicit cycle.
    unallocated = bool(s.posted and s.visit and frappe.db.exists("SIG Field Visit", s.visit)
                       and not frappe.db.get_value("SIG Field Visit", s.visit, "cycle"))
    if s.posted and not (cycle_hint and unallocated):
        return {"result": "already_posted"}
    if not s.site_key:
        return {"result": "not_eligible", "reason": "UNRESOLVED_SITE"}
    # The Site master is the authority; a code missing from it is a typo, not a new site.
    if not force and not frappe.db.exists("SIG Site", s.site_key):
        return {"result": "not_eligible", "reason": "SITE_NOT_IN_MASTER"}
    attribution_review = bool(cycle_hint and s.disposition == "REVIEW" and
                              "CYCLE_ATTRIBUTION_EXCEPTION" in (s.diagnostics or ""))
    if not force and not unallocated and (s.status not in POSTABLE_STATUS or
                                          (s.disposition != "PENDING" and not attribution_review)):
        return {"result": "not_eligible", "status": s.status, "disposition": s.disposition}
    if s.stream == "ticpx2":
        _check_capex2_scope(s.site_key)
    created_site = _ensure_site(s.site_key)
    who = frappe.db.get_value("Employee", s.employee, "employee_name") if s.employee else None
    now = fs.fmt(_now())
    event_id = _batch_id(s.name) + "-000001"
    end_at = s.end_at or s.start_at
    if (s.activity_code or "UNSPECIFIED") in ("UNSPECIFIED", "UNRESOLVED") and not getattr(s, "corrected_by", None):
        _label_from_tcn(s)
    payload = {
        "event_code": "FIELD_VISIT_COMPLETED", "site_id": s.site_key, "site_key": s.site_key,
        "occurred_at": str(end_at)[:19], "recorded_at": now, "project": STREAM_PROJECT.get(s.stream, s.stream),
        "artifact_ref": s.name, "batch_id": _batch_id(s.name), "seq": 1,
        "operator": "field_feed", "machine": "erpnext",
        "core_version": "F2", "session_key": s.name,
        "status": "AUTO_CLOSED" if s.status == "AUTO_CLOSED" else "COMPLETED", "start_at": str(s.start_at)[:19],
        "end_at": str(end_at)[:19], "duration_hours": s.hours or 0, "reporter": s.reporter,
        "reporter_name": who or s.reporter_name, "activity_code": s.activity_code or "UNSPECIFIED",
        "scope": getattr(s, "scope", None) or "",
        "photo_count": s.photo_count or 0, "visit_ordinal": 0, "diagnostic": s.diagnostics or "",
    }
    if unallocated:
        payload["diagnostic"] = ",".join(item for item in (s.diagnostics or "").split(",")
                                         if item and item != "UNALLOCATED" and not item.startswith("CYCLE_ATTRIBUTION_REASON:"))
    if cycle_hint:
        payload["cycle_hint"] = str(cycle_hint)
    res = _call_evidence(payload)
    ok = res.get("result") in ("created", "duplicate") or bool(
        frappe.db.exists("SIG Evidence Event", event_id) and frappe.db.exists("SIG Field Visit", s.name))
    if not ok:
        reason = str(res.get("reason") or "")
        if res.get("result") == "exception" and reason.startswith("CYCLE_ATTRIBUTION:"):
            if unallocated:
                return {"result": "failed", "detail": res}
            return _record_unallocated(s, who, payload, reason.partition(":")[2])
        note = "POST_FAILED:" + str(res.get("reason") or res)[:80]
        frappe.db.set_value("SIG Field Session", s.name, "diagnostics",
                            ((s.diagnostics or "") + "," + note).strip(","), update_modified=False)
        return {"result": "failed", "detail": res}
    cycle = res.get("cycle") or frappe.db.get_value("SIG Evidence Event", event_id, "cycle")
    for dt, dn in (("SIG Field Visit", s.name), ("SIG Evidence Event", event_id), ("SIG Site Cycle", cycle)):
        if dn and frappe.db.exists(dt, dn):
            frappe.db.set_value(dt, dn, "site", s.site_key, update_modified=False)
    values = {"posted": 1, "disposition": "POSTED",
              "visit": s.name if frappe.db.exists("SIG Field Visit", s.name) else None}
    if unallocated:
        values["diagnostics"] = payload["diagnostic"]
    frappe.db.set_value("SIG Field Session", s.name, values, update_modified=False)
    frappe.db.commit()
    return {"result": res.get("result") or "created", "site_created": created_site, "cycle": cycle}


def _label_from_tcn(s):
    """Fill the visit type from the site's TCN (TCN-MDT column I) when the leader typed none."""
    from sig_warehouse.sig_warehouse import tcn_activity
    activity, scope, note = tcn_activity.resolve(s.site_key, s.start_at)
    diagnostics = [d for d in (s.diagnostics or "").split(",") if d and not d.startswith("TCN_ACTIVITY_")]
    if note:
        diagnostics.append(note)
    values = {"diagnostics": ",".join(diagnostics)}
    if activity:
        values.update(activity_code=activity, scope=scope)
    frappe.db.set_value("SIG Field Session", s.name, values, update_modified=False)
    for key, value in values.items():
        setattr(s, key, value)


def _record_unallocated(s, who, payload, reason):
    """Record the visit without a cycle when no single compatible open cycle exists.

    No evidence event and no cycle counters: allocation is a later, explicit step
    (post_session with cycle_hint), which lets the evidence writer update this visit.
    """
    diagnostics = [item for item in (s.diagnostics or "").split(",")
                   if item and item != "CYCLE_ATTRIBUTION_EXCEPTION" and not item.startswith("CYCLE_ATTRIBUTION_REASON:")]
    diagnostics.append("UNALLOCATED")
    diagnostics.append("CYCLE_ATTRIBUTION_REASON:" + reason.replace(",", ";")[:180])
    visit = frappe.get_doc({
        "doctype": "SIG Field Visit", "session_key": s.name, "project": payload["project"],
        "site_key": s.site_key, "site": s.site_key, "reporter": s.reporter,
        "reporter_name": who or s.reporter_name, "employee": s.employee,
        "start_at": payload["start_at"], "end_at": payload["end_at"], "status": payload["status"],
        "duration_hours": payload["duration_hours"], "activity_code": payload["activity_code"],
        "scope": s.scope or "", "photo_count": payload["photo_count"], "visit_ordinal": 0,
        "cycle": None, "diagnostic": ",".join(diagnostics),
    })
    visit.insert(ignore_permissions=True)
    frappe.db.set_value("SIG Field Session", s.name, {
        "diagnostics": ",".join(diagnostics), "posted": 1, "disposition": "POSTED", "visit": visit.name},
        update_modified=False)
    frappe.db.commit()
    return {"result": "unallocated", "visit": visit.name, "reason": reason}


def _check_capex2_scope(site):
    """The new group's family must not be silently applied to another family's work."""
    for cycle in frappe.get_all("SIG Site Cycle", filters={"site_key": site, "terminal": 0},
                               fields=["name", "project", "erp_project"], limit_page_length=0):
        project = None
        if cycle.erp_project:
            meta = frappe.get_meta("Project")
            fields = [field for field in ("custom_project_family", "custom_family") if meta.has_field(field)]
            if fields:
                project = frappe.db.get_value("Project", cycle.erp_project, fields, as_dict=True)
        resolution = resolve_project_family(project) if project else None
        if resolution and resolution["conflict"]:
            raise ValueError("Capex2 visit needs family reconciliation: %s has conflicting Project family fields" % cycle.name)
        family = resolution["family"] if resolution else normalize_family(cycle.project)
        if cycle.erp_project and not family:
            raise ValueError("Capex2 visit needs family review: %s has no resolved Project family" % cycle.name)
        if family in ("Incident", "Colocation"):
            raise ValueError("Capex2 visit needs scope review: %s has another project's open cycle %s" %
                             (site, cycle.name))


def _post_pending(limit=POST_BATCH):
    names = frappe.get_all("SIG Field Session", filters={"disposition": "PENDING", "status": ["in", list(POSTABLE_STATUS)],
                                                         "posted": 0},
                           order_by="start_at asc", pluck="name", limit_page_length=limit)
    done = failed = new_sites = unallocated = skipped = 0
    for name in names:
        try:
            r = post_session(name)
        except Exception:
            frappe.db.rollback()
            # Keep the full key and original error out of the 140-character title.
            frappe.log_error(title="SIG field feed post failed",
                             message="Session: " + name + "\n" + traceback.format_exc())
            # The caller raises when any posting failed. Persist this diagnostic
            # after rolling back the failed record so its outer rollback cannot
            # erase the original exception and leave only a summary error.
            frappe.db.commit()
            failed += 1
            continue
        if r.get("result") in ("created", "duplicate"):
            done += 1
            new_sites += 1 if r.get("site_created") else 0
        elif r.get("result") == "unallocated":
            unallocated += 1
        elif r.get("result") == "not_eligible":
            skipped += 1      # e.g. a code missing from the Site master; stays visible in Site Visits
        else:
            failed += 1
    return {"posted": done, "failed": failed, "sites_created": new_sites, "unallocated": unallocated,
            "skipped": skipped}


# ------------------------------------------------------------------ health
def _alert_user(st):
    user = st.get("feed_alert_user")
    if user:
        return user
    for u in frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent"):
        if u not in ("Administrator", "Guest") and frappe.db.get_value("User", u, "enabled"):
            return u
    return "Administrator"


def _alert(st, key, text):
    """One open ToDo per alert key (deduplicated)."""
    if frappe.db.exists("ToDo", {"reference_type": "SIG Field Ops Settings",
                                 "description": ["like", "[%s]%%" % key], "status": "Open"}):
        return
    frappe.get_doc({"doctype": "ToDo", "allocated_to": _alert_user(st), "status": "Open", "priority": "High",
                    "reference_type": "SIG Field Ops Settings", "reference_name": "SIG Field Ops Settings",
                    "description": "[%s] %s" % (key, text)}).insert(ignore_permissions=True)


def _close_alert(key):
    for n in frappe.get_all("ToDo", filters={"description": ["like", "[%s]%%" % key], "status": "Open"}, pluck="name"):
        frappe.db.set_value("ToDo", n, "status", "Closed")


BACKLOG_REVIEW_DAYS = 3        # a session needing a person this long raises the backlog alert
BACKLOG_UNALLOCATED_DAYS = 14  # a visit still without a cycle after this long raises it too


def _backlog_alert(st, now):
    """One deduplicated ToDo while sessions or visits are stuck; closes itself when clear."""
    review = frappe.db.count("SIG Field Session", {
        "posted": 0, "disposition": "REVIEW",
        "start_at": ["<", fs.fmt(now - timedelta(days=BACKLOG_REVIEW_DAYS))]})
    unallocated = frappe.db.count("SIG Field Session", {
        "posted": 1, "diagnostics": ["like", "%UNALLOCATED%"],
        "start_at": ["<", fs.fmt(now - timedelta(days=BACKLOG_UNALLOCATED_DAYS))]})
    if review or unallocated:
        _alert(st, "SIG-FEED-BACKLOG",
               "%d field session(s) have waited over %d days for a person (unknown site or similar) and %d visit(s) "
               "have had no cycle for over %d days. Open Site Visits, view Needs review."
               % (review, BACKLOG_REVIEW_DAYS, unallocated, BACKLOG_UNALLOCATED_DAYS))
    else:
        _close_alert("SIG-FEED-BACKLOG")
    return review, unallocated


def run_feed(rebuild=False):
    st = frappe.get_single("SIG Field Ops Settings")
    mode = st.get("feed_mode") or "Shadow"
    if mode == "Off":
        return {"result": "off"}
    now = _now()
    try:
        cursor = int(st.get("feed_cursor") or 0)
        if not cursor:
            cursor = fs.first_row_at_or_after(BACKFILL_FROM + " 00:00:00")
        sites = set(frappe.get_all("SIG Site", pluck="name", limit_page_length=0))
        site_lookup = {str(site).upper(): str(site) for site in sites}
        rows, last_n, caught_up, last_row_at = [], cursor, True, None
        for n, row in fs.fetch_rows(cursor):
            last_n = n
            last_row_at = row[0]
            msg = fs.parse_row(row, known_sites=site_lookup)
            if msg and msg["kind"] in ("START", "END", "MEDIA"):
                rows.append(msg)
            if n - cursor >= MAX_ROWS_PER_RUN:
                caught_up = False
                break
        stored, last_at = _store_messages(rows)

        # Full rebuild until the backfill has caught up once (or on demand); afterwards a 72 h window is enough
        # because no session lasts more than 24 h. While still catching up, time is measured from the newest
        # stored message so a half-loaded backlog is not expired by the real clock.
        full = rebuild or not caught_up or not st.get("feed_backfill_done")
        newest_now = frappe.db.sql("select max(occurred_at) from `tabSIG Field Message`")[0][0]
        ref = now if (caught_up or not newest_now) else fs.parse_ts(str(newest_now))
        window_start = "2000-01-01 00:00:00" if full else fs.fmt(ref - timedelta(hours=WINDOW_HOURS))
        trusted_from = "2000-01-01 00:00:00" if full else fs.fmt(ref - timedelta(hours=WINDOW_HOURS - 24))
        window = _load_window(window_start)
        directory = load_directory()
        sessions, exceptions = fs.assemble(
            window, ref, known_sites=sites,
            reparse_from=fs.fmt(ref - timedelta(hours=WINDOW_HOURS)), resolve_reporter=_visit_reporter(directory))
        touched = _upsert_sessions(sessions, trusted_from, sites, directory,
                                    correct_posted=mode == "Live" and caught_up)
        _record_assembly_exceptions(exceptions, trusted_from)

        posted = {"posted": 0, "failed": 0, "sites_created": 0, "unallocated": 0, "skipped": 0}
        if mode == "Live" and caught_up:
            frappe.db.commit()
            posted = _post_pending()
            if posted["failed"]:
                raise RuntimeError("Field evidence posting failed for %d session(s); see SIG field feed post failed logs." %
                                   posted["failed"])
            from sig_warehouse.sig_warehouse import site_visits
            posted["allocated"] = site_visits.allocate_unallocated()
            _backlog_alert(st, now)

        newest = frappe.db.sql("select max(occurred_at) from `tabSIG Field Message`")[0][0]
        inbox_at = last_row_at or st.get("feed_last_inbox_at")
        stale_h = (now - fs.parse_ts(str(inbox_at))).total_seconds() / 3600.0 if inbox_at else 0
        status = "OK (%s)%s: +%d messages, %d sessions" % (mode, "" if caught_up else " backfilling", stored, touched)
        if mode == "Live":
            status += ", posted %d (%d without a cycle, %d allocated later, %d not eligible, %d failed, %d sites created)" % (
                posted["posted"], posted["unallocated"], posted.get("allocated", 0), posted["skipped"],
                posted["failed"], posted["sites_created"])
        if stale_h > STALE_HOURS:
            status = "STALE: no Inbox rows for %d h" % stale_h
            _alert(st, "SIG-FEED-STALE", "The WhatsApp group feed has had no new sheet rows for %d hours (last row %s). "
                   "Check the Maytapi automation and the Google sheet 'Whatsapp to sheet Automation'." % (stale_h, inbox_at))
        else:
            _close_alert("SIG-FEED-STALE")
        _close_alert("SIG-FEED-ERROR")
        frappe.db.set_value("SIG Field Ops Settings", "SIG Field Ops Settings", {
            "feed_cursor": last_n, "feed_last_run": fs.fmt(now), "feed_last_message_at": newest,
            "feed_last_inbox_at": str(inbox_at)[:19] if inbox_at else None,
            "feed_backfill_done": 1 if (caught_up or st.get("feed_backfill_done")) else 0,
            "feed_status": status, "feed_error": None})
        frappe.db.commit()
        return {"result": "ok", "mode": mode, "cursor": last_n, "stored": stored, "sessions": touched,
                "exceptions": len(exceptions), **posted}
    except Exception:
        frappe.db.rollback()
        error = traceback.format_exc()
        frappe.log_error(title="SIG field feed run failed", message=error)
        frappe.db.set_value("SIG Field Ops Settings", "SIG Field Ops Settings", {
            "feed_last_run": fs.fmt(now), "feed_status": "ERROR", "feed_error": error[-900:]})
        frappe.db.commit()
        _alert(st, "SIG-FEED-ERROR", "The field visit feed run failed; see SIG Field Ops Settings > Last Error and the Error Log.")
        frappe.db.commit()
        # Scheduler success means evidence acceptance succeeded, not just that
        # the runner swallowed its exception. Settings/error alert are committed.
        raise


@frappe.whitelist()
def sig_field_feed_import_capex2(since="", dry_run=1):
    """Preview/import only the newly enabled group, without resetting the Inbox cursor.

    Default to the current 72-hour session window. Older history requires an
    explicit dated preview; no force-posting of unpaired/auto-closed sessions.
    """
    if "System Manager" not in frappe.get_roles():
        frappe.throw("Not permitted", frappe.PermissionError)
    now = _now()
    trusted_from = fs.fmt(fs.parse_ts(str(since))) if since else fs.fmt(now - timedelta(hours=WINDOW_HOURS))
    # Include an earlier Start for a session whose End falls inside the window.
    fetch_from = fs.fmt(fs.parse_ts(trusted_from) - timedelta(hours=24))
    # Inbox A's inferred Google type varies across exports. Compare canonical
    # timestamps locally, as the normal cursor initializer does, instead of a
    # GViz string/date comparison that can silently return zero rows.
    group_rows = fs._gviz("select A,C,D,E,F where E = '120363025557580310@g.us'")
    raw = [row for row in group_rows if row and str(row[0])[:19] >= fetch_from]
    messages = []
    for row in raw:
        if len(row) >= 5:
            message = fs.parse_row(row[:5])
            if message and message["kind"] in ("START", "END", "MEDIA"):
                messages.append(message)
    directory = load_directory()
    sessions, exceptions = fs.assemble(messages, now, resolve_reporter=_visit_reporter(directory))
    current = [session for session in sessions if fs.fmt(session["start_at"]) >= trusted_from]
    result = {"since": trusted_from, "source_rows": len(raw), "messages": len(messages),
              "sessions": [{"site": session["site"], "status": session["status"],
                            "start_at": fs.fmt(session["start_at"]),
                            "end_at": fs.fmt(session["end_at"]) if session["end_at"] else None}
                           for session in current], "exceptions": len(exceptions)}
    if int(dry_run):
        return {"result": "preview", **result}
    stored, _last = _store_messages(messages)
    sites = set(frappe.get_all("SIG Site", pluck="name", limit_page_length=0))
    touched = _upsert_sessions(sessions, trusted_from, sites, directory)
    _record_assembly_exceptions(exceptions, trusted_from)
    frappe.db.commit()
    return {"result": "imported", "stored": stored, "touched": touched,
            "posting": "normal live feed; no forced historical visits", **result}


@frappe.whitelist()
def sig_field_feed_run_now(rebuild=0):
    if "System Manager" not in frappe.get_roles():
        frappe.throw("Not permitted", frappe.PermissionError)
    return run_feed(rebuild=bool(int(rebuild)))


@frappe.whitelist()
def sig_field_feed_post_one(session_key):
    """Pilot: post exactly one PENDING/COMPLETED session, whatever the feed mode."""
    if "System Manager" not in frappe.get_roles():
        frappe.throw("Not permitted", frappe.PermissionError)
    return post_session(session_key)


@frappe.whitelist()
def sig_field_post_historical(session_keys):
    """Post named pre-feed sessions that have no evidence anywhere in ERP, bypassing the
    COMPLETED/PENDING gate (see post_session's force param). Only ever call this with an
    explicit, owner-reviewed list - never a filter/query - since it is the one path that
    posts AUTO_CLOSED/OPEN sessions as real evidence.
    """
    if "System Manager" not in frappe.get_roles():
        frappe.throw("Not permitted", frappe.PermissionError)
    keys = frappe.parse_json(session_keys) if isinstance(session_keys, str) else session_keys
    results = {}
    for k in keys:
        try:
            results[k] = post_session(k, force=True)
        except Exception:
            frappe.db.rollback()
            results[k] = {"result": "error", "detail": frappe.get_traceback()[-300:]}
    return results


@frappe.whitelist()
def sig_field_backfill_historical(payload):
    """One-off import of pre-feed (2026-07-28..09-10) sessions computed by the legacy Excel
    pipeline (SIG Documentation - Task Checklist 2.02.xlsm, Field Sessions sheet); those visits
    already exist in ERP only as a thin site+timestamp ledger (SIG Field Visit 'EV1|...' records,
    source FieldOps_SyncAll), never as SIG Field Session rows, so the Site Visits PM page never
    showed them. Each row here is inserted as-is (already resolved client-side against Employee/
    SIG Site/SIG Field Reporter Map/the EV1 ledger) - no evidence event or new SIG Field Visit is
    created, so Site Cycle rollups are untouched. Idempotent: existing session_keys are skipped.
    """
    if "System Manager" not in frappe.get_roles():
        frappe.throw("Not permitted", frappe.PermissionError)
    rows = frappe.parse_json(payload) if isinstance(payload, str) else payload
    inserted = skipped = 0
    for r in rows:
        if frappe.db.exists("SIG Field Session", r["session_key"]):
            skipped += 1
            continue
        frappe.get_doc(dict(doctype="SIG Field Session", **r)).insert(ignore_permissions=True)
        inserted += 1
    frappe.db.commit()
    return {"inserted": inserted, "skipped": skipped}
