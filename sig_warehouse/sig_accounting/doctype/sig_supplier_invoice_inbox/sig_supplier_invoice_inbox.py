import frappe
from frappe.model.document import Document

from sig_warehouse.sig_accounting import supplier_inbox


class SIGSupplierInvoiceInbox(Document):
    def before_insert(self):
        supplier_inbox.resolve_on_insert(self)

    def after_insert(self):
        supplier_inbox.auto_draft_on_insert(self)

    def validate(self):
        # Status follows the documents: a form edit cannot claim a draft that does not exist.
        if self.status == "Draft Created" and not self.purchase_invoice:
            frappe.throw("A Purchase Invoice is required for Draft Created.")
