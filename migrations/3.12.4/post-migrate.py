# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Record which receipt taxes already stored are the ones of the rate."""
from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {'active_test': False})
    for expense in env['hr.expense'].search([('scan_tax_amount', '!=', 0)]):
        # A scanned expense of free amount may hold the tax of its receipt, equal to the rate's:
        # left as its own.
        if (expense.scan_state == 'none' or expense.product_has_cost) \
                and expense._expense_scan_tax_follows_rate():
            expense.expense_scan_auto_tax = expense.scan_tax_amount
