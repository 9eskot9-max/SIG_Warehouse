"""Field visit sessions from WhatsApp group messages (design: docs/field_visit_feed_design.md).

Pure Python, no frappe import: classifier + session assembler + Inbox fetch, so it
is unit-testable and the same code drives the read-only preview (gate F0), the
shadow run (F1) and the scheduler (F2). Rules follow the RV80 FieldOps design
(session-pipeline-design.md sections 4.4, 8, 10): deterministic pairing, no
guessing, 6 h inactivity grace, 24 h hard cap, every fallback recorded.
"""
import csv
import io
import json
import re
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from sig_warehouse.sig_warehouse.employee_phones import phone_key

SHEET_ID = "1wgxHyL5IFxaCIgaS0TBelzGQVXuvgrFnHibIpc3IoFo"
GRACE_HOURS = 6
CAP_HOURS = 24
DUP_START_MIN = 10          # same reporter + same site Start within this is a duplicate
DUP_END_MIN = 10            # repeated End for the session that just closed
MAX_TEXT = 80               # a Start/End command is short; longer text is conversation

# group conversation id -> project stream (the three Sync_Index streams)
STREAM_BY_GROUP = {
    "120363147758691305@g.us": "ti5g",      # SIG_5G_Collocation
    "966550946813-1635410699@g.us": "ticpx",  # Capex-DG/DC/HVAC Update
    "120363025557580310@g.us": "ticpx2",    # Live load transfer/SIG — Capex2
    "120363027593567578@g.us": "tiinc",     # Incident Recovery
}
ACTIVITIES = {"SURVEY", "INSTALL", "HANDOVER", "WARRANTY", "DISMANTLE", "SNAG"}
ACTIVITY_ALIAS = {"HO": "HANDOVER", "INSTALLATION": "INSTALL", "IMPLEMENT": "INSTALL"}

# Accept mixed alphanumeric site IDs such as Z8D011 as well as the legacy
# letter-prefix IDs and numeric-hyphen IDs. The site master lookup below decides
# whether a captured candidate is linked; syntax alone must not discard a visit.
_SITE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9]{4,12}|\d{3}-\d{2}-\d{3})(?![A-Za-z0-9])")
_SITE_TOKEN = re.compile(r"(?<![A-Za-z0-9])([A-Za-z0-9-]{3,32})(?![A-Za-z0-9])")
_CMD = re.compile(r"(?<![A-Za-z])(start|end)(?![A-Za-z])", re.I)
# "ZNJ 499 Start": a code typed with a space; joined only when the joined code is a registered site.
_SPLIT_SITE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,5})[ \t]+(\d{2,5})(?![A-Za-z0-9])")


def near_code(a, b):
    """True when two site codes differ by one substituted character or one adjacent swap."""
    a, b = (a or "").upper(), (b or "").upper()
    if not a or not b or a == b or len(a) != len(b):
        return False
    diff = [i for i in range(len(a)) if a[i] != b[i]]
    return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                              and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])


def fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_ts(s):
    return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")


def _site_lookup(known_sites):
    if isinstance(known_sites, dict):
        return known_sites
    return {str(x).upper(): str(x) for x in (known_sites or [])}


