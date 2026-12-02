"""One definition of "a closed cycle", shared by every app-owned closer.

Closed means terminal=1 AND lifecycle Closed AND stage 5 AND an outcome. Writing only some of these is how
cycles ended up closed on one screen and open on another.
"""


def close_fields(now, user, outcome):
    """Field values that close a cycle with the given outcome (Completed, Cancelled or Invalid)."""
    return {"terminal": 1, "sig_lifecycle": "Closed", "sig_close_outcome": outcome,
            "closed_on": str(now)[:10], "closed_by": user, "stage": "5 - Closed",
            "stage_anchor_at": None, "stage_due_on": None, "is_delayed": 0,
            "last_event_at": now, "last_event_code": "SITE_CLOSED"}


def reopen_fields(stage):
    """Field values that reopen a cycle closed in error (an invoice that was cancelled)."""
    return {"terminal": 0, "sig_lifecycle": "Open", "sig_close_outcome": "", "closed_on": None,
            "closed_by": "", "stage": stage}
