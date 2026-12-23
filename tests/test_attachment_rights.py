# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
from types import SimpleNamespace

from odoo.exceptions import AccessError, ValidationError
from odoo.tests.common import TransactionCase, new_test_user


class TestAttachmentRights(TransactionCase):
    """The receipt images of an expense are its own files."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = new_test_user(cls.env, 'files_employee_expense_scan', groups='base.group_user')
        cls.other = new_test_user(cls.env, 'files_other_expense_scan', groups='base.group_user')
        cls.employee = cls.env['hr.employee'].create({'name': 'Files Employee', 'user_id': cls.user.id})
        cls.product = cls.env['product.product'].create(
            {'name': 'Files category', 'type': 'service', 'can_be_expensed': True})
        partner = cls.env['res.partner'].create({'name': 'Files partner'})
        cls.foreign = cls.env['ir.attachment'].create(
            {'name': 'foreign.pdf', 'raw': b'foreign', 'res_model': 'res.partner', 'res_id': partner.id})

    def setUp(self):
        super().setUp()
        self.expense = self.env['hr.expense'].with_user(self.user).create({
            'name': 'Meal', 'employee_id': self.employee.id, 'product_id': self.product.id,
            'total_amount_currency': 5.0})
        self.photo, self.cropped = [self.env['ir.attachment'].with_user(self.user).create(
            {'name': name, 'raw': name.encode(), 'res_model': 'hr.expense', 'res_id': self.expense.id})
            for name in ('photo.jpg', 'cropped.jpg')]

    def _abnormal(self):
        """Data written before the check existed."""
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE hr_expense SET scan_original_attachment_id = %s, scan_cropped_attachment_id = %s WHERE id = %s",
            (self.foreign.id, self.cropped.id, self.expense.id))
        self.env.invalidate_all()

    def test_only_its_own_files_are_designated(self):
        for name in ('scan_original_attachment_id', 'scan_cropped_attachment_id'):
            with self.assertRaises(ValidationError):
                self.expense.write({name: self.foreign.id})
                self.env.flush_all()
        self.expense.write({'scan_original_attachment_id': self.photo.id,
                            'scan_cropped_attachment_id': self.cropped.id})

    def test_deleting_the_cropped_image_leaves_the_file_of_another_record(self):
        self._abnormal()
        self.cropped.unlink()
        self.assertTrue(self.foreign.exists())
        self.assertFalse(self.expense.sudo().scan_original_attachment_id)

    def test_forgetting_the_original_leaves_the_file_of_another_record(self):
        self._abnormal()
        self.expense.sudo()._expense_scan_forget_original()
        self.assertTrue(self.foreign.exists())
        self.assertFalse(self.expense.sudo().scan_original_attachment_id)

    def test_its_own_original_still_goes_with_the_cropped_image(self):
        self.expense.write({'scan_original_attachment_id': self.photo.id,
                            'scan_cropped_attachment_id': self.cropped.id})
        self.cropped.unlink()
        self.assertFalse(self.photo.exists())

    def test_a_window_of_sheets_belongs_to_who_opened_it(self):
        window = self.env['expense.scan.sheet.wizard'].with_user(self.user).create({})
        self.env.invalidate_all()
        with self.assertRaises(AccessError):
            window.with_user(self.other).check_access('read')

    def _with_images(self):
        self.expense.write({'scan_original_attachment_id': self.photo.id,
                            'scan_cropped_attachment_id': self.cropped.id})
        self.expense.sudo()._message_set_main_attachment_id(self.cropped, force=True)

    def test_a_copy_of_an_expense_designates_none_of_its_images(self):
        self._with_images()
        copy = self.expense.copy()
        self.assertFalse(copy.sudo().scan_original_attachment_id)
        self.assertFalse(copy.sudo().scan_cropped_attachment_id)

    def test_an_expense_with_images_is_split(self):
        self._with_images()
        action = self.expense.action_split_wizard()
        wizard = self.env['hr.expense.split.wizard'].with_user(self.user).browse(action['res_id'])
        wizard.action_split_expense()
        self.assertTrue(self.expense.exists())

    def test_an_image_moved_to_another_expense_leaves_both_usable(self):
        self._with_images()
        other = self.expense.copy({'name': 'Other meal'})
        self.photo.write({'res_id': other.id})
        self.expense.write({'name': 'Changed'})
        self.cropped.unlink()
        self.assertTrue(self.photo.exists(), "it is now the file of the other expense")
        self.assertFalse(self.expense.sudo().scan_original_attachment_id)

    def test_an_expense_received_by_mail_keeps_its_original(self):
        expense = self.env['hr.expense'].message_new(
            {'email_from': self.user.email_formatted, 'subject': 'Meal', 'message_id': '<files@example.test>',
             'to': '', 'cc': '', 'author_id': self.user.partner_id.id},
            {'employee_id': self.employee.id, 'product_id': self.product.id})
        photo = self.env['ir.attachment'].create(
            {'name': 'mail.jpg', 'raw': b'mail', 'res_model': 'hr.expense', 'res_id': expense.id})
        expense.sudo()._message_set_main_attachment_id(photo, force=True)
        result = SimpleNamespace(image_bytes=b'cropped')
        company = expense.company_id
        company.expense_scan_keep_original = True
        expense.write(expense._expense_scan_store_image(result, photo, company))
        self.assertEqual(expense.sudo().scan_original_attachment_id, photo)
        self.assertTrue(expense.sudo().scan_cropped_attachment_id)

    def test_an_expense_with_an_abnormal_image_is_still_changed_and_posted(self):
        self._abnormal()
        self.expense.write({'name': 'Still mine', 'scan_original_attachment_id': self.foreign.id})
        expense = self.expense.sudo()
        expense.action_submit()
        if expense.state == 'submitted':
            expense._do_approve()
        if expense.state != 'posted':
            expense._post_without_wizard()
        self.assertTrue(expense.account_move_id)
        self.assertTrue(self.foreign.exists())
        self.assertEqual(self.foreign.res_model, 'res.partner')
        self.assertFalse(self.foreign.res_field)
