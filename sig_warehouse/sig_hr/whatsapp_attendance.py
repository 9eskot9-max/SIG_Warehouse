"""Existing WhatsApp attendance endpoint with shared inbound sender resolution."""

import frappe
from frappe.utils import get_datetime, now_datetime

from sig_warehouse.sig_warehouse.employee_phones import load_directory, phone_key


@frappe.whitelist(methods=["POST"])
def register_attendance(phone="", text="", time="", msg_id=""):
    from frappe.rate_limiter import rate_limit
    from frappe.utils.safe_exec import is_safe_exec_enabled

    script = frappe.db.get_value(
        "Server Script", {"api_method": "register_attendance", "script_type": "API", "disabled": 0},
        ["name", "enable_rate_limit", "rate_limit_count", "rate_limit_seconds"], as_dict=True,
    )
    if frappe.session.user == "Guest" or not script or not is_safe_exec_enabled():
        frappe.throw("WhatsApp attendance is unavailable to this session.", frappe.PermissionError)
    record = _register_attendance
    if script.enable_rate_limit:
        record = rate_limit(limit=script.rate_limit_count or 5,
                            seconds=script.rate_limit_seconds or 86400,
                            endpoint=f"server_script:{script.name}")(record)
    return record(phone, text, time, msg_id)


def _register_attendance(phone, text, time, msg_id):
    phone, text, time, msg_id = (str(value or "").strip() for value in (phone, text, time, msg_id))
    if not phone or not text:
        return {"result": "exception", "reason": "missing phone or text"}
    if not phone_key(phone):
        return {"result": "exception", "reason": "unparseable phone", "phone": phone}
    try:
        when = get_datetime(time) if time else now_datetime()
    except (ValueError, TypeError, OverflowError):
        return {"result": "exception", "reason": "unparseable time"}

    matches = load_directory().matches(phone, "attendance", when)
    if not matches:
        return {"result": "exception", "reason": "PHONE_NOT_IN_ERP", "phone": phone}
    if len(matches) > 1:
        return {"result": "exception", "reason": "MULTIPLE_EMPLOYEE_MATCH", "phone": phone,
                "matches": [row.name for row in matches]}
    employee = matches[0]

    status = text.lower()
    if status.startswith(("xvacation", "xleave", "xhr ")) or status == "xhr":
        return {"result": "special", "reason": "special request - not attendance", "employee": employee.name}
    if status == "in" or status.startswith("arrived"):
        log_type = "IN"
    elif status == "out" or status.startswith("left"):
        log_type = "OUT"
    else:
        return {"result": "exception", "reason": "UNKNOWN_STATUS_TEXT", "text": text, "employee": employee.name}

    if msg_id:
        existing = frappe.db.get_value("Employee Checkin", {"custom_source_id": msg_id},
                                       ["name", "employee"], as_dict=True)
        if existing:
            return {"result": "duplicate", "checkin": existing.name, "employee": existing.employee}

    # The legacy API is the attendance ingestion service. Retain its existing
    # insert path so the API caller does not receive general Checkin write access.
    checkin = frappe.get_doc({
        "doctype": "Employee Checkin", "employee": employee.name, "log_type": log_type,
        "time": when, "custom_source_id": msg_id or None, "source": "API",
    }).insert(ignore_permissions=True)
    return {"result": "created", "employee": employee.name, "employee_name": employee.employee_name,
            "log_type": log_type, "checkin": checkin.name, "time": time or when.strftime("%Y-%m-%d %H:%M:%S")}