# ---------------------------------------------------------------- classify
def classify_text(text, known_sites=None):
    """-> (kind, site, activity_raw, activity_code); kind is START | END | OTHER."""
    t = (text or "").strip()
    if not t or len(t) > MAX_TEXT:
        return "OTHER", None, None, None
    m = _CMD.search(t)
    if not m:
        return "OTHER", None, None, None
    kind = m.group(1).upper()
    rest = t[:m.start()] + " " + t[m.end():]
    site = None
    # Prefer exact IDs from ERP's Site master, including IDs whose characters
    # don't fit a generic code pattern.
    lookup = _site_lookup(known_sites)
    for sm in _SITE_TOKEN.finditer(rest):
        registered = lookup.get(sm.group(1).upper())
        if registered:
            site = registered
            break
    if site is None:
        for sm in _SPLIT_SITE.finditer(rest):
            registered = lookup.get((sm.group(1) + sm.group(2)).upper())
            if registered:
                site = registered
                break
    if site is None:
        for sm in _SITE.finditer(rest):
            candidate = sm.group(1).upper()
            # Site IDs are alphanumeric identifiers, not ordinary words or dates.
            # Keep numeric-hyphen IDs supported by the older grammar.
            if re.fullmatch(r"\d{3}-\d{2}-\d{3}", candidate) or (
                    any(c.isalpha() for c in candidate) and any(c.isdigit() for c in candidate)):
                site = candidate
                break
    if site is None and len(re.findall(r"\w+", t)) > 3 and m.start() > 0:
        return "OTHER", None, None, None      # "Please start the activity" is conversation, not a command
    act_raw = act_code = None
    if kind == "START":
        after = t[m.end():]
        if ";" in after:
            act_raw = after.split(";", 1)[1].strip(" .!‏")
            key = act_raw.upper()
            key = ACTIVITY_ALIAS.get(key, key)
            act_code = key if key in ACTIVITIES else "UNRESOLVED"
        else:
            act_code = "UNSPECIFIED"
    return kind, site, act_raw, act_code


def parse_row(row, known_sites=None):
    """Inbox row (ReceivedAt, Payload, MsgId, Conversation, MsgType) -> message dict or None."""
    received, payload, msgid, conv, mtype = row
    stream = STREAM_BY_GROUP.get(conv)
    if not stream or mtype not in ("text", "image"):
        return None
    try:
        p = json.loads(payload)
        m = p.get("message") or {}
        user = p.get("user") or {}
    except (ValueError, AttributeError):
        return None
    text = (m.get("text") or m.get("caption") or "") if mtype == "text" else ""
    kind, site, act_raw, act_code = classify_text(text, known_sites) if mtype == "text" else ("MEDIA", None, None, None)
    sender_id = str(user.get("id") or "")
    phone = str(user.get("phone") or phone_key(sender_id) or sender_id)
    return {
        "msg_key": msgid, "at": parse_ts(received), "stream": stream, "group": conv,
        "reporter": phone, "reporter_name": user.get("name") or phone, "kind": kind,
        "site": site, "activity_raw": act_raw, "activity_code": act_code, "text": text,
    }


