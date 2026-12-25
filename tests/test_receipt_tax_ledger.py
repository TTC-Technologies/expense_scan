# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""What is booked is what is shown: screen, tax of the expense and tax of the journal entry."""
from unittest.mock import patch

from lxml import etree
from odoo import Command
from odoo.exceptions import UserError
from odoo.tests import Form, common, tagged

from ..ocr import parser
from .tax_setup import ensure_fiscal_country
from .test_parser import words_from_text


@tagged('post_install', '-at_install')
class TestReceiptTaxLedger(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_fiscal_country(cls.env)
        company = cls.env.company
        company.expense_scan_apply_tax = True
        cls.foreign = cls.env.ref('base.CHF' if company.currency_id.name != 'CHF' else 'base.SEK')
        cls.foreign.active = True
        cls.env['res.currency.rate'].search(
            [('currency_id', 'in', (cls.foreign | company.currency_id).ids)]).unlink()
        cls.env['res.currency.rate'].create(
            {'currency_id': cls.foreign.id, 'name': '2020-01-01', 'rate': 1.17, 'company_id': company.id})
        cls.env.user.group_ids |= cls.env.ref('base.group_multi_currency')
        account = cls.env['account.account'].create(
            {'name': "Deductible VAT (ledger)", 'code': 'TESTVATLG', 'account_type': 'asset_current'})
        lines = [Command.create({'repartition_type': 'base'}),
                 Command.create({'repartition_type': 'tax', 'account_id': account.id})]

        def tax(name, amount, **vals):
            return cls.env['account.tax'].create(dict({
                'name': "Ledger %s" % name, 'amount': amount, 'type_tax_use': 'purchase',
                'invoice_repartition_line_ids': lines, 'refund_repartition_line_ids': lines,
            }, **vals))

        ten, twenty, zero = tax('10', 10.0), tax('20', 20.0), tax('0', 0.0)
        fixed = tax('fixed', 5.0, amount_type='fixed')
        child = tax('child', 10.0, type_tax_use='none')
        group = cls.env['account.tax'].create({
            'name': "Ledger group", 'amount_type': 'group', 'type_tax_use': 'purchase',
            'children_tax_ids': [Command.set(child.ids)]})
        cls.taxes = {'one': twenty, 'two': ten + twenty, 'zero': zero, 'fixed': fixed,
                     'group': group, 'fixed_percent': fixed + ten, 'none': cls.env['account.tax']}
        cls.products = {key: cls.env['product.product'].create({
            'name': "Ledger %s" % key, 'can_be_expensed': True, 'standard_price': 0.0,
            'supplier_taxes_id': [Command.set(taxes.ids)],
        }) for key, taxes in cls.taxes.items()}
        cls.employee = cls.env['hr.employee'].create({'name': "Alix Ledger"})
        if not cls.employee.work_contact_id:
            cls.employee.work_contact_id = cls.env['res.partner'].create({'name': "Alix Ledger"})

    def new_expense(self, kind, total, mode, currency):
        return self.env['hr.expense'].create({
            'name': "Ledger %s %s" % (kind, total), 'employee_id': self.employee.id,
            'product_id': self.products[kind].id, 'currency_id': currency.id,
            'total_amount_currency': total, 'reinvoice_mode': 'none', 'payment_mode': mode,
            'tax_ids': [Command.set(self.taxes[kind].ids)]})

    def read(self, expense, rate, tax, total):
        """The scan of a domestic receipt without a currency symbol."""
        text = "RESTAURANT ESSAI\n20/09/2026\nTVA %s%% %.2f\nTOTAL %.2f" % (rate, tax, total)
        text = text.replace('.', ',')
        with patch.object(type(expense), '_expense_scan_foreign_tax', lambda *args: False):
            expense._expense_scan_apply(parser.parse(words_from_text(text)), self.env['ir.attachment'])

    def post(self, expense):
        expense.action_submit()
        expense._do_approve()
        if expense.payment_mode == 'company_account':
            expense.action_post()
        else:
            expense._post_without_wizard()
        return expense.account_move_id

    def assertShownIsBooked(self, expense):
        """Screen = tax of the expense = tax of the entry, the latter two in company currency."""
        typed = expense.scan_tax_amount
        move = self.post(expense)
        self.env.flush_all()
        self.env.invalidate_all()
        currency = expense.currency_id
        if typed:
            self.assertEqual(currency.compare_amounts(expense.tax_amount_currency, typed), 0,
                             "screen %s, typed %s" % (expense.tax_amount_currency, typed))
        # What re-invoicing at cost and the VAT correction read.
        self.assertEqual(expense.company_currency_id.compare_amounts(
            expense.expense_scan_recoverable_vat, expense.tax_amount), 0)
        lines = move.line_ids.filtered('tax_line_id')
        booked = sum(lines.mapped('balance'))
        self.assertEqual(expense.company_currency_id.compare_amounts(booked, expense.tax_amount), 0,
                         "entry %s, expense %s" % (booked, expense.tax_amount))
        if lines and lines.currency_id == currency:
            booked = sum(lines.mapped('amount_currency'))
            self.assertEqual(currency.compare_amounts(booked, expense.tax_amount_currency), 0,
                             "entry %s, screen %s (receipt currency)" % (booked, expense.tax_amount_currency))

    def test_what_is_booked_is_what_is_shown(self):
        if not self.env.company.chart_template:
            self.skipTest("no chart of accounts")
        company_currency = self.env.company.currency_id
        for currency in (company_currency, self.foreign):
            for mode in ('own_account', 'company_account'):
                for kind in self.taxes:
                    for total in (137.0, 100.01, 1.75) if kind == 'one' else (137.0,):
                        rate_tax = currency.round(total * 20.0 / 120.0)
                        other = currency.round(total / 20.0)
                        for typed in (None, 'rate', 'other'):
                            amount = {None: 0.0, 'rate': rate_tax, 'other': other}[typed]
                            with self.subTest(currency=currency.name, mode=mode, taxes=kind,
                                              total=total, typed=typed), self.env.cr.savepoint():
                                self.check_case(kind, total, mode, currency, typed, amount)

    def check_case(self, kind, total, mode, currency, typed, amount):
        refused = bool(amount) and (kind != 'one' or (mode == 'company_account' and typed == 'other'))
        # Odoo would show a fixed tax as company money and book it in the receipt's currency.
        refused = refused or ('fixed' in kind and currency != self.env.company.currency_id)
        if refused:
            # At the entry of the amount or at the posting: never silently.
            with self.assertRaises(UserError):
                expense = self.new_expense(kind, total, mode, currency)
                expense.scan_tax_amount = amount
                self.post(expense)
            return
        expense = self.new_expense(kind, total, mode, currency)
        if amount:
            expense.scan_tax_amount = amount
        self.assertShownIsBooked(expense)

    def test_on_a_quantity(self):
        if not self.env.company.chart_template:
            self.skipTest("no chart of accounts")
        currency = self.env.company.currency_id
        for mode in ('own_account', 'company_account'):
            for kind in ('one', 'two', 'fixed', 'fixed_percent', 'group'):
                with self.subTest(mode=mode, taxes=kind), self.env.cr.savepoint():
                    self.products[kind].standard_price = 45.0
                    expense = self.env['hr.expense'].create({
                        'name': "Quantity %s" % kind, 'employee_id': self.employee.id,
                        'product_id': self.products[kind].id, 'quantity': 3, 'reinvoice_mode': 'none',
                        'payment_mode': mode, 'tax_ids': [Command.set(self.taxes[kind].ids)]})
                    self.assertAlmostEqual(expense.total_amount_currency, 135.0)
                    self.assertEqual(expense.currency_id, currency)
                    if 'fixed' in kind and mode == 'own_account':
                        with self.assertRaises(UserError):
                            self.post(expense)
                    else:
                        self.assertShownIsBooked(expense)

    def test_tax_read_on_the_receipt(self):
        if not self.env.company.chart_template:
            self.skipTest("no chart of accounts")
        company_currency = self.env.company.currency_id
        for currency in (company_currency, self.foreign):
            for mode in ('own_account', 'company_account'):
                for total, tax in ((137.0, 7.5), (137.0, 22.83), (100.01, 16.67)):
                    with self.subTest(currency=currency.name, mode=mode, total=total, tax=tax), \
                            self.env.cr.savepoint():
                        expense = self.new_expense('one', total, mode, currency)
                        self.read(expense, 20, tax, total)
                        self.assertAlmostEqual(expense.scan_tax_amount, tax)
                        if mode == 'company_account' and tax == 7.5:
                            with self.assertRaises(UserError):
                                self.post(expense)
                        else:
                            self.assertShownIsBooked(expense)
        # A category with two taxes and a rate the company does not have: the scan says no.
        with self.env.cr.savepoint(), self.assertRaises(UserError):
            expense = self.new_expense('two', 137.0, 'own_account', company_currency)
            self.read(expense, 13, 7.5, 137.0)
            self.post(expense)

    def test_two_taxes_keep_the_entry_and_the_screen_warns(self):
        expense = self.new_expense('two', 137.0, 'own_account', self.env.company.currency_id)
        self.assertFalse(expense.expense_scan_tax_unusable)
        # Saving and changing stay possible, and the amount typed is kept.
        expense.scan_tax_amount = 7.5
        expense.name = "Renamed"
        self.assertAlmostEqual(expense.scan_tax_amount, 7.5)
        self.assertTrue(expense.expense_scan_tax_unusable)
        form = Form(expense)
        self.assertTrue(form.expense_scan_tax_unusable)
        if not self.env.company.chart_template:
            return
        with self.assertRaisesRegex(UserError, "exactly one percentage tax"):
            self.post(expense.with_context(lang='en_US'))
        self.assertFalse(expense.account_move_id)
        # Among other expenses of the same entry, none is booked.
        other = self.new_expense('one', 137.0, 'own_account', self.env.company.currency_id)
        other.scan_tax_amount = 7.5
        with self.assertRaises(UserError):
            (other | expense).sudo()._prepare_receipts_vals()


@tagged('post_install', '-at_install')
class TestReceiptTaxWithoutRate(common.TransactionCase):

    def test_the_form_still_saves(self):
        """A required rate without a mark left the form impossible to save."""
        arch = self.env['hr.expense'].get_views([(False, 'form')])['views']['form']['arch']
        for node in etree.fromstring(arch).xpath("//field[@name='tax_ids']"):
            self.assertNotIn('scan_tax_amount', node.get('required') or '')

