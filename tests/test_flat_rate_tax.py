# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Receipt tax of a flat-rate category (quantity x imposed price) on screen and by code."""
from odoo import Command
from odoo.tests import Form, common, tagged

from .tax_setup import ensure_fiscal_country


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
