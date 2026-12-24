# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Columns and settings of the screens that read wrongly."""
from lxml import etree

from odoo.tests import common, tagged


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
        self.assertEqual(shown[0].get('invisible'), 'is_editable or scan_tax_amount or not tax_amount_currency')
        receipt = arch.xpath("//field[@name='scan_tax_amount']")[0]
        self.assertIn('not is_editable', receipt.get('invisible'))

    def test_the_columns_of_the_lists_have_their_room(self):
        arch = self.arch('hr.expense', 'hr_expense.hr_expense_view_expenses_analysis_tree', 'list')
        self.assertEqual(arch.xpath("//field[@name='employee_id']")[0].get('width'), '170px')
        self.assertEqual(arch.xpath("//field[@name='expense_scan_date_state']")[0].get('optional'), 'hide')
        arch = self.arch('expense.scan.policy', 'expense_scan.expense_scan_policy_view_form', 'form')
        self.assertEqual(arch.xpath("//list/field[@name='words']")[0].get('width'), '220px')
