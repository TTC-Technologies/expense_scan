# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Columns and settings of the screens that read wrongly."""
from lxml import etree

from odoo.tests import common, tagged
from odoo.tools.safe_eval import safe_eval

from .tax_setup import ensure_fiscal_country


@tagged('post_install', '-at_install')
class TestScreenDetails(common.TransactionCase):

    def arch(self, model, xmlid, view_type):
        view = self.env.ref(xmlid)
        return etree.fromstring(self.env[model].get_view(view.id, view_type)['arch'])

    def test_the_flag_of_a_missing_date_has_no_date_header(self):
        arch = self.arch('hr.expense', 'hr_expense.hr_expense_view_expenses_analysis_tree', 'list')
        flag = arch.xpath("//field[@name='expense_scan_date_state']")[0]
        self.assertEqual(flag.get('nolabel'), '1')

    def test_the_year_of_a_scale_is_not_summed(self):
        self.assertFalse(self.env['expense.mileage.scale']._fields['year'].aggregator)

    def test_read_only_without_a_receipt_tax_shows_the_tax_of_the_rate(self):
        arch = self.arch('hr.expense', 'hr_expense.hr_expense_view_form', 'form')
        shown = arch.xpath("//field[@name='tax_amount_currency'][contains(@class, 'o_expense_scan_rate_tax')]")
        self.assertEqual(shown[0].get('invisible'), 'scan_tax_amount or not tax_amount_currency')
        receipt = arch.xpath("//field[@name='scan_tax_amount']")[0]
        self.assertIn('not is_editable', receipt.get('invisible'))

    def test_an_editable_expense_without_a_receipt_tax_shows_the_tax_posted(self):
        ensure_fiscal_country(self.env)
        taxes = self.env['account.tax'].create([{
            'name': "Purchase %s%% (screen)" % rate, 'amount': rate, 'amount_type': 'percent',
            'type_tax_use': 'purchase', 'price_include_override': 'tax_included'} for rate in (10, 20)])
        product = self.env['product.product'].create({
            'name': "Meal (screen)", 'type': 'service', 'can_be_expensed': True, 'standard_price': 0.0,
            'supplier_taxes_id': [(6, 0, taxes[:1].ids)]})
        employee = self.env['hr.employee'].create({'name': "Screen tester"})
        arch = self.arch('hr.expense', 'hr_expense.hr_expense_view_form', 'form')
        shown = arch.xpath("//field[contains(@class, 'o_expense_scan_rate_tax')]")[0]
        for kept in (taxes[:1], taxes):
            expense = self.env['hr.expense'].create({
                'name': "Lunch", 'employee_id': employee.id, 'product_id': product.id,
                'total_amount_currency': 55.0, 'tax_ids': [(6, 0, kept.ids)]})
            self.assertFalse(expense.scan_tax_amount)
            self.assertTrue(expense.tax_amount_currency)
            self.assertFalse(safe_eval(shown.get('invisible'), {
                'is_editable': True, 'scan_tax_amount': expense.scan_tax_amount,
                'tax_amount_currency': expense.tax_amount_currency}))

    def test_the_hint_of_the_tax_field_is_for_those_who_have_it(self):
        user = self.env['res.users'].create({
            'name': "Plain employee", 'login': "plain_screen_tester",
            'group_ids': [(6, 0, self.env.ref('base.group_user').ids)]})
        employee = self.env['hr.employee'].create({'name': "Plain employee", 'user_id': user.id})
        expense = self.env['hr.expense'].create({
            'name': "Lunch", 'employee_id': employee.id, 'total_amount_currency': 55.0,
            'expense_scan_todo_codes': 'tax_amount', 'expense_scan_hints': '{"tax_amount": "enter it"}'})
        self.assertEqual(expense.expense_scan_hint_tax, "enter it")
        self.assertFalse(expense.with_user(user).expense_scan_hint_tax)

    def test_the_columns_of_the_lists_have_their_room(self):
        arch = self.arch('hr.expense', 'hr_expense.hr_expense_view_expenses_analysis_tree', 'list')
        self.assertEqual(arch.xpath("//field[@name='employee_id']")[0].get('width'), '170px')
        self.assertEqual(arch.xpath("//field[@name='expense_scan_date_state']")[0].get('optional'), 'hide')
        arch = self.arch('expense.scan.policy', 'expense_scan.expense_scan_policy_view_form', 'form')
        self.assertEqual(arch.xpath("//list/field[@name='words']")[0].get('width'), '220px')
