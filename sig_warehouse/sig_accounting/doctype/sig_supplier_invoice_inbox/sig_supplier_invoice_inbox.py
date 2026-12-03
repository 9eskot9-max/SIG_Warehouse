import frappe
from frappe.model.document import Document

from sig_warehouse.sig_accounting import supplier_inbox


class SIGSupplierInvoiceInbox(Document):
    def before_insert(self):
        supplier_inbox.resolve_on_insert(self)

    def validate(self):
        # Status follows the documents: a form edit cannot claim a draft that does not exist.
        if self.status in ("Draft Created", "Submitted") and not self.purchase_invoice:
            frappe.throw("A Purchase Invoice is required for " + self.status + ".")
        supplier_inbox.evaluate(self)

    def after_insert(self):
        supplier_inbox.resurface_waiting(self)
        supplier_inbox.keep_media(self)
