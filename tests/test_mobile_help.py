# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Amounts that do not add up, the mission of the day on request, submitting the drafts at once."""
import json
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import common, tagged

from ..ocr import parser
from .tax_setup import ensure_fiscal_country
from .test_category import reading


@tagged('post_install', '-at_install')
class TestMobileHelp(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_fiscal_country(cls.env)
        cls.env = cls.env(context=dict(cls.env.context, lang='en_US'))
        cls.company = cls.env.company
        cls.users = {}
        for login in ('camille', 'dominique'):
            cls.users[login] = cls.env['res.users'].with_context(no_reset_password=True).create({
                'name': "Essai %s" % login, 'login': 'mobile_%s' % login,
                'group_ids': [Command.set([cls.env.ref('base.group_user').id])]})
            cls.env['hr.employee'].create({'name': "Essai %s" % login, 'user_id': cls.users[login].id,
                                           'expense_manager_id': cls.env.ref('base.user_admin').id})
        cls.employee = cls.users['camille'].employee_id
        cls.product = cls.env['product.product'].create({
            'name': "Repas essai", 'can_be_expensed': True, 'standard_price': 0.0,
            'supplier_taxes_id': [Command.clear()]})

    def expense(self, employee=None, **values):
        return self.env['hr.expense'].create(dict({
            'name': "Repas", 'employee_id': (employee or self.employee).id, 'product_id': self.product.id,
            'total_amount_currency': 20.0}, **values))

    def as_camille(self, records):
        return records.with_user(self.users['camille'])

    # Before tax + tax against the total

    def test_net_amount_read_only_when_certain(self):
        def net(text):
            return parser.extract_net_amount(reading(text).lines)
        self.assertEqual(net("TOTAL HT 19,55\nTVA 10% 1,95\nTOTAL 21,56"), 19.55)
        self.assertEqual(net("H.T. 19,55\nTOTAL 21,50"), 19.55)
        self.assertIsNone(net("HT 10,00\nHT 9,55\nTOTAL 21,50"))
        self.assertIsNone(net("SOUS TOTAL HT 19,55\nTOTAL 21,50"))
        self.assertIsNone(net("HT TVA TTC\n19,55 1,95 21,50"))

    def test_gap_is_said_and_nothing_is_corrected(self):
        expense = self.expense(total_amount_currency=21.56, expense_scan_read_values=json.dumps(
            {'receipt_net': 19.55, 'receipt_tax': 1.95}))
        self.assertRegex(expense.expense_scan_amount_warning, "0[.,]06")
        self.assertEqual(expense.total_amount_currency, 21.56)
        self.as_camille(expense).action_submit()
        self.assertNotEqual(expense.state, 'draft', "a warning does not block")

    def test_gap_goes_once_the_total_is_corrected(self):
        expense = self.expense(total_amount_currency=21.56, expense_scan_read_values=json.dumps(
            {'receipt_net': 19.55, 'receipt_tax': 1.95}))
        expense.total_amount_currency = 21.50
        self.assertFalse(expense.expense_scan_amount_warning)

    def test_scan_keeps_the_amounts_printed(self):
        values = self.expense()._expense_scan_receipt_amounts(
            reading("BISTROT\nTOTAL HT 19,55\nTVA 10% 1,95\nTOTAL TTC 21,56"))
        self.assertEqual(values, {'receipt_net': 19.55, 'receipt_tax': 1.95})

    # Submit the drafts

    def test_submit_the_complete_drafts_and_say_why_the_others_stay(self):
        complete = self.expense()
        no_amount = self.expense(name="Sans montant", total_amount_currency=0.0)
        undated = self.expense(name="Sans date", expense_scan_date_state='missing')
        someone_else = self.expense(employee=self.users['dominique'].employee_id)
        action = self.as_camille(self.env['hr.expense']).action_expense_scan_submit_drafts()
        self.assertNotEqual(complete.state, 'draft')
        self.assertEqual((no_amount | undated | someone_else).mapped('state'), ['draft'] * 3)
        message = action['params']['message']
        self.assertIn("Sans montant", message)
        self.assertIn("Sans date", message)

    def test_a_refusal_of_one_does_not_hold_the_others(self):
        invitation = self.env['product.product'].create(
            {'name': "Invitation essai", 'can_be_expensed': True, 'standard_price': 0.0})
        complete = self.expense()
        refused = self.expense(name="Invitation", product_id=invitation.id, expense_scan_covers=3)
        with patch.object(self.registry['hr.expense'], '_expense_scan_is_invitation', lambda *args: True):
            action = self.as_camille(self.env['hr.expense']).action_expense_scan_submit_drafts()
        self.assertNotEqual(complete.state, 'draft')
        self.assertEqual(refused.state, 'draft')
        self.assertIn("Invitation", action['params']['message'])

    # Customer of the mission of the day

    def mission(self, reinvoice_by_module):
        if 'sale.order' not in self.env or 'reinvoiced_sale_order_id' not in self.env['project.project']._fields \
                or (not reinvoice_by_module and 'sale_order_id' not in self.env['hr.expense']._fields):
            self.skipTest("Sales is not installed")
        self.company.expense_scan_reinvoice = reinvoice_by_module
        service = self.env['product.product'].create(
            {'name': "Prestation essai", 'type': 'service', 'list_price': 10.0})
        self.order = self.env['sale.order'].create({
            'partner_id': self.env['res.partner'].create({'name': "Client Essai"}).id,
            'order_line': [Command.create({'product_id': service.id})]})
        self.order.action_confirm()
        self.project = self.env['project.project'].create({'name': "Mission essai"})
        self.project.reinvoiced_sale_order_id = self.order
        self.env['project.task'].create({'name': "Tache", 'project_id': self.project.id,
                                         'user_ids': [Command.set(self.users['camille'].ids)]})
        product = self.product
        if not reinvoice_by_module:
            product = self.env['product.product'].create({
                'name': "Repas refacturable", 'can_be_expensed': True, 'reinvoice_policy': 'cost',
                'standard_price': 0.0, 'supplier_taxes_id': [Command.clear()]})
        return self.expense(product_id=product.id, date=fields.Date.context_today(self.env['hr.expense']))

    def test_mission_customer_offered_and_applied_on_request_only(self):
        expense = self.as_camille(self.mission(reinvoice_by_module=False))
        self.assertIn("Client Essai", expense.expense_scan_mission_label)
        self.assertFalse(expense.sudo().sale_order_id, "never filled by itself")
        expense.action_expense_scan_apply_mission()
        self.assertEqual(expense.sudo().sale_order_id, self.order)
        self.assertFalse(expense.expense_scan_mission_label)

    def test_mission_project_offered_when_the_module_re_invoices(self):
        expense = self.as_camille(self.mission(reinvoice_by_module=True))
        self.assertFalse(expense.project_id, "never filled by itself")
        expense.action_expense_scan_apply_mission()
        self.assertEqual(expense.sudo().project_id, self.project)

    def test_mission_refused_for_another_and_once_submitted(self):
        expense = self.mission(reinvoice_by_module=True)
        with self.assertRaises(AccessError):
            expense.with_user(self.users['dominique']).action_expense_scan_apply_mission()
        expense.action_submit()
        self.assertFalse(expense.expense_scan_mission_label)
        with self.assertRaises(UserError):
            self.as_camille(expense).action_expense_scan_apply_mission()

    def test_no_offer_without_a_single_mission(self):
        expense = self.mission(reinvoice_by_module=True)
        other = self.env['project.project'].create({'name': "Autre mission essai"})
        self.env['project.task'].create({'name': "Tache", 'project_id': other.id,
                                         'user_ids': [Command.set(self.users['camille'].ids)]})
        expense.invalidate_recordset(['expense_scan_mission_label'])
        self.assertFalse(expense.expense_scan_mission_label)
        with self.assertRaises(UserError):
            expense.action_expense_scan_apply_mission()
