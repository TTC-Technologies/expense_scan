# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""The base of an entry is split only when the receipt tax asks for it."""
import unittest

from odoo import Command
from odoo.tests import common, tagged

from .tax_setup import ensure_fiscal_country


@tagged('post_install', '-at_install')
class TestSplitOnlyWhenNeeded(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.env.company.chart_template:
            raise unittest.SkipTest("no chart of accounts")
        ensure_fiscal_country(cls.env)
        account = cls.env['account.account'].create({
            'name': "Deductible VAT (rounding test)", 'code': 'TESTRND445', 'account_type': 'asset_current'})
        lines = [Command.create({'repartition_type': 'base'}),
                 Command.create({'repartition_type': 'tax', 'account_id': account.id})]
        cls.taxes = {rate: cls.env['account.tax'].create({
            'name': "Rounding VAT %s %%" % rate, 'amount': rate, 'amount_type': 'percent',
            'type_tax_use': 'purchase', 'company_id': cls.env.company.id,
            'invoice_repartition_line_ids': lines, 'refund_repartition_line_ids': lines,
        }) for rate in (10.0, 20.0)}
        cls.employee = cls.env['hr.employee'].create({'name': "Lou Arrondi"})
        cls.product = cls.env['product.product'].create({
            'name': "Repas arrondi", 'type': 'service', 'can_be_expensed': True, 'standard_price': 0.0,
            'supplier_taxes_id': [Command.clear()]})

    def post(self, *receipts, rounding='round_globally'):
        """One entry for the ``(total, rate, receipt tax)`` given."""
        self.env.company.tax_calculation_rounding_method = rounding
        expenses = self.env['hr.expense']
        for total, rate, tax in receipts:
            expense = self.env['hr.expense'].create({
                'name': "Repas", 'employee_id': self.employee.id, 'product_id': self.product.id,
                'total_amount_currency': total, 'tax_ids': [Command.set(self.taxes[rate].ids)]})
            expense.scan_tax_amount = tax
            expenses |= expense
        expenses.action_submit()
        expenses._do_approve()
        expenses._expense_scan_post_entries()
        return expenses.account_move_id

    def assertEntry(self, entry, bases, tax):
        self.assertEqual(sorted(round(l.balance, 2) for l in entry.line_ids if l.display_type == 'product'),
                         sorted(bases))
        self.assertAlmostEqual(sum(entry.line_ids.filtered('tax_line_id').mapped('balance')), tax, 2)

    def test_the_tax_of_the_rate_leaves_the_base_whole(self):
        for total, rate, tax, base in ((95.0, 10.0, 8.64, 86.36), (100.0, 20.0, 16.67, 83.33),
                                       (47.90, 20.0, 7.98, 39.92)):
            for rounding in ('round_globally', 'round_per_line'):
                with self.subTest(total=total, rounding=rounding):
                    self.assertEntry(self.post((total, rate, tax), rounding=rounding), [base], tax)

    def test_another_tax_still_splits_the_base(self):
        self.assertEntry(self.post((95.0, 10.0, 8.00)), [80.0, 7.0], 8.0)

    def test_each_receipt_keeps_its_tax_when_the_tax_is_rounded_on_the_entry(self):
        # Both bases whole would give 17.27: one stays split.
        receipts = [(95.0, 10.0, 8.64)] * 2
        self.assertEntry(self.post(*receipts), [86.36, 86.40, -0.04], 17.28)
        self.assertEntry(self.post(*receipts, rounding='round_per_line'), [86.36, 86.36], 17.28)

    def test_two_rates_in_one_entry(self):
        self.assertEntry(self.post((95.0, 10.0, 8.64), (100.0, 20.0, 16.67)), [86.36, 83.33], 25.31)
