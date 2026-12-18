# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Amount invoiced of the expenses already carried by an invoice.

From 3.10.0 an expense on an invoice keeps the amount it was invoiced at. For the expenses an invoice
(draft or posted) carries before the update, that amount is the one stored until now: written here,
before the module loads, so that nothing recomputes them on the new base.
"""


def migrate(cr, version):
    cr.execute("ALTER TABLE hr_expense ADD COLUMN IF NOT EXISTS expense_scan_invoiced_amount numeric")
    cr.execute("""
        UPDATE hr_expense
           SET expense_scan_invoiced_amount = COALESCE(expense_scan_reinvoiced_amount, 0)
         WHERE expense_scan_invoice_id IS NOT NULL
    """)
