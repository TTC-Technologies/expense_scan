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