# ---------------------------------------------------------------- assemble
def assemble(messages, now, known_sites=None, reparse_from=None, resolve_reporter=None):
    """Messages -> (sessions, exceptions). Sessions: COMPLETED / AUTO_CLOSED / OPEN."""
    sessions, exceptions = [], []
    open_by_stream = {}       # stream -> list of open sessions
    last_closed = {}          # (stream, reporter, site) -> session
    seen = set()
    site_lookup = _site_lookup(known_sites)
    reparse_cutoff = parse_ts(reparse_from) if isinstance(reparse_from, str) else reparse_from

    def identity(msg):
        sender = msg["reporter"]
        employee = resolve_reporter(sender, msg["at"]) if resolve_reporter else None
        if employee:
            return ("employee", employee)
        return ("sender", phone_key(sender) or sender or msg["msg_key"])

    # Re-parse stored raw text in the rolling window when the earlier feed
    # failed to capture a site key.
    prepared = []
    for msg in messages:
        if (reparse_cutoff and msg.get("at") >= reparse_cutoff and
                msg.get("kind") in ("START", "END") and not msg.get("site") and msg.get("text")):
            kind, site, _, _ = classify_text(msg["text"], site_lookup)
            if kind == msg["kind"] and site:
                msg = dict(msg)
                msg["site"] = site
        prepared.append(dict(msg, reporter_identity=identity(msg)))

    def new_exc(msg, code, note=""):
        exceptions.append({"code": code, "msg_key": msg["msg_key"], "at": fmt(msg["at"]), "stream": msg["stream"], "site": msg["site"],
                           "reporter": msg["reporter_name"], "text": msg["text"], "note": note})

    def close(s, at, status, diag=None):
        s["end_at"], s["status"] = at, status
        s["hours"] = round((at - s["start_at"]).total_seconds() / 3600.0, 2)
        if diag:
            s["diagnostics"].append(diag)
        open_by_stream[s["stream"]].remove(s)
        last_closed[(s["stream"], s["reporter_identity"], s["site"])] = s

    def expire(stream, at):
        for s in list(open_by_stream.get(stream, [])):
            if at - s["start_at"] > timedelta(hours=CAP_HOURS):
                close(s, s["start_at"] + timedelta(hours=CAP_HOURS), "AUTO_CLOSED", "HARD_CAP_24H")
            elif at - s["last_activity"] > timedelta(hours=GRACE_HOURS):
                close(s, s["last_activity"], "AUTO_CLOSED", "START_WITHOUT_END")

    for msg in sorted(prepared, key=lambda m: (m["at"], m["msg_key"])):
        if msg["msg_key"] in seen:
            continue
        seen.add(msg["msg_key"])
        st = msg["stream"]
        opens = open_by_stream.setdefault(st, [])
        expire(st, msg["at"])

        for s in opens:                      # activity keeps a session alive; media counts as photos
            if s["reporter_identity"] == msg["reporter_identity"]:
                s["last_activity"] = msg["at"]
                if msg["kind"] == "MEDIA":
                    s["photos"] += 1

        if msg["kind"] == "START":
            dup = next((s for s in opens if s["reporter_identity"] == msg["reporter_identity"] and s["site"] == msg["site"]
                        and msg["at"] - s["start_at"] <= timedelta(minutes=DUP_START_MIN)), None)
            if dup:
                if dup["reporter"] != msg["reporter"] and msg["reporter_identity"][0] == "employee":
                    new_exc(msg, "DUPLICATE_START_OTHER_PHONE", "same Employee already started this visit")
                continue
            for s in [x for x in opens if x["reporter_identity"] == msg["reporter_identity"]]:
                close(s, msg["at"], "AUTO_CLOSED", "START_WHILE_REPORTER_OPEN")
            s = {"session_key": "%s|%s|%s|%s" % (msg["stream"], msg["group"], msg["msg_key"], msg["site"]),
                 "stream": st, "group": msg["group"], "site": msg["site"], "reporter": msg["reporter"],
                 "reporter_name": msg["reporter_name"], "reporter_identity": msg["reporter_identity"],
                 "start_at": msg["at"], "end_at": None,
                 "last_activity": msg["at"], "activity_code": msg["activity_code"],
                 "activity_raw": msg["activity_raw"], "photos": 0, "status": "OPEN", "hours": None,
                 "diagnostics": [], "start_msg": msg["msg_key"], "end_msg": None}
            if msg["activity_code"] == "UNRESOLVED":
                s["diagnostics"].append("UNKNOWN_ACTIVITY")
            opens.append(s)
            sessions.append(s)
        elif msg["kind"] == "END":
            target, diag = None, None
            if msg["site"]:
                same = [s for s in opens if s["site"] == msg["site"]]
                mine = [s for s in same if s["reporter_identity"] == msg["reporter_identity"]]
                if len(mine) == 1:
                    target = mine[0]
                elif len(mine) > 1:
                    new_exc(msg, "AMBIGUOUS_END_TARGET", "several open sessions at this site for this reporter")
                    continue
                elif not same:
                    # If Start lacked a parseable site, a single site-less open
                    # session from this reporter can safely inherit the End's code.
                    unresolved = [s for s in opens if s["reporter_identity"] == msg["reporter_identity"] and not s["site"]]
                    near = [s for s in opens if s["reporter_identity"] == msg["reporter_identity"] and near_code(s["site"], msg["site"])]
                    if len(unresolved) == 1:
                        target = unresolved[0]
                        target["site"] = msg["site"]
                    elif len(near) == 1:
                        # One-character typo between this reporter's Start and End. Keep the
                        # registered code; when both or neither are registered keep the Start's.
                        target = near[0]
                        if msg["site"].upper() in site_lookup and target["site"].upper() not in site_lookup:
                            target["diagnostics"].append("SITE_TYPED:" + target["site"])
                            target["site"] = site_lookup[msg["site"].upper()]
                            diag = "END_SITE_CORRECTED"
                        else:
                            diag = "END_SITE_MISMATCH:" + msg["site"]
                elif len(same) == 1 and not mine:
                    target, diag = same[0], "END_REPORTER_DIFFERENT"
                elif len(same) > 1:
                    new_exc(msg, "AMBIGUOUS_END_TARGET", "several open sessions at this site")
                    continue
            else:
                mine = [s for s in opens if s["reporter_identity"] == msg["reporter_identity"]]
                if len(mine) == 1:
                    target = mine[0]
                elif len(mine) > 1:
                    new_exc(msg, "AMBIGUOUS_END_TARGET", "bare End, reporter has several open sessions")
                    continue
                elif len(opens) == 1:
                    target, diag = opens[0], "BARE_END_PROJECT_FALLBACK"
                elif len(opens) > 1:
                    new_exc(msg, "AMBIGUOUS_END_TARGET", "bare End, several open sessions in the stream")
                    continue
            if target is None:
                lc = last_closed.get((st, msg["reporter_identity"], msg["site"]))
                if lc and lc["end_at"] and msg["at"] - lc["end_at"] <= timedelta(minutes=DUP_END_MIN):
                    continue                      # repeated End for the session that just closed
                if (lc and msg["site"] and lc["status"] == "AUTO_CLOSED" and "START_WITHOUT_END" in lc["diagnostics"]
                        and msg["at"] - lc["start_at"] <= timedelta(hours=CAP_HOURS)):
                    # A full field day is longer than the inactivity grace: the End still
                    # belongs to that session while it is inside the 24 h cap.
                    lc["end_at"], lc["status"], lc["end_msg"] = msg["at"], "COMPLETED", msg["msg_key"]
                    lc["hours"] = round((msg["at"] - lc["start_at"]).total_seconds() / 3600.0, 2)
                    lc["diagnostics"] = [d for d in lc["diagnostics"] if d != "START_WITHOUT_END"] + ["LATE_END"]
                    continue
                new_exc(msg, "END_WITHOUT_START", "no open session to close")
                continue
            if msg["at"] - target["start_at"] > timedelta(hours=CAP_HOURS):
                close(target, target["start_at"] + timedelta(hours=CAP_HOURS), "AUTO_CLOSED", "HARD_CAP_24H")
            else:
                target["end_msg"] = msg["msg_key"]
                close(target, msg["at"], "COMPLETED", diag)

    for st in list(open_by_stream):
        expire(st, now)
    for s in sessions:
        if not s["site"] or (known_sites is not None and s["site"] not in known_sites):
            if "UNRESOLVED_SITE" not in s["diagnostics"]:
                s["diagnostics"].append("UNRESOLVED_SITE")
    return sessions, exceptions


