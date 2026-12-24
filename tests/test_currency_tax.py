# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Receipt tax of an expense in a foreign currency, and receipt tax set to 0."""
from odoo import Command
from odoo.tests import Form, common, tagged

from .tax_setup import ensure_fiscal_country


@tagged('post_install', '-at_install')
class TestCurrencyReceiptTax(common.TransactionCase):
    """117.00 of the foreign currency is worth 100.00 of the company's."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_fiscal_country(cls.env)
        company = cls.env.company
        cls.foreign = cls.env.ref('base.CHF' if company.currency_id.name != 'CHF' else 'base.SEK')
        cls.foreign.active = True
        cls.env['res.currency.rate'].search(
            [('currency_id', 'in', (cls.foreign | company.currency_id).ids)]).unlink()
        cls.env['res.currency.rate'].create(
            {'currency_id': cls.foreign.id, 'name': '2020-01-01', 'rate': 1.17, 'company_id': company.id})
        cls.env.user.group_ids |= cls.env.ref('base.group_multi_currency')
        vat_account = cls.env['account.account'].create(
            {'name': "Deductible VAT (currency)", 'code': 'TESTVATFX', 'account_type': 'asset_current'})
        lines = [Command.create({'repartition_type': 'base'}),
                 Command.create({'repartition_type': 'tax', 'account_id': vat_account.id})]
        cls.tax20, cls.tax10 = (cls.env['account.tax'].create({
            'name': "Devise %s" % rate, 'amount': rate, 'type_tax_use': 'purchase',
            'invoice_repartition_line_ids': lines, 'refund_repartition_line_ids': lines,
        }) for rate in (20.0, 10.0))
        cls.meal, cls.train = (cls.env['product.product'].create({
            'name': name, 'can_be_expensed': True, 'standard_price': 0.0,
            'supplier_taxes_id': [Command.set(tax.ids)],
        }) for name, tax in (("Repas devise", cls.tax20), ("Train devise", cls.tax10)))
        cls.employee = cls.env['hr.employee'].create({'name': "Noa Devise"})
        if not cls.employee.work_contact_id:
            cls.employee.work_contact_id = cls.env['res.partner'].create({'name': "Noa Devise"})

    def new_expense(self, **vals):
        return self.env['hr.expense'].create(dict({
            'name': "Devise", 'employee_id': self.employee.id, 'product_id': self.meal.id,
            'currency_id': self.foreign.id, 'total_amount_currency': 117.0, 'reinvoice_mode': 'none'}, **vals))

    def new_form(self, tax=None):
        form = Form(self.env['hr.expense'])
        form.employee_id = self.employee
        form.name = "Devise"
        form.product_id = self.meal
        form.currency_id = self.foreign
        form.total_amount_currency = 117.0
        if tax is not None:
            form.scan_tax_amount = tax
        return form

    def check(self, expense, tax, total=100.0):
        self.env.flush_all()
        self.env.invalidate_all()
        self.assertAlmostEqual(expense.total_amount, total)
        self.assertAlmostEqual(expense.tax_amount, tax)
        self.assertAlmostEqual(expense.untaxed_amount, total - tax)

    def post(self, expense):
        if not self.env.company.chart_template:
            self.skipTest("no chart of accounts")
        expense.action_submit()
        expense._do_approve()
        if expense.payment_mode == 'company_account':
            expense.action_post()
        else:
            expense._post_without_wizard()
        return expense.account_move_id

    def check_entry(self, move, tax, total=100.0):
        tax_lines = move.line_ids.filtered('tax_line_id')
        self.assertAlmostEqual(sum(tax_lines.mapped('balance')), tax)
        base = move.line_ids.filtered(
            lambda line: line.account_id.account_type not in ('liability_payable', 'liability_current')
            and not line.tax_line_id and line.balance > 0)
        self.assertAlmostEqual(sum(base.mapped('balance')), total - tax)

    def test_receipt_tax_at_the_creation_and_after_a_change(self):
        for expense in (self.new_expense(scan_tax_amount=9.0), self.new_form(9.0).save(),
                        self.new_expense(scan_tax_amount=9.0, total_amount=100.0)):
            self.check(expense, 7.69)
            expense.name = "Renamed"
            self.check(expense, 7.69)

    def test_tax_filled_from_the_rate(self):
        expense = self.new_form().save()
        self.assertAlmostEqual(expense.scan_tax_amount, 19.5)
        self.check(expense, 16.67)
        expense.name = "Renamed"
        self.check(expense, 16.67)

    def test_rate_typed_by_hand(self):
        expense = self.new_expense(scan_tax_amount=9.0)
        expense.total_amount = 90.0
        self.check(expense, 6.92, total=90.0)
        form = Form(expense)
        form.total_amount = 110.0
        self.check(form.save(), 8.46, total=110.0)

    def test_posted_paid_by_the_employee(self):
        expense = self.new_form(9.0).save()
        self.check_entry(self.post(expense), 7.69)
        self.check(expense, 7.69)
        line = self.env['expense.scan.sheet']._lines(expense)[0]
        self.assertAlmostEqual(line['total_tva'], 7.69)
        self.assertAlmostEqual(line['total_ht'], 92.31)

    def test_posted_paid_by_the_company(self):
        expense = self.new_form().save()
        expense.payment_mode = 'company_account'
        self.check_entry(self.post(expense), 16.67)
        self.check(expense, 16.67)

    def test_wrong_tax_saved_earlier_is_corrected_when_posted(self):
        expense = self.new_expense(scan_tax_amount=9.0)
        self.env.flush_all()
        self.env.cr.execute("UPDATE hr_expense SET tax_amount = 10.53, untaxed_amount = 89.47 WHERE id = %s",
                            [expense.id])
        self.env.invalidate_all()
        self.check_entry(self.post(expense), 7.69)
        self.check(expense, 7.69)

    def test_reinvoiced_without_the_recovered_tax(self):
        self.env.company.expense_scan_reinvoice_base = 'cost'
        expense = self.new_form(9.0).save()
        expense.reinvoice_mode = 'project'
        self.assertAlmostEqual(expense._expense_scan_charged(), 92.31)

    def test_tax_set_to_zero_on_screen_means_no_tax(self):
        form = Form(self.env['hr.expense'])
        form.employee_id = self.employee
        form.name = "Sans TVA"
        form.product_id = self.train
        form.total_amount_currency = 110.0
        self.assertAlmostEqual(form.scan_tax_amount, 10.0)
        form.scan_tax_amount = 0.0
        self.assertFalse(form.tax_ids[:])
        expense = form.save()
        self.check(expense, 0.0, total=110.0)
        self.assertFalse(expense.tax_ids)
        expense.name = "Renamed"
        self.check(expense, 0.0, total=110.0)
        move = self.post(expense)
        self.assertFalse(move.line_ids.filtered('tax_line_id'))

    def test_zero_written_by_code_keeps_the_rate(self):
        expense = self.new_expense(currency_id=self.env.company.currency_id.id, product_id=self.train.id,
                                   total_amount_currency=110.0, scan_tax_amount=0.0)
        self.assertEqual(expense.tax_ids, self.tax10)
        self.check(expense, 10.0, total=110.0)
