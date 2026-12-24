# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""The employee of an expense is written once on its form."""
from lxml import etree

from odoo.tests import common, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestEmployeeOnce(common.TransactionCase):

    def test_no_label_of_employee_is_left_without_its_field(self):
        approver = new_test_user(
            self.env, 'once_approver_expense_scan',
            groups='base.group_user,hr_expense.group_hr_expense_manager,hr.group_hr_user')
        view = self.env.ref('hr_expense.hr_expense_view_form')
        arch = etree.fromstring(self.env['hr.expense'].with_user(approver).get_view(view.id, 'form')['arch'])
        self.assertFalse(arch.xpath("//label[@for='employee_id']"))
        self.assertEqual(len(arch.xpath("//form//field[@name='employee_id'][not(ancestor::list)]")), 1)
