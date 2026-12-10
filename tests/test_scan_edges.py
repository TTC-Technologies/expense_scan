# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Receipts the scan cannot read, and receipts entered twice."""
from unittest.mock import patch

from odoo.tests import common, new_test_user, tagged

from ..ocr import parser, preprocess
from .test_parser import words_from_text


@tagged('post_install', '-at_install')
class TestScanEdges(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, lang='en_US'))
        cls.user = new_test_user(cls.env, login='scan_edges_zz', groups='base.group_user')
        cls.employee = cls.env['hr.employee'].create({'name': "Sam Doublon", 'user_id': cls.user.id})
        cls.Expense = cls.env['hr.expense']
        cls.Attachment = cls.env['ir.attachment']

    def expense_with(self, name, raw, mimetype, **values):
        expense = self.Expense.create(dict({'name': "Ticket", 'employee_id': self.employee.id}, **values))
        attachment = self.Attachment.create({
            'name': name, 'raw': raw, 'mimetype': mimetype, 'res_model': 'hr.expense', 'res_id': expense.id})
        expense._message_set_main_attachment_id(attachment, force=True)
        return expense, attachment

    def apply(self, expense, text, attachment):
        with patch.object(type(expense), '_expense_scan_store_image', autospec=True, return_value={}):
            expense._expense_scan_apply(parser.parse(words_from_text(text)), attachment)

    # -- files the scan cannot read ---------------------------------------------------------

    def test_a_file_type_the_scan_cannot_read_is_said(self):
        expense, _attachment = self.expense_with("note.docx", b"PK\x03\x04 word",
                                                 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
        expense._expense_scan_run()
        self.assertEqual(expense.scan_state, 'error')
        self.assertTrue(expense.expense_scan_error_for_user)
        self.assertIn("DOCX", expense.scan_message)
        # The employee reads the reason, not only the managers.
        self.assertIn("DOCX", expense.with_user(self.user).expense_scan_user_message)

    def test_a_damaged_image_is_said_to_the_employee(self):
        expense, _attachment = self.expense_with("photo.jpg", b"\xff\xd8 not really a jpeg", 'image/jpeg')
        with patch.object(preprocess, 'dependencies_status', return_value=(True, "")):
            expense._expense_scan_run()
        self.assertEqual(expense.scan_state, 'error')
        self.assertTrue(expense.expense_scan_error_for_user)
        self.assertIn("JPEG, PNG or PDF", expense.with_user(self.user).expense_scan_user_message)

    def test_an_empty_file_is_said_to_the_employee(self):
        expense, _attachment = self.expense_with("vide.png", b"", 'image/png')
        expense._expense_scan_run()
        self.assertEqual(expense.scan_state, 'error')
        self.assertTrue(expense.expense_scan_error_for_user)

    def test_a_technical_failure_stays_for_the_managers(self):
        expense, _attachment = self.expense_with("photo.png", b"\x89PNG", 'image/png')
        with patch.object(type(expense), '_expense_scan_process', autospec=True,
                          side_effect=RuntimeError("model file missing")):
            expense._expense_scan_run()
        self.assertEqual(expense.scan_state, 'error')
        self.assertFalse(expense.expense_scan_error_for_user)
        self.assertFalse(expense.with_user(self.user).expense_scan_user_message)

    def test_a_scan_that_works_again_clears_the_reason(self):
        expense, attachment = self.expense_with("photo.png", b"\x89PNG", 'image/png')
        expense.write({'scan_state': 'error', 'scan_message': "x", 'expense_scan_error_for_user': True})
        self.apply(expense, "BOULANGERIE\n12/03/2031\nTOTAL 8,40", attachment)
        self.assertFalse(expense.expense_scan_error_for_user)

    # -- receipts entered twice -------------------------------------------------------------

    def test_the_same_day_and_amount_in_another_category_is_a_possible_duplicate(self):
        meal = self.env['product.product'].create({'name': "Repas zz", 'can_be_expensed': True})
        taxi = self.env['product.product'].create({'name': "Taxi zz", 'can_be_expensed': True})
        first = self.Expense.create({'name': "Ticket", 'employee_id': self.employee.id, 'product_id': meal.id,
                                     'date': '2031-03-12', 'total_amount_currency': 8.40})
        second, attachment = self.expense_with("autre.png", b"\x89PNG other", 'image/png', product_id=taxi.id)
        # Odoo's own check wants the same category.
        second.date = '2031-03-12'
        second.total_amount_currency = 8.40
        self.assertFalse(second.duplicate_expense_ids)
        self.apply(second, "BOULANGERIE\n12/03/2031\nTOTAL 8,40", attachment)
        self.assertIn('duplicate', second.expense_scan_todo_codes.split(','))
        self.assertEqual(second._expense_scan_duplicates(), first)
        # Refused, the first one no longer counts.
        first.sudo().write({'approval_state': 'refused'})
        self.assertFalse(second._expense_scan_duplicates())

    def test_the_same_file_twice_is_a_possible_duplicate(self):
        first, _a = self.expense_with("ticket.png", b"\x89PNG same", 'image/png')
        second, attachment = self.expense_with("ticket (1).png", b"\x89PNG same", 'image/png')
        self.assertEqual(second._expense_scan_duplicates(), first)

    def test_a_different_receipt_is_no_duplicate(self):
        self.Expense.create({'name': "Ticket", 'employee_id': self.employee.id,
                             'date': '2031-03-12', 'total_amount_currency': 9.10})
        second, attachment = self.expense_with("autre.png", b"\x89PNG b", 'image/png')
        self.apply(second, "BOULANGERIE\n12/03/2031\nTOTAL 8,40", attachment)
        self.assertNotIn('duplicate', (second.expense_scan_todo_codes or '').split(','))
