"""Supplier inbox server logic against a fake Frappe: line pairing, reviewer corrections, the draft's lines."""
import importlib
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]


class Row(dict):
    """A child row: attribute and dict access, like a Frappe child document."""
    __getattr__ = dict.get

    def __setattr__(self, key, value):
        self[key] = value

    def as_dict(self):
        return dict(self)


class Doc(Row):
    def set(self, key, value):
        self[key] = [Row(v) for v in value] if isinstance(value, list) else value


RECEIPT_ROWS = [Row(name="pri-1", parent="PR-1", item_code="CT-300", item_name="Cable tray 300mm", description="", qty=12, uom="Nos", rate=75.0),
                Row(name="pri-2", parent="PR-1", item_code="ANC-M12", item_name="Anchor bolt M12x100", description="", qty=120, uom="Nos", rate=2.9)]


@pytest.fixture
def api(monkeypatch):
    fake = types.ModuleType("frappe")
    fake._ = lambda value: value
    fake.whitelist = lambda **kwargs: (lambda fn: fn)
    fake.throw = lambda message, exc=None: (_ for _ in ()).throw((exc or ValueError)(message))
    fake.parse_json = json.loads
    fake.PermissionError = PermissionError
    fake.session = types.SimpleNamespace(user="acc@example.com")
    fake.conf = {}
    fake.get_roles = lambda: ["Accounts User"]
    fake.has_permission = lambda *a, **k: True
    fake.get_all = lambda doctype, **kw: RECEIPT_ROWS if doctype == "Purchase Receipt Item" else []
    fake.get_list = fake.get_all
    utils = types.ModuleType("frappe.utils")
    utils.add_days = lambda d, n: d
    utils.getdate = lambda d=None: d
    utils.now_datetime = lambda: "2026-12-03 12:00:00"
    utils.strip_html = lambda s: s
    fake.utils = utils
    prmod = types.ModuleType("erpnext.stock.doctype.purchase_receipt.purchase_receipt")
    prmod.get_invoiced_qty_map = lambda pr: {"pri-2": 0}
    prmod.get_returned_qty_map = lambda pr: {}
    modules = {"frappe": fake, "frappe.utils": utils, "erpnext": types.ModuleType("erpnext"),
               "erpnext.stock": types.ModuleType("s"), "erpnext.stock.doctype": types.ModuleType("d"),
               "erpnext.stock.doctype.purchase_receipt": types.ModuleType("p"), prmod.__name__: prmod}
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.syspath_prepend(str(ROOT))
    sys.modules.pop("sig_warehouse.sig_accounting.supplier_inbox", None)
    module = importlib.import_module("sig_warehouse.sig_accounting.supplier_inbox")
    monkeypatch.setattr(module, "_duplicates", lambda item: [])
    monkeypatch.setattr(module, "supplier_by_vat", lambda vat: "Example Trading" if vat else None)
    return module


def invoice(**kw):
    base = dict(name="WA-1", status="New", supplier="Example Trading", supplier_vat_number="300000000000003",
                invoice_number="INV-42", invoice_date="2026-11-20", total_amount=1401.85, vat_amount=182.85,
                receipts=[Row(purchase_receipt="PR-1")], purchase_order=None, pairing_manual=0,
                lines=[Row(description="Anchor bolt M12x100", qty=110, uom="pcs", rate=2.9, amount=None),
                       Row(description="Cable tray 300mm", qty=12, uom="pcs", rate=75, amount=900)])
    base.update(kw)
    return Doc(base)


def test_evaluate_pairs_lines_fills_amount_and_flags_shadow(api):
    doc = invoice()
    api.evaluate(doc)
    assert [(l.pr_detail, l.purchase_receipt, l.item_code) for l in doc.lines] == [("pri-2", "PR-1", "ANC-M12"), ("pri-1", "PR-1", "CT-300")]
    assert doc.lines[0].amount == 319.0  # derived from qty x rate
    assert doc.line_flags == "" and doc.shadow_auto == 1


def test_manual_pairing_is_kept_and_over_quantity_blocks(api):
    doc = invoice(pairing_manual=1)
    doc.lines[0].pr_detail = "pri-1"  # reviewer (wrongly) pairs bolts with the tray line: 110 > 12 left
    api.evaluate(doc)
    assert doc.lines[0].pr_detail == "pri-1" and doc.lines[1].pr_detail is None
    assert "over_qty" in doc.line_flags and doc.shadow_auto == 0


