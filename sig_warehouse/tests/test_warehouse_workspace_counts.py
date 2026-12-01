"""Warehouse workbench counts: values come from the permission-checked sources; a denied source is left out."""
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace


class PermissionError(Exception):
    pass


def _load(queue=None, missing=None, deny=()):
    frappe = ModuleType("frappe")
    frappe.whitelist = lambda: lambda function: function
    frappe.PermissionError = PermissionError
    frappe.clear_messages = lambda: None
    calls = []

    def get_list(doctype, filters=None, pluck=None, limit_page_length=None):
        calls.append((doctype, filters))
        if doctype in deny:
            raise PermissionError(doctype)
        return ["a", "b"] if doctype == "Stock Entry" else ["x"]

    frappe.get_list = get_list
    sys.modules["frappe"] = frappe

    def get_queue():
        if "queue" in deny:
            raise PermissionError("queue")
        return queue

    pkg = ModuleType("sig_warehouse.sig_warehouse")
    pkg.dispatch_queue = SimpleNamespace(get_queue=get_queue)
    pkg.warehouse_intake = SimpleNamespace(list_purchase_receipts_missing_rates=lambda limit: missing)
    sys.modules["sig_warehouse"] = ModuleType("sig_warehouse")
    sys.modules["sig_warehouse.sig_warehouse"] = pkg
    source = Path(__file__).resolve().parents[1] / "sig_warehouse" / "warehouse_workspace.py"
    spec = importlib.util.spec_from_file_location("warehouse_workspace_under_test", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, calls


def test_counts_come_from_sources():
    queue = {"summary": {"PENDING": 389, "red": 166, "PARTIAL": 29, "return_pending": 3}}
    module, calls = _load(queue=queue, missing=[1, 2, 3])
    counts = {row["title"]: row["count"] for row in module.waiting_counts()}
    assert counts == {"Requests not issued": 389, "Short of stock": 166, "Partly issued": 29, "Returns to declare": 3,
                      "Receipts missing prices": 3, "Draft stock entries": 2, "New intakes": 1}
    assert ("SIG Warehouse Intake", {"status": "New"}) in calls


def test_denied_source_is_left_out_not_fatal():
    module, _ = _load(queue=None, missing=[], deny=("queue", "Stock Entry"))
    titles = [row["title"] for row in module.waiting_counts()]
    assert titles == ["Receipts missing prices", "New intakes"]
