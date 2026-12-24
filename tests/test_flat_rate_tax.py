# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Receipt tax of a flat-rate category (quantity x imposed price) on screen and by code."""
import importlib.util
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import ValidationError
from odoo.tests import Form, common, tagged
from odoo.tools import file_path

from ..ocr import parser
from .tax_setup import ensure_fiscal_country
from .test_parser import words_from_text


@tagged('post_install', '-at_install')
class TestFlatRateTax(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_fiscal_country(cls.env)
        cls.employee = cls.env['hr.employee'].create({'name': "Sacha Forfait"})
        cls.tax20, cls.tax10 = (cls.env['account.tax'].create({
            'name': "Forfait %s" % rate, 'amount': rate, 'type_tax_use': 'purchase',
        }) for rate in (20.0, 10.0))
        cls.meal = cls.category("Panier forfaitaire", 19.4, cls.tax20)
        cls.other = cls.category("Nuit forfaitaire", 66.0, cls.tax10)

    @classmethod
    def category(cls, name, price, tax):
        return cls.env['product.product'].create({
            'name': name, 'can_be_expensed': True, 'standard_price': price,
            'supplier_taxes_id': [Command.set(tax.ids)]})

    def new_form(self):
        form = Form(self.env['hr.expense'])
        form.employee_id = self.employee
        form.name = "Forfait"
        form.product_id = self.meal
        return form

    def test_quantity_on_a_new_expense(self):
        form = self.new_form()
        self.assertAlmostEqual(form.scan_tax_amount, 3.23)
        for quantity, tax in ((3, 9.7), (6, 19.4), (2, 6.47)):
            form.quantity = quantity
            self.assertAlmostEqual(form.scan_tax_amount, tax)
        expense = form.save()
        self.assertAlmostEqual(expense.total_amount_currency, 38.8)
        self.assertAlmostEqual(expense.tax_amount, 6.47)

    def test_category_and_rate_changed_after_the_quantity(self):
        form = self.new_form()
        form.quantity = 3
        form.product_id = self.other
        self.assertAlmostEqual(form.scan_tax_amount, 18.0)
        form.tax_ids.clear()
        form.tax_ids.add(self.tax20)
        self.assertAlmostEqual(form.scan_tax_amount, 33.0)

    def test_saved_expense(self):
        form = self.new_form()
        form.quantity = 6
        expense = form.save()
        with Form(expense) as edit:
            edit.quantity = 3
            self.assertAlmostEqual(edit.scan_tax_amount, 9.7)
        self.assertAlmostEqual(expense.tax_amount, 9.7)

    def test_a_tax_of_its_own_is_kept(self):
        """Typed by hand, or read on a receipt (written by code): not the rate's."""
        form = self.new_form()
        form.scan_tax_amount = 1.5
        form.quantity = 6
        self.assertAlmostEqual(form.scan_tax_amount, 1.5)
        expense = form.save()
        with Form(expense) as edit:
            edit.quantity = 4
        self.assertAlmostEqual(expense.scan_tax_amount, 1.5)
        expense.quantity = 5
        self.assertAlmostEqual(expense.scan_tax_amount, 1.5)

    def test_quantity_changed_by_code(self):
        form = self.new_form()
        form.quantity = 6
        expense = form.save()
        for quantity, tax in ((1, 3.23), (3, 9.7)):
            expense.write({'quantity': quantity})
            self.assertAlmostEqual(expense.scan_tax_amount, tax)
            self.assertAlmostEqual(expense.tax_amount, tax)

    def test_spread_over_days(self):
        form = self.new_form()
        form.quantity = 3
        expense = form.save()
        action = expense.action_expense_scan_spread_days()
        days = self.env['hr.expense'].search(action['domain'])
        self.assertEqual(len(days), 3)
        for day in days:
            self.assertAlmostEqual(day.total_amount_currency, 19.4)
            self.assertAlmostEqual(day.tax_amount, 3.23)

    def test_rate_changed_on_a_saved_expense(self):
        form = self.new_form()
        form.quantity = 6
        expense = form.save()
        with Form(expense) as edit:
            edit.tax_ids.clear()
            edit.tax_ids.add(self.tax10)
            self.assertAlmostEqual(edit.scan_tax_amount, 10.58)
        self.assertAlmostEqual(expense.tax_amount, 10.58)
        expense.write({'tax_ids': [Command.set(self.tax20.ids)]})
        self.assertAlmostEqual(expense.scan_tax_amount, 19.4)
        self.assertAlmostEqual(expense.tax_amount, 19.4)

    def test_a_tax_of_its_own_survives_a_new_rate(self):
        form = self.new_form()
        form.scan_tax_amount = 1.5
        expense = form.save()
        with Form(expense) as edit:
            edit.tax_ids.clear()
            edit.tax_ids.add(self.tax10)
        self.assertAlmostEqual(expense.scan_tax_amount, 1.5)


@tagged('post_install', '-at_install')
class TestReceiptTaxOrigin(common.TransactionCase):
    """A tax filled from the rate follows; a tax typed, imported or read on a receipt is kept."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_fiscal_country(cls.env)
        cls.env.user.group_ids += cls.env.ref('base.group_multi_currency')
        cls.employee = cls.env['hr.employee'].create({'name': "Camille Essai"})
        cls.tax20, cls.tax10, cls.tax0 = (cls.env['account.tax'].create({
            'name': "Origine %s" % rate, 'amount': rate, 'type_tax_use': 'purchase',
        }) for rate in (20.0, 10.0, 0.0))
        cls.free = cls.category("Repas libre", 0.0, cls.tax10)
        cls.free20 = cls.category("Fourniture libre", 0.0, cls.tax20)
        cls.flat = cls.category("Panier origine", 19.4, cls.tax20)
        cls.yen = cls.env.ref('base.JPY')
        cls.yen.active = True

    @classmethod
    def category(cls, name, price, tax):
        return cls.env['product.product'].create({
            'name': name, 'can_be_expensed': True, 'standard_price': price,
            'supplier_taxes_id': [Command.set(tax.ids)]})

    def new_form(self, product=None):
        form = Form(self.env['hr.expense'])
        form.employee_id = self.employee
        form.name = "Essai"
        form.product_id = product or self.free
        if not form.product_id.standard_price:
            form.total_amount_currency = 110.0
        return form

    def expense(self, tax=None, product=None):
        """A saved expense; "tax" is typed by hand, else the rate's."""
        form = self.new_form(product)
        if tax is not None:
            form.scan_tax_amount = tax
        return form.save()

    def scanned(self, tax_amount="10,00", total="110,00"):
        """A saved expense whose tax was read on the receipt, equal to the rate's by default."""
        expense = self.env['hr.expense'].create({
            'name': "Ticket", 'employee_id': self.employee.id, 'product_id': self.free.id})
        self.read_receipt(expense, tax_amount, total)
        self.assertAlmostEqual(expense.scan_tax_amount, float(tax_amount.replace(',', '.')))
        return expense

    def read_receipt(self, expense, tax_amount="10,00", total="110,00"):
        """What the scan does with a domestic receipt, whatever the country of the test database."""
        text = "RESTAURANT ESSAI\n20/09/2026\nTVA 10%% %s\nTOTAL %s %s" % (
            tax_amount, total, self.env.company.currency_id.name)
        with patch.object(type(expense), '_expense_scan_foreign_tax', lambda *args: False):
            expense._expense_scan_apply(parser.parse(words_from_text(text)), self.env['ir.attachment'])

    def set_taxes(self, form, *taxes):
        form.tax_ids.clear()
        for tax in taxes:
            form.tax_ids.add(tax)

    def test_rate_tax_on_screen(self):
        """New and saved expense: total, rate, category, several or no rate, currency."""
        for saved in (False, True):
            with self.subTest(saved=saved):
                form = self.new_form()
                if saved:
                    form = Form(form.save())
                form.total_amount_currency = 220.0
                self.assertAlmostEqual(form.scan_tax_amount, 20.0)
                self.set_taxes(form, self.tax20)
                self.assertAlmostEqual(form.scan_tax_amount, 36.67)
                form.product_id = self.free
                self.assertAlmostEqual(form.scan_tax_amount, 20.0)
                form.tax_ids.add(self.tax20)
                self.assertFalse(form.scan_tax_amount)
                self.set_taxes(form)
                self.assertFalse(form.scan_tax_amount)
                self.set_taxes(form, self.tax20)
                self.assertAlmostEqual(form.scan_tax_amount, 36.67)
                form.total_amount_currency = 1000.0
                form.currency_id = self.yen
                self.assertAlmostEqual(form.scan_tax_amount, 167.0)
                expense = form.save()
                self.assertAlmostEqual(expense.scan_tax_amount, 167.0)

    def test_typed_tax_on_screen(self):
        for saved in (False, True):
            with self.subTest(saved=saved):
                form = self.new_form()
                form.scan_tax_amount = 4.0
                if saved:
                    form = Form(form.save())
                form.total_amount_currency = 220.0
                self.set_taxes(form, self.tax20)
                form.product_id = self.free
                self.set_taxes(form, self.tax10, self.tax20)
                self.set_taxes(form)
                self.set_taxes(form, self.tax10)
                form.total_amount_currency = 1000.0
                form.currency_id = self.yen
                self.assertAlmostEqual(form.scan_tax_amount, 4.0)
                self.assertAlmostEqual(form.save().scan_tax_amount, 4.0)

    def test_own_tax_above_the_maximum(self):
        """Brought down to the maximum of the rate, which it then follows."""
        form = Form(self.expense(tax=8.0))
        form.total_amount_currency = 55.0
        self.assertAlmostEqual(form.scan_tax_amount, 5.0)
        form.total_amount_currency = 110.0
        self.assertAlmostEqual(form.scan_tax_amount, 10.0)
        expense = self.expense(tax=8.0)
        with self.assertRaises(ValidationError):
            expense.write({'total_amount_currency': 55.0})

    def test_tax_read_on_the_receipt(self):
        """Equal to the rate's, and yet not the rate's."""
        expense = self.scanned()
        with Form(expense) as edit:
            self.set_taxes(edit, self.tax20)
            self.assertAlmostEqual(edit.scan_tax_amount, 10.0)
            edit.total_amount_currency = 120.0
        self.assertAlmostEqual(expense.scan_tax_amount, 10.0)
        expense.write({'tax_ids': [Command.set(self.tax10.ids)]})
        expense.write({'tax_ids': [Command.set(self.tax20.ids)], 'total_amount_currency': 130.0})
        expense.write({'product_id': self.free20.id})
        self.assertAlmostEqual(expense.scan_tax_amount, 10.0)
        with self.assertRaises(ValidationError):
            expense.write({'tax_ids': [Command.set(self.tax0.ids)]})

    def test_tax_read_replaces_a_rate_tax_of_the_same_amount(self):
        expense = self.expense()
        self.assertAlmostEqual(expense.expense_scan_auto_tax, 10.0)
        self.read_receipt(expense)
        self.assertAlmostEqual(expense.scan_tax_amount, 10.0)
        expense.write({'tax_ids': [Command.set(self.tax20.ids)]})
        self.assertAlmostEqual(expense.scan_tax_amount, 10.0)

    def test_rate_tax_by_code(self):
        expense = self.expense()
        for values, tax in (
                ({'total_amount_currency': 55.0}, 5.0),
                ({'tax_ids': [Command.set(self.tax20.ids)]}, 9.17),
                ({'product_id': self.free.id}, 5.0),
                ({'quantity': 1}, 5.0),
                ({'total_amount_currency': 1000.0, 'currency_id': self.yen.id}, 91.0),
                ({'tax_ids': [Command.set((self.tax10 + self.tax20).ids)]}, 0.0),
                ({'tax_ids': [Command.set(self.tax20.ids)]}, 0.0)):
            with self.subTest(values=list(values), tax=tax):
                expense.write(values)
                self.assertAlmostEqual(expense.scan_tax_amount, tax)
        # Nothing stored once the rates were several: Odoo's computation gives the tax of the rate.
        self.assertAlmostEqual(expense.tax_amount_currency, 167.0)

    def test_typed_tax_by_code(self):
        expense = self.expense(tax=4.0)
        for values in ({'total_amount_currency': 220.0}, {'tax_ids': [Command.set(self.tax20.ids)]},
                       {'product_id': self.free.id}, {'tax_ids': [Command.clear()]},
                       {'tax_ids': [Command.set((self.tax10 + self.tax20).ids)]},
                       {'total_amount_currency': 1000.0, 'currency_id': self.yen.id}):
            expense.write(values)
            self.assertAlmostEqual(expense.scan_tax_amount, 4.0)

    def test_import(self):
        rate, own = self.expense(), self.expense(tax=4.0)
        for expense in rate + own:
            xmlid = expense.export_data(['id']).get('datas')[0][0]
            result = self.env['hr.expense'].load(['id', 'total_amount_currency'], [[xmlid, '55']])
            self.assertFalse([m for m in result['messages'] if m['type'] == 'error'])
        self.assertAlmostEqual(rate.scan_tax_amount, 5.0)
        self.assertAlmostEqual(own.scan_tax_amount, 4.0)
        # An imported figure is the expense's own.
        self.env['hr.expense'].load(
            ['id', 'scan_tax_amount'], [[rate.export_data(['id'])['datas'][0][0], '2']])
        rate.write({'total_amount_currency': 110.0})
        self.assertAlmostEqual(rate.scan_tax_amount, 2.0)

    def test_flat_rate_category_by_code(self):
        expense = self.expense(product=self.flat)
        expense.write({'quantity': 3})
        expense.write({'product_id': self.free.id, 'total_amount_currency': 110.0})
        self.assertAlmostEqual(expense.scan_tax_amount, 10.0)
        expense.write({'product_id': self.flat.id, 'quantity': 6})
        self.assertAlmostEqual(expense.scan_tax_amount, 19.4)

    def test_migration_records_the_rate_taxes(self):
        spec = importlib.util.spec_from_file_location(
            'receipt_tax_migration', file_path('expense_scan/migrations/3.12.4/post-migrate.py'))
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        rate, own, read = self.expense(), self.expense(tax=4.0), self.scanned()
        (rate + own).expense_scan_auto_tax = 0.0  # as stored before this version
        script.migrate(self.env.cr, '19.0.3.12.3')
        self.assertEqual([e._expense_scan_tax_was_filled() for e in (rate, own, read)], [True, False, False])

    def test_taxes_stay_when_our_code_empties_the_receipt_tax(self):
        """Several taxes, a rate of 0 %, a fixed tax added: the field is emptied by us, not by the user."""
        zero, fixed = (self.env['account.tax'].create({
            'name': "Forfait %s" % kind, 'amount': amount, 'amount_type': kind, 'type_tax_use': 'purchase',
        }) for kind, amount in (('percent', 0.0), ('fixed', 2.0)))
        both = self.category("Deux taxes", 0.0, self.tax10 | self.tax20)
        free = self.category("Montant libre simple", 0.0, self.tax10)
        for saved in (False, True):
            for case, extra in (("rate", self.tax20), ("zero", zero), ("fixed", fixed), ("category", None)):
                with self.subTest(saved=saved, case=case):
                    form = self.new_form(free)
                    form.total_amount_currency = 110.0
                    if saved:
                        form = Form(form.save())
                    if extra:
                        form.tax_ids.add(extra)
                    else:
                        form.product_id = both
                    self.assertEqual(len(form.tax_ids), 2)
                    self.assertFalse(form.scan_tax_amount)
                    form.total_amount_currency = 220.0
                    self.assertEqual(len(form.tax_ids), 2)
                    expense = form.save()
                    self.assertEqual(len(expense.tax_ids), 2)
                    self.assertFalse(expense.scan_tax_amount)
                    self.assertGreater(expense.tax_amount, 0.0)

    def test_a_single_rate_of_zero_stays(self):
        zero = self.env['account.tax'].create({'name': "Forfait nul", 'amount': 0.0, 'type_tax_use': 'purchase'})
        form = self.new_form(self.category("Montant libre nul", 0.0, self.tax10))
        form.total_amount_currency = 110.0
        self.set_taxes(form, zero)
        form.total_amount_currency = 220.0
        expense = form.save()
        self.assertEqual(expense.tax_ids, zero)