def test_reviewer_lines_replace_ocr_and_new_receipts_reset_pairing(api, monkeypatch):
    monkeypatch.setattr(api.frappe, "get_doc", lambda doctype, name: _receipt(), raising=False)
    doc = invoice()
    api._apply(doc, {"lines": [{"description": " Cable tray ", "qty": 12, "rate": 75, "amount": 900, "pr_detail": "pri-1"},
                               {"description": "", "amount": 0}], "manual": 1})
    assert len(doc.lines) == 1 and doc.lines[0].description == "Cable tray" and doc.pairing_manual == 1
    api._apply(doc, {"receipts": ["PR-1", "PR-2"]})
    assert doc.pairing_manual == 0 and doc.lines[0].pr_detail is None
    with pytest.raises(ValueError):
        api._apply(doc, {"lines": [{"description": "a", "amount": 1, "pr_detail": "pri-1"}, {"description": "b", "amount": 1, "pr_detail": "pri-1"}]})
    with pytest.raises(ValueError):
        api._apply(doc, {"lines": [{"description": "a", "qty": -1}]})


def _receipt():
    r = Doc(docstatus=1, supplier="Example Trading", status="To Bill")
    r["check_permission"] = lambda ptype: None
    return r


def test_draft_bills_only_paired_lines_at_invoice_price(api, monkeypatch):
    items = [Row(pr_detail="pri-1", qty=12, rate=70, discount_percentage=5, discount_amount=0),
             Row(pr_detail="pri-2", qty=120, rate=2.9, discount_percentage=0, discount_amount=0)]
    pi = Doc(items=items, grand_total=0, name="PINV-1")
    pi["insert"] = lambda: None
    mapper = types.SimpleNamespace(make_purchase_invoice=lambda pr, target_doc=None: pi)
    monkeypatch.setitem(sys.modules, "erpnext.stock.doctype.purchase_receipt.purchase_receipt", mapper)
    monkeypatch.setattr(api, "_attach", lambda pi, doc: None)
    doc = invoice()
    doc.lines = [Row(description="Cable tray", qty=12, rate=75, amount=900, pr_detail="pri-1")]
    out = api._make_draft(doc)
    assert [(i.pr_detail, i.qty, i.rate, i.discount_percentage) for i in out.get("items")] == [("pri-1", 12, 75, 0)]
    assert out.bill_no == "INV-42"
    doc.lines = [Row(description="Freight", qty=1, rate=300, amount=300, pr_detail=None)]
    with pytest.raises(ValueError):
        api._make_draft(doc)


def test_copy_media_keeps_whatsapp_pages_as_private_files(api, monkeypatch):
    archive = types.ModuleType("sig_warehouse.sig_warehouse.pc_archive")
    archive._allowed_source_url = lambda url: url.startswith("https://cdn.cdnydm.com/")

    def download(url):
        if url.endswith("gone.jpg"):
            raise ValueError("expired")
        return b"\xff\xd8\xff", "image/jpeg"
    archive._download_source = download
    monkeypatch.setitem(sys.modules, archive.__name__, archive)
    files, saved, logged = [], {}, []
    doc = Doc(name="WA-7", attachment=None, source_media_url="https://cdn.cdnydm.com/a.jpg",
              extra_pages="https://cdn.cdnydm.com/gone.jpg\n/private/files/x.pdf")

    class File(Row):
        def insert(self, ignore_permissions=False):
            self["file_url"] = "/private/files/" + self["file_name"]
            files.append(self)
    api.frappe.get_doc = lambda d, n=None: doc if n else File(d)
    api.frappe.log_error = lambda **kw: logged.append(kw)
    api.frappe.get_traceback = lambda: ""
    api.frappe.db = types.SimpleNamespace(set_value=lambda dt, name, values, update_modified=True: saved.update(values))
    api.copy_media("WA-7")
    assert [f["file_name"] for f in files] == ["WA-7-1.jpg"] and files[0]["attached_to_name"] == "WA-7" and files[0]["is_private"] == 1
    # The expired page keeps its link (logged), the ERP file is left as it is.
    assert saved == {"attachment": "/private/files/WA-7-1.jpg", "extra_pages": "https://cdn.cdnydm.com/gone.jpg\n/private/files/x.pdf"}
    assert len(logged) == 1