# ---------------------------------------------------------------- fetch
def _gviz(query, timeout=90):
    url = ("https://docs.google.com/spreadsheets/d/%s/gviz/tq?" % SHEET_ID) + urllib.parse.urlencode(
        {"tqx": "out:csv", "sheet": "Inbox", "tq": query})
    raw = urllib.request.urlopen(url, timeout=timeout).read().decode("utf-8")
    if raw.startswith("{"):
        raise RuntimeError("gviz error: " + raw[:300])
    return list(csv.reader(io.StringIO(raw)))[1:]


def first_row_at_or_after(since):
    """Row ordinal (0-based) of the first Inbox row received at/after ``since`` (append-only sheet)."""
    col = _gviz("select A")
    for i, r in enumerate(col):
        if r and r[0] >= since:
            return i
    return len(col)


def fetch_rows(cursor, chunk=400):
    """Yield (ordinal, row) for Inbox rows after ``cursor``; row = (ReceivedAt, Payload, MsgId, Conversation, MsgType)."""
    n = cursor
    while True:
        rows = _gviz("select A,C,D,E,F limit %d offset %d" % (chunk, n))
        if not rows:
            return
        for r in rows:
            n += 1
            if len(r) >= 5:
                yield n, (r[0], r[1], r[2], r[3], r[4])
        if len(rows) < chunk:
            return
