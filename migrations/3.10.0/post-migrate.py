# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Re-invoiced amount of the expenses on the new base: the amount paid, VAT included.

The setting "Re-invoicing base" starts at "Amount paid, VAT included" for every company. The expenses
not yet on an invoice are recomputed on it. An expense carried by an invoice (draft or posted) is left
untouched: it keeps the amount it was invoiced at (see pre-migrate), as the draft may have been matched
by hand. The change it would have had is only written to the log.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    env = api.Environment(cr, SUPERUSER_ID, {})
    expenses = env['hr.expense'].with_context(active_test=False).search([('reinvoice_mode', '=', 'project')])
    if 'sale.order' not in env:
        # Updating this module alone, Sales is not in the registry yet: the amount of a trip then needs the
        # order, which is not loaded. A trip does not change with this migration (flat rate, or the price
        # of the order), so it is left as it is.
        expenses = expenses.filtered(lambda e: not e._expense_scan_is_distance())
    free = expenses.filtered(lambda e: not e.expense_scan_invoice_id)
    for expense in expenses - free:
        before = expense.expense_scan_reinvoiced_amount
        after = expense._expense_scan_reinvoice_base()
        if expense.company_currency_id.compare_amounts(before, after):
            invoice = expense.expense_scan_invoice_id
            _logger.info(
                "expense_scan 3.10.0: expense %s (%s) kept at %s instead of %s, carried by invoice %s (%s)",
                expense.id, expense.date, before, after, invoice.name or invoice.id, invoice.state)
    free.modified(['reinvoice_mode'])
    free.flush_recordset(['expense_scan_reinvoiced_amount'])
