# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Re-invoicing the expenses of a project on one line of its sales order.

These scenarios need Sales and a chart of accounts: without them they skip.
"""
import unittest
from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import common, tagged

from .tax_setup import ensure_fiscal_country
from .test_category import reading
from .test_independence import _migration


@tagged('post_install', '-at_install')
class TestInvoicing(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'sale.order' not in cls.env or 'reinvoiced_sale_order_id' not in cls.env['project.project']._fields:
            raise unittest.SkipTest("Sales is not installed")
        # A database without a chart of accounts may have no country or tax group for a tax.
        ensure_fiscal_country(cls.env)
        cls.company = cls.env.company
        cls.company.expense_scan_reinvoice = True
        cls.employee = cls.env['hr.employee'].create({
            'name': "Camille Facturable",
            # With a manager the expenses stay "submitted" until approved.
            'expense_manager_id': cls.env.ref('base.user_admin').id,
        })
        cls.category = cls.env['product.product'].create(
            {'name': "Hotel facturable", 'can_be_expensed': True, 'standard_price': 0.0,
             'supplier_taxes_id': [Command.clear()]})
        cls.service = cls.env['product.product'].create({
            'name': "Assistance facturable", 'type': 'service', 'list_price': 500.0,
            'invoice_policy': 'delivery'})
        cls.expense_product = cls.env['product.product'].create({
            'name': "Depenses facturables", 'type': 'service', 'list_price': 1.0,
            'can_be_expensed': True, 'reinvoice_policy': 'cost', 'invoice_policy': 'order'})
        cls.partner = cls.env['res.partner'].create({'name': "Client Facturable"})
        cls.project = cls.env['project.project'].create({'name': "Mission facturable"})
        cls.order = cls.env['sale.order'].create({
            'partner_id': cls.partner.id,
            'order_line': [
                Command.create({'product_id': cls.service.id, 'product_uom_qty': 20.0}),
                Command.create({'product_id': cls.expense_product.id, 'product_uom_qty': 1.0}),
            ],
        })
        cls.order.action_confirm()
        cls.project.reinvoiced_sale_order_id = cls.order
        cls.line = cls.order.order_line.filtered(lambda l: l.product_id == cls.expense_product)

    def expense(self, amount=100.0, mode='project', submit=True, **values):
        expense = self.env['hr.expense'].create(dict({
            'name': "Frais", 'employee_id': self.employee.id, 'product_id': self.category.id,
            'total_amount_currency': amount, 'reinvoice_mode': mode,
            'project_id': self.project.id if mode != 'todo' else False,
        }, **values))
        if submit:
            expense.action_submit()
        return expense

    def approve(self, expenses):
        expenses.sudo()._do_approve()

    def base(self, value):
        """Re-invoicing base of the company: 'paid' (the default, VAT included) or 'cost'."""
        self.company.expense_scan_reinvoice_base = value

    # ------------------------------------------------------------------

    def test_an_added_line_takes_the_general_category(self):
        general = self.env['product.product'].create(
            {'name': "Frais généraux", 'can_be_expensed': True, 'type': 'service', 'reinvoice_policy': 'cost'})
        self.company.expense_scan_product_id = general
        self.assertEqual(self.env['hr.expense']._expense_scan_line_product(self.company), general)

    def test_an_added_line_is_not_named_after_a_category(self):
        meals = self.env['product.product'].create({
            'name': "Meals", 'default_code': "FOOD", 'can_be_expensed': True, 'type': 'service',
            'reinvoice_policy': 'cost'})
        self.company.expense_scan_product_id = False
        self.env['res.lang']._activate_lang('en_US')
        self.partner.lang = 'en_US'
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [Command.create({'product_id': self.service.id, 'product_uom_qty': 1.0})]})
        order.action_confirm()
        self.project.reinvoiced_sale_order_id = order
        with patch.object(type(self.env['hr.expense']), '_expense_scan_line_product', lambda *args: meals):
            self.approve(self.expense(40.0))
        added = order.order_line.filtered(lambda line: line.product_id == meals)
        self.assertEqual(added.mapped('name'), ["Re-invoiced expenses"])

    def test_approved_expenses_add_up_on_one_line(self):
        first, second = self.expense(100.0), self.expense(50.0)
        self.assertEqual(self.line.qty_delivered, 0.0, "waiting for the manager: nothing moves")
        self.approve(first | second)
        self.assertEqual(self.line.product_uom_qty, 150.0)
        self.assertEqual(self.line.qty_delivered, 150.0)
        self.assertEqual(self.line.price_unit, 1.0)
        self.assertEqual(len(self.order.order_line), 2, "no line per expense")

    def test_a_waiting_expense_holds_the_line_back(self):
        done, waiting = self.expense(100.0), self.expense(30.0)
        self.approve(done)
        self.assertEqual(self.line.qty_delivered, 0.0,
                         "the second expense is still waiting: the line does not move")
        self.approve(waiting)
        self.assertEqual(self.line.qty_delivered, 130.0)

    def test_while_expenses_wait_the_line_bills_nothing_more(self):
        self.line.product_uom_qty = 59.0
        self.expense(30.0)
        self.assertEqual(self.line.product_uom_qty, 0.0)

    def test_an_expense_taken_back_leaves_the_line_even_while_others_wait(self):
        first, second = self.expense(100.0), self.expense(50.0)
        self.approve(first | second)
        self.assertEqual(self.line.qty_delivered, 150.0)
        self.expense(10.0)  # waits for the manager
        second.sudo().action_expense_scan_unapprove()
        self.assertEqual(self.line.qty_delivered, 100.0)

    def test_an_activity_flags_the_order_while_expenses_wait(self):
        activity_type = self.env.ref('expense_scan.mail_activity_type_waiting')
        waiting = self.expense(30.0)
        flagged = self.order.activity_ids.filtered(lambda a: a.activity_type_id == activity_type)
        self.assertEqual(len(flagged), 1)
        self.approve(waiting)
        self.assertFalse(self.order.activity_ids.filtered(lambda a: a.activity_type_id == activity_type))

    def test_not_re_invoiced_and_other_projects_are_left_out(self):
        other = self.env['project.project'].create({'name': "Autre mission"})
        kept = self.expense(40.0, mode='none')
        elsewhere = self.expense(60.0, project_id=other.id)
        self.approve(kept | elsewhere)
        self.assertEqual(self.line.qty_delivered, 0.0)

    def test_deciding_is_required_to_approve(self):
        undecided = self.expense(20.0, mode='todo')
        with self.assertRaises(UserError):
            undecided.sudo()._do_approve()
        undecided.reinvoice_mode = 'none'
        undecided.sudo()._do_approve()
        self.assertEqual(undecided.approval_state, 'approved')

    def test_refusing_an_approved_expense_lowers_the_line(self):
        first, second = self.expense(100.0), self.expense(50.0)
        self.approve(first | second)
        second.sudo().write({'approval_state': 'refused'})
        self.assertEqual(self.line.qty_delivered, 100.0)

    def test_invoice_notes_and_posts_the_expenses(self):
        first, second = self.expense(100.0), self.expense(50.0)
        self.approve(first | second)
        self.order.order_line.filtered(lambda l: l.product_id == self.service).qty_delivered = 10.0
        invoice = self.order._create_invoices()
        self.assertEqual((first | second).expense_scan_invoice_id, invoice,
                         "the draft invoice already reserves the expenses")
        self.assertEqual((first | second).mapped('state'), ['approved', 'approved'])
        invoice.action_post()
        self.assertEqual((first | second).expense_scan_invoice_id, invoice)
        self.assertEqual(self.line.qty_invoiced, 150.0)
        for expense in first | second:
            self.assertEqual(expense.account_move_id.state, 'posted', "the invoice posts the expenses it covers")

    def test_an_invoice_in_another_currency_covers_its_expenses(self):
        """100.00 invoiced 23.20 in the order currency come back 99.99: the
        cent lost to the rounding does not leave the expense out."""
        company_currency = self.company.currency_id
        other = self.env.ref('base.EUR' if company_currency.name != 'EUR' else 'base.CHF')
        other.active = True
        self.env['res.currency.rate'].search([('currency_id', '=', other.id)]).unlink()
        self.env['res.currency.rate'].create({
            'currency_id': other.id, 'name': '2020-01-01', 'rate': 0.232019,
            'company_id': self.company.id})
        pricelist = self.env['product.pricelist'].create(
            {'name': "Liste devise Zz", 'currency_id': other.id})
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'pricelist_id': pricelist.id,
            'order_line': [Command.create({'product_id': self.expense_product.id,
                                           'product_uom_qty': 1.0, 'price_unit': 1.0})],
        })
        order.action_confirm()
        project = self.env['project.project'].create(
            {'name': "Mission devise Zz", 'reinvoiced_sale_order_id': order.id})
        expense = self.expense(100.0, project_id=project.id)
        self.approve(expense)
        invoice = order._create_invoices()
        self.assertEqual(invoice.currency_id, other)
        self.assertEqual(expense.expense_scan_invoice_id, invoice)

    def test_a_foreign_order_charges_each_expense_at_the_rate_of_its_day(self):
        """The customer pays what the company spent: the rate of the expense date, not of the order date."""
        company_currency = self.company.currency_id
        other = self.env.ref('base.EUR' if company_currency.name != 'EUR' else 'base.CHF')
        other.active = True
        Rate = self.env['res.currency.rate']
        Rate.search([('currency_id', '=', other.id)]).unlink()
        # 1 unit of the company currency: 2 units of `other` on the expense day, 4 on the order day.
        Rate.create({'currency_id': other.id, 'name': '2026-01-01', 'rate': 2.0, 'company_id': self.company.id})
        Rate.create({'currency_id': other.id, 'name': '2026-03-01', 'rate': 4.0, 'company_id': self.company.id})
        pricelist = self.env['product.pricelist'].create({'name': "Liste jour Zz", 'currency_id': other.id})
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id, 'pricelist_id': pricelist.id, 'date_order': '2026-03-05 10:00:00',
            'order_line': [Command.create({'product_id': self.expense_product.id,
                                           'product_uom_qty': 1.0, 'price_unit': 1.0})]})
        order.action_confirm()
        project = self.env['project.project'].create(
            {'name': "Mission jour Zz", 'reinvoiced_sale_order_id': order.id})
        expense = self.expense(100.0, project_id=project.id)
        expense.date = '2026-01-15'
        self.approve(expense)
        line = order.order_line.filtered(lambda l: l.product_id == self.expense_product)
        self.assertAlmostEqual(sum(l.qty_delivered * l.price_unit for l in line), 200.0, places=2,
                               msg="100 at 2 units per unit, not 400 at the later order rate")

    def test_next_invoice_only_takes_what_is_new(self):
        first = self.expense(100.0)
        self.approve(first)
        invoice = self.order._create_invoices()
        invoice.action_post()
        second = self.expense(30.0)
        self.approve(second)
        self.assertEqual(self.line.qty_delivered, 130.0)
        self.assertEqual(self.line.qty_to_invoice, 30.0)
        again = self.order._create_invoices()
        again.action_post()
        self.assertEqual(second.expense_scan_invoice_id, again)
        self.assertEqual(first.expense_scan_invoice_id, invoice)

    def test_posted_by_hand_before_the_invoice_still_counts(self):
        first = self.expense(100.0)
        self.approve(first)
        first.sudo()._expense_scan_post_entries()
        self.assertEqual(first.account_move_id.state, 'posted')
        self.assertEqual(self.line.qty_delivered, 100.0)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertEqual(first.expense_scan_invoice_id, invoice)

    def test_invoice_back_to_draft_releases_the_expenses(self):
        first = self.expense(100.0)
        self.approve(first)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertTrue(first.expense_scan_invoice_id)
        invoice.button_draft()
        self.assertFalse(first.expense_scan_invoice_id)

    def test_nothing_happens_when_the_company_does_not_re_invoice(self):
        self.company.expense_scan_reinvoice = False
        expense = self.expense(100.0)
        self.approve(expense)
        self.assertEqual(self.line.qty_delivered, 0.0)

    def _purchase_tax_20(self):
        tax = self.env['account.tax'].search([
            ('type_tax_use', '=', 'purchase'), ('amount_type', '=', 'percent'), ('amount', '=', 20.0),
            ('company_id', '=', self.company.id)], limit=1)
        if not tax:
            self.skipTest("no 20 % purchase tax")
        return tax

    def test_a_price_included_tax_made_for_the_test_leaves_out_the_vat_whatever_the_chart(self):
        """The same rule with a tax built here, so that it runs on a database without a chart of accounts."""
        self.base('cost')
        vat_account = self.env['account.account'].create({
            'name': "TVA deductible Zz", 'code': 'ZZ4456', 'account_type': 'asset_current',
            'company_ids': [Command.set(self.company.ids)]})
        lines = lambda: [Command.create({'repartition_type': 'base', 'factor_percent': 100.0}),
                         Command.create({'repartition_type': 'tax', 'factor_percent': 100.0,
                                         'account_id': vat_account.id})]
        tax = self.env['account.tax'].create({
            'name': "TVA test Zz 20", 'amount_type': 'percent', 'amount': 20.0,
            'type_tax_use': 'purchase', 'price_include_override': 'tax_included',
            'company_id': self.company.id,
            'invoice_repartition_line_ids': lines(), 'refund_repartition_line_ids': lines()})
        expense = self.expense(120.0, tax_ids=[Command.set(tax.ids)])
        self.assertAlmostEqual(expense.tax_amount, 20.0, places=2)
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, 100.0, places=2)

    def test_the_amount_re_invoiced_leaves_out_the_vat_the_company_recovers(self):
        """The VAT is recovered by the company: the customer is charged the cost, then his own VAT."""
        self.base('cost')
        expense = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.assertEqual(expense.expense_scan_reinvoiced_amount, expense.total_amount - expense.tax_amount)
        self.assertGreater(expense.tax_amount, 0.0)
        self.approve(expense)
        self.assertEqual(self.line.qty_delivered, expense.total_amount - expense.tax_amount)
        self.assertLess(self.line.qty_delivered, 120.0)

    def test_the_amount_re_invoiced_is_the_whole_amount_without_vat(self):
        """No tax on the expense (train, plane without recoverable VAT): the cost is the whole amount."""
        expense = self.expense(92.51, tax_ids=[Command.clear()])
        self.assertEqual(expense.tax_amount, 0.0)
        self.assertEqual(expense.expense_scan_reinvoiced_amount, 92.51)
        self.approve(expense)
        self.assertEqual(self.line.qty_delivered, 92.51)

    def test_an_invoice_covers_and_posts_an_expense_with_recoverable_vat(self):
        """The line bills the cost without the VAT: the invoice still reserves and posts the expense.

        The expenses an invoice covers are counted on the same base as the line, not on their amount
        incl. tax, which is higher than the line and would leave the expense out of its invoice.
        """
        self.base('cost')
        expense = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(expense)
        cost = expense.total_amount - expense.tax_amount
        self.assertEqual(self.line.qty_delivered, cost)
        invoice = self.order._create_invoices()
        self.assertEqual(expense.expense_scan_invoice_id, invoice, "the draft invoice reserves the expense")
        invoice.action_post()
        self.assertEqual(self.line.qty_invoiced, cost)
        self.assertEqual(expense.expense_scan_invoice_id, invoice)
        self.assertEqual(expense.account_move_id.state, 'posted', "the invoice posts the expense it covers")

    def test_an_invoice_covers_expenses_with_and_without_vat_together(self):
        """A hotel with VAT and a train ticket without: one invoice covers both, at their cost."""
        self.base('cost')
        hotel = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        train = self.expense(92.51, tax_ids=[Command.clear()])
        self.approve(hotel | train)
        self.assertEqual(self.line.qty_delivered, hotel.total_amount - hotel.tax_amount + 92.51)
        invoice = self.order._create_invoices()
        self.assertEqual((hotel | train).expense_scan_invoice_id, invoice)
        invoice.action_post()
        self.assertEqual((hotel | train).account_move_id.mapped('state'), ['posted'] * len((hotel | train).account_move_id))
        self.assertEqual(len((hotel | train).account_move_id), 2)

    def test_the_next_invoice_covers_a_new_expense_with_recoverable_vat(self):
        self.base('cost')
        first = self.expense(60.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(first)
        invoice = self.order._create_invoices()
        invoice.action_post()
        second = self.expense(36.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(second)
        self.assertEqual(self.line.qty_to_invoice, second.total_amount - second.tax_amount)
        again = self.order._create_invoices()
        again.action_post()
        self.assertEqual(first.expense_scan_invoice_id, invoice)
        self.assertEqual(second.expense_scan_invoice_id, again, "covered by the next invoice")

    def test_existing_price_is_respected(self):
        self.line.price_unit = 2.0
        expense = self.expense(100.0)
        self.approve(expense)
        self.assertEqual(self.line.product_uom_qty, 50.0)

    def test_line_added_when_the_order_has_none(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [Command.create({'product_id': self.service.id, 'product_uom_qty': 5.0})],
        })
        order.action_confirm()
        project = self.env['project.project'].create({
            'name': "Sans ligne de frais", 'reinvoiced_sale_order_id': order.id})
        expense = self.expense(70.0, project_id=project.id)
        self.approve(expense)
        added = order.order_line.filtered(lambda l: l.product_id.can_be_expensed)
        self.assertEqual(len(added), 1)
        self.assertEqual(added.product_uom_qty, 70.0)

    # ------------------------------------------------------------------

    def test_list_toggle(self):
        expense = self.expense(25.0, mode='none', submit=False)
        expense.action_expense_scan_set_reinvoice('project')
        self.assertEqual(expense.reinvoice_mode, 'project')
        self.assertEqual(expense.project_id, self.project)
        expense.action_expense_scan_set_reinvoice('none')
        self.assertEqual(expense.reinvoice_mode, 'none')
        expense.action_expense_scan_set_reinvoice('todo')
        self.assertEqual(expense.reinvoice_mode, 'todo')
        self.assertEqual(expense.project_id, self.project, "the loop can come back to yes")

    def test_list_toggle_loops_through_the_three_answers(self):
        """To decide, no, yes, to decide... A click without a choice moves on."""
        expense = self.expense(25.0, mode='none', submit=False)
        seen = []
        for _click in range(4):
            expense.action_expense_scan_set_reinvoice()
            seen.append(expense.reinvoice_mode)
        self.assertEqual(seen, ['project', 'todo', 'none', 'project'])

    def test_an_approved_expense_stays_decided_in_the_loop(self):
        expense = self.expense(25.0)
        self.approve(expense)
        seen = []
        for _click in range(3):
            expense.action_expense_scan_set_reinvoice()
            seen.append(expense.reinvoice_mode)
        self.assertEqual(seen, ['none', 'project', 'none'])
        with self.assertRaises(UserError):
            expense.action_expense_scan_set_reinvoice('todo')

    def test_a_selection_takes_one_answer_and_leaves_the_ones_that_cannot(self):
        with_project = self.expense(20.0, mode='none', submit=False)
        lost = self.expense(30.0, mode='todo', submit=False)  # no mission at its date
        result = (with_project | lost).action_expense_scan_set_reinvoice_many('project')
        self.assertEqual(result['done'], 1)
        self.assertEqual(len(result['left']), 1)
        self.assertEqual(with_project.reinvoice_mode, 'project')
        self.assertEqual(lost.reinvoice_mode, 'todo')
        result = (with_project | lost).action_expense_scan_set_reinvoice_many('none')
        self.assertEqual(result['done'], 2)

    def test_re_invoiced_amount_for_the_list_total(self):
        kept = self.expense(40.0, mode='none', submit=False)
        billed = self.expense(60.0, submit=False)
        self.assertEqual(kept.expense_scan_reinvoiced_amount, 0.0)
        self.assertEqual(billed.expense_scan_reinvoiced_amount, 60.0)

    def test_pay_the_employee_in_one_go(self):
        approved = self.expense(40.0, mode='none')
        invoiced = self.expense(60.0)
        self.approve(approved | invoiced)
        self.order._create_invoices().action_post()
        self.assertTrue(invoiced.expense_scan_posted)
        self.assertFalse(approved.expense_scan_posted)
        action = (approved | invoiced).sudo().action_expense_scan_pay()
        self.assertTrue(approved.expense_scan_posted, "the approved one is posted on the way")
        self.assertEqual(action['res_model'], 'account.payment.register')
        self.assertTrue(action['context'].get('default_group_payment'))

    def test_unapprove_takes_an_approval_back(self):
        first, second = self.expense(100.0), self.expense(40.0)
        self.approve(first | second)
        self.assertEqual(self.line.qty_delivered, 140.0)
        second.sudo().action_expense_scan_unapprove()
        self.assertEqual(second.state, 'submitted')
        self.assertEqual(second.approval_state, 'submitted')
        self.assertEqual(self.line.qty_delivered, 100.0,
                         "the unapproved expense leaves the line; the line does not grow back until all are settled")
        self.approve(second)
        self.assertEqual(self.line.qty_delivered, 140.0)

    def test_a_posted_approval_cannot_be_taken_back(self):
        """Posted entry: the expense stays approved and on the line, whatever the Odoo version."""
        first = self.expense(100.0)
        self.approve(first)
        move = first.sudo().account_move_id
        if move.state == 'draft':
            move.action_post()
        self.assertEqual(move.state, 'posted')
        with self.assertRaises(UserError):
            first.sudo().action_expense_scan_unapprove()
        self.assertEqual(first.sudo().account_move_id, move)
        self.assertEqual(self.line.qty_delivered, 100.0)

    def test_only_an_approval_can_be_taken_back(self):
        waiting = self.expense(10.0)
        with self.assertRaises(UserError):
            waiting.sudo().action_expense_scan_unapprove()

    def test_an_expense_on_a_draft_invoice_cannot_change(self):
        first = self.expense(100.0)
        self.approve(first)
        invoice = self.order._create_invoices()
        self.assertEqual(first.expense_scan_invoice_id, invoice)
        with self.assertRaises(UserError):
            first.action_expense_scan_set_reinvoice('none')
        with self.assertRaises(UserError):
            first.write({'reinvoice_mode': 'none'})
        with self.assertRaises(UserError):
            first.sudo().action_expense_scan_unapprove()
        with self.assertRaises(UserError):
            first.sudo().write({'total_amount_currency': 5.0})
        with self.assertRaises(UserError):
            first.sudo().action_reset()
        # The way out: delete the draft, change the expense, invoice again.
        invoice.unlink()
        self.assertFalse(first.expense_scan_invoice_id)
        first.action_expense_scan_set_reinvoice('none')
        self.assertEqual(first.reinvoice_mode, 'none')
        self.assertEqual(self.line.qty_delivered, 0.0)

    def test_an_expense_on_a_posted_invoice_cannot_go_back_to_draft(self):
        first = self.expense(100.0)
        self.approve(first)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertTrue(first.expense_scan_invoice_id)
        with self.assertRaises(UserError):
            first.sudo().action_reset()
        with self.assertRaises(UserError):
            first.sudo()._do_reset_approval()
        # The way out: cancel the invoice, which gives the expense back.
        invoice.button_draft()
        self.assertFalse(first.expense_scan_invoice_id)
        first.sudo().account_move_id.button_draft()
        first.sudo().account_move_id.button_cancel()
        first.sudo().action_reset()
        self.assertEqual(first.state, 'draft')
        first.action_expense_scan_set_reinvoice('none')
        self.assertEqual(first.reinvoice_mode, 'none')

    def test_the_create_invoice_button_warns_about_waiting_expenses(self):
        action = self.env.ref('sale.action_view_sale_advance_payment_inv')
        Expense = self.env['hr.expense']
        self.assertFalse(Expense.expense_scan_order_warning(self.order.id, action.id))
        waiting = self.expense(30.0)
        warning = Expense.expense_scan_order_warning(self.order.id, action.id)
        self.assertTrue(warning)
        self.assertIn('1', warning)
        self.assertFalse(Expense.expense_scan_order_warning(self.order.id, action.id + 1),
                         "only the button that creates invoices")
        self.approve(waiting)
        self.assertFalse(Expense.expense_scan_order_warning(self.order.id, action.id))

    # -- Without a project there is nothing to decide -------------------------------------------

    def bare_expense(self, **values):
        return self.env['hr.expense'].create(dict({
            'name': "Sans projet", 'employee_id': self.employee.id, 'product_id': self.category.id,
            'total_amount_currency': 20.0}, **values))

    def test_an_expense_without_a_project_is_not_re_invoiced_and_nothing_blocks_it(self):
        expense = self.bare_expense()
        self.assertEqual(expense.reinvoice_mode, 'none')
        expense.action_submit()
        self.approve(expense)
        self.assertEqual(expense.approval_state, 'approved')
        self.assertFalse(expense.expense_scan_todo_pending)

    def test_an_expense_created_with_a_project_still_has_to_be_decided(self):
        self.assertEqual(self.bare_expense(project_id=self.project.id).reinvoice_mode, 'todo')
        by_default = self.env['hr.expense'].with_context(
            default_project_id=self.project.id).create({
                'name': "Projet par défaut", 'employee_id': self.employee.id,
                'product_id': self.category.id, 'total_amount_currency': 5.0})
        self.assertEqual(by_default.reinvoice_mode, 'todo')

    def test_an_explicit_answer_is_kept(self):
        self.assertEqual(self.bare_expense(reinvoice_mode='todo').reinvoice_mode, 'todo')
        self.assertEqual(self.bare_expense(project_id=self.project.id, reinvoice_mode='none').reinvoice_mode, 'none')

    def test_leaving_the_project_ends_the_re_invoicing(self):
        expense = self.expense(30.0, submit=False)
        self.assertEqual(expense.reinvoice_mode, 'project')
        expense.project_id = False
        self.assertEqual(expense.reinvoice_mode, 'none')

    def test_choosing_a_project_by_hand_says_yes_and_removing_it_says_no(self):
        expense = self.env['hr.expense'].new({
            'employee_id': self.employee.id, 'product_id': self.category.id})
        self.assertEqual(expense.reinvoice_mode, 'none')
        expense.project_id = self.project
        expense._onchange_expense_scan_project()
        self.assertEqual(expense.reinvoice_mode, 'project')
        expense.project_id = False
        expense._onchange_expense_scan_project()
        self.assertEqual(expense.reinvoice_mode, 'none')

    def test_a_no_given_to_an_expense_that_has_a_project_is_kept_when_the_project_changes(self):
        saved = self.expense(30.0, mode='none', submit=False)
        other = self.env['project.project'].create({'name': "Autre mission"})
        edited = saved.new({'project_id': other.id, 'reinvoice_mode': 'none'}, origin=saved)
        edited._onchange_expense_scan_project()
        self.assertEqual(edited.reinvoice_mode, 'none')

    def test_the_toggle_of_an_expense_without_a_project_goes_to_yes(self):
        expense = self.bare_expense()
        self.assertEqual(expense._expense_scan_next_reinvoice(), 'project')
        with self.assertRaises(UserError):
            expense.action_expense_scan_set_reinvoice()  # no mission at its date

    def test_the_scan_says_yes_to_the_project_it_finds_for_an_expense_without_one(self):
        receipt = reading("BRASSERIE\nTOTAL 11,00 EUR")
        bare = self.bare_expense()
        with patch.object(type(bare), '_expense_scan_find_project', return_value=self.project):
            values = bare._expense_scan_field_values(receipt, bare.company_id)
        self.assertEqual(values['project_id'], self.project.id)
        self.assertEqual(values['reinvoice_mode'], 'project')
        # A "No" the employee gave to an expense that has a project is theirs.
        kept = self.expense(10.0, mode='none', submit=False)
        with patch.object(type(kept), '_expense_scan_find_project', return_value=self.project):
            values = kept._expense_scan_field_values(receipt, kept.company_id)
        self.assertEqual(values['reinvoice_mode'], 'none')

    def test_the_scan_does_not_ask_to_decide_when_no_project_is_found(self):
        bare = self.bare_expense()
        with patch.object(type(bare), '_expense_scan_store_image', autospec=True, return_value={}):
            bare.with_context(lang='en_US')._expense_scan_apply(
                reading("BRASSERIE\nTOTAL 11,00 EUR"), self.env['ir.attachment'])
        self.assertNotIn('reinvoice', (bare.expense_scan_todo_codes or '').split(','))
        self.assertEqual(bare.reinvoice_mode, 'none')

    def test_the_update_closes_the_open_question_of_expenses_without_a_project(self):
        waiting = self.bare_expense(reinvoice_mode='todo')
        with_project = self.bare_expense(project_id=self.project.id)
        _migration('19.0.2.14.0', 'post-migrate.py').migrate(self.env.cr, '19.0.2.13.0')
        waiting.invalidate_recordset()
        with_project.invalidate_recordset()
        self.assertEqual(waiting.reinvoice_mode, 'none')
        self.assertEqual(with_project.reinvoice_mode, 'todo')

    def test_list_toggle_needs_a_project(self):
        expense = self.expense(25.0, mode='todo', submit=False)
        with self.assertRaises(UserError):
            expense.action_expense_scan_set_reinvoice('project')

    def test_budget_figures(self):
        self.project.expense_scan_budget = 300.0
        approved, waiting = self.expense(100.0), self.expense(50.0)
        self.approve(approved)
        project = self.project
        project.invalidate_recordset()
        self.assertEqual(project.expense_scan_spent, 100.0)
        self.assertEqual(project.expense_scan_waiting, 50.0)
        self.assertEqual(project.expense_scan_left, 150.0)
        self.assertAlmostEqual(project.expense_scan_progress, 50.0)
        self.assertFalse(project.expense_scan_over_budget)
        self.expense(200.0)
        project.invalidate_recordset()
        self.assertTrue(project.expense_scan_over_budget)
        self.assertEqual(project.expense_scan_held_back, 2)

    # ------------------------------------------------------------------
    # Review of 03/10/2026
    # ------------------------------------------------------------------

    def _internal_user(self, name="Interne"):
        return self.env['res.users'].create({
            'name': name, 'login': '%s@example.com' % name.lower(),
            'group_ids': [Command.set([self.env.ref('base.group_user').id])]})

    def test_the_line_added_by_the_module_keeps_the_order_tax(self):
        """The expenses are billed at their cost, then the order's VAT applies on it."""
        tax = self.env['account.tax'].create({'name': "TVA ligne frais", 'amount': 20.0, 'type_tax_use': 'sale'})
        # The product the module puts on a new line: the first expense product of the base.
        self.env['hr.expense']._expense_scan_line_product(self.env.company).taxes_id = [Command.set(tax.ids)]
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [Command.create({'product_id': self.service.id, 'product_uom_qty': 5.0})],
        })
        order.action_confirm()
        project = self.env['project.project'].create({'name': "Avec taxe", 'reinvoiced_sale_order_id': order.id})
        self.approve(self.expense(70.0, project_id=project.id))
        added = order.order_line.filtered(lambda l: l.product_id.can_be_expensed)
        self.assertEqual(len(added), 1)
        self.assertEqual(added.tax_ids, tax, "the order's own VAT applies as on any line")
        self.assertEqual(added.product_uom_qty, 70.0)
        if self.env['hr.expense']._expense_scan_sets_delivered(added):
            self.assertEqual(added.qty_delivered, 70.0, "ready to invoice at once")

    def test_a_credit_note_for_the_whole_invoice_gives_the_expenses_back(self):
        first = self.expense(100.0)
        self.approve(first)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertEqual(first.expense_scan_invoice_id, invoice)
        self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids).create({
                'journal_id': invoice.journal_id.id}).refund_moves()
        refund = invoice.reversal_move_ids
        self.assertTrue(refund)
        refund.action_post()
        self.assertFalse(first.expense_scan_invoice_id, "free to be invoiced again")

    def test_only_the_invoicing_sets_the_invoice_of_an_expense(self):
        first = self.expense(100.0)
        self.approve(first)
        invoice = self.order._create_invoices()
        user = self._internal_user()
        with self.assertRaises(AccessError):
            first.with_user(user).write({'expense_scan_invoice_id': False})
        with self.assertRaises(AccessError):
            self.env['hr.expense'].with_user(user).create({
                'name': "Frais", 'employee_id': self.employee.id, 'product_id': self.category.id,
                'total_amount_currency': 5.0, 'expense_scan_invoice_id': invoice.id})

    def test_a_context_flag_from_a_client_does_not_open_the_lock(self):
        first = self.expense(100.0)
        self.approve(first)
        self.order._create_invoices()
        user = self._internal_user()
        try:
            first.with_user(user).with_context(expense_scan_free=True).write({'total_amount_currency': 1.0})
        except (UserError, AccessError):
            pass
        else:
            self.fail("the lock must hold")

    def test_only_accountants_reimburse(self):
        first = self.expense(40.0, mode='none')
        self.approve(first)
        with self.assertRaises(AccessError):
            first.with_user(self._internal_user()).action_expense_scan_pay()

    def test_the_date_of_an_invoiced_expense_is_locked(self):
        first = self.expense(100.0)
        self.approve(first)
        self.order._create_invoices()
        with self.assertRaises(UserError):
            first.write({'date': '2031-01-01'})

    def test_an_employee_links_only_the_projects_they_are_assigned_to(self):
        user = self._internal_user("Lea")
        employee = self.env['hr.employee'].create({'name': "Lea Affectee", 'user_id': user.id})
        expense = self.env['hr.expense'].create({
            'name': "Frais", 'employee_id': employee.id, 'product_id': self.category.id,
            'total_amount_currency': 10.0})
        with self.assertRaises(ValidationError):
            expense.with_user(user).write({'project_id': self.project.id})
        # A project manager assigns her to a task of the project: she can link it.
        self.env['project.task'].create({
            'name': "Tache", 'project_id': self.project.id, 'user_ids': [Command.set(user.ids)]})
        expense.with_user(user).write({'project_id': self.project.id})
        self.assertEqual(expense.project_id, self.project)

    def test_the_default_invoice_of_the_context_is_refused_too(self):
        first = self.expense(100.0)
        self.approve(first)
        invoice = self.order._create_invoices()
        with self.assertRaises(AccessError):
            self.env['hr.expense'].with_user(self._internal_user("Defaut")).with_context(
                default_expense_scan_invoice_id=invoice.id).create({
                    'name': "Frais", 'employee_id': self.employee.id, 'product_id': self.category.id,
                    'total_amount_currency': 5.0})

    def test_a_scan_does_not_rewrite_an_approved_expense(self):
        first = self.expense(100.0)
        self.approve(first)
        with self.assertRaises(UserError):
            first.with_user(self.env.ref('base.user_admin')).action_expense_scan_rescan()

    def test_the_batch_reset_leaves_the_invoiced_expenses_alone(self):
        invoiced, free = self.expense(100.0), self.expense(40.0, mode='none')
        self.approve(invoiced | free)
        self.order._create_invoices()
        (invoiced | free).sudo().action_expense_scan_reset_batch()
        self.assertEqual(invoiced.state, 'approved')
        self.assertEqual(free.state, 'draft')

    def _mixed_invoice(self):
        first = self.expense(100.0)
        self.approve(first)
        self.order.order_line.filtered(lambda l: l.product_id == self.service).qty_delivered = 4.0
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertEqual(first.expense_scan_invoice_id, invoice)
        self.env['account.move.reversal'].with_context(
            active_model='account.move', active_ids=invoice.ids).create({
                'journal_id': invoice.journal_id.id}).refund_moves()
        return first, invoice, invoice.reversal_move_ids

    def test_a_credit_note_of_the_expense_line_alone_gives_the_expenses_back(self):
        first, invoice, refund = self._mixed_invoice()
        refund.invoice_line_ids.filtered(lambda l: l.product_id == self.service).unlink()
        refund.action_post()
        self.assertFalse(first.expense_scan_invoice_id)
        self.assertEqual(self.line.qty_to_invoice, 100.0, "the line is to invoice again")

    def test_a_credit_note_no_longer_posted_puts_the_expenses_back(self):
        first, invoice, refund = self._mixed_invoice()
        refund.action_post()
        self.assertFalse(first.expense_scan_invoice_id)
        for leave_posted in ('button_draft', 'button_cancel'):
            refund.button_draft()
            self.assertEqual(first.expense_scan_invoice_id, invoice)
            self.assertEqual(first.expense_scan_invoiced_amount, 100.0)
            if leave_posted == 'button_cancel':
                refund.button_cancel()
                self.assertEqual(first.expense_scan_invoice_id, invoice)
                break
            refund.action_post()
            self.assertFalse(first.expense_scan_invoice_id)
        self.assertEqual(self.line.qty_to_invoice, 0.0, "nothing to invoice twice")

    def test_a_credit_note_is_kept_while_its_expenses_are_on_another_invoice(self):
        first, invoice, refund = self._mixed_invoice()
        refund.action_post()
        again = self.order._create_invoices()
        self.assertEqual(first.expense_scan_invoice_id, again)
        with self.assertRaises(UserError):
            refund.button_draft()
        self.assertEqual(refund.state, 'posted')
        self.assertEqual(first.expense_scan_invoice_id, again)
        again.button_cancel()
        refund.button_draft()
        self.assertEqual(first.expense_scan_invoice_id, invoice)

    def test_an_invoice_taken_back_after_its_credit_note_keeps_nothing(self):
        first, invoice, refund = self._mixed_invoice()
        refund.action_post()
        invoice.button_draft()
        refund.button_draft()
        self.assertFalse(first.expense_scan_invoice_id)

    def test_a_credit_note_of_the_service_alone_keeps_the_expenses_invoiced(self):
        first, invoice, refund = self._mixed_invoice()
        refund.invoice_line_ids.filtered(lambda l: l.product_id == self.expense_product).unlink()
        refund.action_post()
        self.assertEqual(first.expense_scan_invoice_id, invoice)

    def _partial(self, refund, quantity):
        """The draft credit note takes back ``quantity`` of the expense line only."""
        refund.invoice_line_ids.filtered(lambda l: l.product_id == self.service).unlink()
        refund.invoice_line_ids.filtered(lambda l: l.product_id == self.expense_product).quantity = quantity
        return refund

    def test_two_credit_notes_of_one_invoice_and_one_of_them_taken_back(self):
        first, invoice, refund = self._mixed_invoice()
        one = self._partial(refund, 40.0)
        one.action_post()
        self.assertEqual(first.expense_scan_invoice_id, invoice, "not all taken back yet")
        two = self._partial(invoice._reverse_moves([{'invoice_date': invoice.invoice_date}]), 60.0)
        two.action_post()
        self.assertFalse(first.expense_scan_invoice_id)
        self.assertEqual(self.line.qty_to_invoice, 100.0)
        for taken_back, left in ((one, 40.0), (two, 60.0)):
            taken_back.button_draft()
            taken_back.button_cancel()
            self.assertEqual(first.expense_scan_invoice_id, invoice)
            self.assertEqual(first.expense_scan_invoiced_amount, 100.0)
            self.assertEqual(self.line.qty_to_invoice, 100.0 - left, "what the other one credits")
            taken_back.button_draft()
            taken_back.action_post()
            self.assertFalse(first.expense_scan_invoice_id)
            self.assertEqual(self.line.qty_to_invoice, 100.0)
        again = self.order._create_invoices()
        self.assertEqual(first.expense_scan_invoice_id, again)
        self.assertEqual(self.line.qty_to_invoice, 0.0)

    def test_a_credit_note_beyond_the_whole_taken_back_one_at_a_time(self):
        first, invoice, refund = self._mixed_invoice()
        whole = self._partial(refund, 100.0)
        whole.action_post()
        extra = self._partial(invoice._reverse_moves([{'invoice_date': invoice.invoice_date}]), 40.0)
        extra.action_post()
        extra.button_draft()
        self.assertFalse(first.expense_scan_invoice_id, "the other one still takes everything back")
        whole.button_draft()
        self.assertEqual(first.expense_scan_invoice_id, invoice)

    # -- edge cases of the amount re-invoiced ---------------------------------------------------

    def _partly_deductible_tax(self):
        """A purchase tax of 20 % of which only 80 % is recovered (fuel): the other 20 % is a cost."""
        base = self._purchase_tax_20()
        closing = base.invoice_repartition_line_ids.filtered(
            lambda l: l.repartition_type == 'tax' and l.use_in_tax_closing)[:1]
        if not closing or not closing.account_id:
            self.skipTest("no VAT account to build a partly deductible tax")
        Line = [Command.create({'repartition_type': 'base', 'factor_percent': 100.0}),
                Command.create({'repartition_type': 'tax', 'factor_percent': 80.0, 'account_id': closing.account_id.id}),
                Command.create({'repartition_type': 'tax', 'factor_percent': 20.0})]
        tax = self.env['account.tax'].create({
            'name': "20 % fuel (80 % deductible)", 'amount_type': 'percent', 'amount': 20.0,
            'type_tax_use': 'purchase', 'company_id': self.company.id,
            'invoice_repartition_line_ids': Line, 'refund_repartition_line_ids': list(Line)})
        shares = tax.invoice_repartition_line_ids.filtered(lambda l: l.repartition_type == 'tax')
        if len(shares.filtered('use_in_tax_closing')) != 1:
            self.skipTest("the database does not mark the 20 % share as outside the tax closing")
        return tax

    def test_the_vat_the_company_cannot_recover_is_charged_to_the_customer(self):
        """Fuel at 80 % deductible: the customer pays the cost and the 20 % of the VAT the company loses."""
        self.base('cost')
        expense = self.expense(120.0, tax_ids=[Command.set(self._partly_deductible_tax().ids)])
        recovered = expense.tax_amount * 0.8
        self.assertGreater(expense.tax_amount, 0.0)
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, 120.0 - recovered, places=2)
        self.assertGreater(expense.expense_scan_reinvoiced_amount, expense.total_amount - expense.tax_amount)
        self.approve(expense)
        self.assertAlmostEqual(self.line.qty_delivered, 120.0 - recovered, places=2)
        invoice = self.order._create_invoices()
        self.assertEqual(expense.expense_scan_invoice_id, invoice, "the invoice covers it on the same base")

    def test_a_tax_written_by_hand_on_a_flat_rate_is_not_taken_off(self):
        """A mileage allowance has no VAT: a tax typed on it (import, API) does not lower the amount re-invoiced."""
        mileage = self.env['product.product'].create({
            'name': "Indemnite kilometrique", 'can_be_expensed': True, 'standard_price': 0.0,
            'expense_scan_no_vat': True})
        expense = self.expense(60.0, product_id=mileage.id)
        expense.tax_ids = [Command.set(self._purchase_tax_20().ids)]
        self.assertEqual(expense.expense_scan_reinvoiced_amount, expense.total_amount)

    def test_a_category_marked_without_vat_after_the_expense_re_invoices_the_whole_amount(self):
        """Ticking the checkbox of the category changes the amount of the expenses already entered."""
        self.base('cost')
        lodging = self.env['product.product'].create({
            'name': "Hebergement Zz", 'can_be_expensed': True, 'standard_price': 0.0})
        expense = self.expense(110.0, product_id=lodging.id,
                               tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.assertLess(expense.expense_scan_reinvoiced_amount, 110.0, "with a tax, the VAT is taken off")
        lodging.expense_scan_no_vat = True
        self.assertEqual(expense.expense_scan_reinvoiced_amount, 110.0,
                         "the VAT cannot be recovered on this category: the customer pays the whole amount")

    def test_a_trip_is_charged_at_the_scale_unless_the_order_fixes_the_price_of_the_km(self):
        """Without a priced line for the category, the amount reimbursed by the scale; with one, its price."""
        km = self.env.ref('uom.product_uom_km')
        mileage = self.env['product.product'].create({
            'name': "Kilometres Zz", 'can_be_expensed': True, 'standard_price': 0.0,
            'uom_id': km.id, 'expense_scan_no_vat': True})
        expense = self.expense(50.0, submit=False, product_id=mileage.id, quantity=100.0)
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, 50.0, places=2)
        self.order.write({'order_line': [Command.create({
            'product_id': mileage.id, 'product_uom_qty': 1.0, 'price_unit': 0.6})]})
        expense.invalidate_recordset()
        expense._compute_expense_scan_reinvoiced_amount()
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, 60.0, places=2,
                               msg="100 km at the 0.60 of the order, not at the 0.50 of the scale")

    def test_an_expense_of_zero_adds_nothing_and_does_not_block_the_line(self):
        zero, normal = self.expense(0.0, submit=False), self.expense(40.0)
        self.assertEqual(zero.expense_scan_reinvoiced_amount, 0.0)
        self.approve(normal)
        self.assertEqual(self.line.qty_delivered, 40.0, "the draft of zero stays out of the line")
        with self.assertRaises(UserError):
            zero.action_submit()

    def test_a_negative_expense_never_takes_the_line_below_zero(self):
        credit, normal = self.expense(-30.0), self.expense(10.0)
        self.approve(credit | normal)
        self.assertGreaterEqual(self.line.qty_delivered, 0.0)
        self.assertGreaterEqual(self.line.product_uom_qty, 0.0)

    def test_an_expense_in_a_foreign_currency_with_vat_is_re_invoiced_in_the_company_currency_base(self):
        self.base('cost')
        usd = self.env.ref('base.USD')
        if usd == self.company.currency_id:
            self.skipTest("the company currency is the dollar")
        if not usd.active:
            usd.active = True
        self.env['res.currency.rate'].create({
            'name': '2026-01-01', 'currency_id': usd.id, 'company_rate': 2.0, 'company_id': self.company.id})
        expense = self.expense(200.0, currency_id=usd.id, date='2026-06-01',
                               tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.assertEqual(expense.currency_id, usd)
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, expense.total_amount - expense.tax_amount, places=2)
        self.assertLess(expense.expense_scan_reinvoiced_amount, expense.total_amount)
        self.approve(expense)
        self.assertAlmostEqual(self.line.qty_delivered, expense.expense_scan_reinvoiced_amount, places=2)

    def test_a_posted_expense_is_re_invoiced_for_what_the_accounting_really_recovered(self):
        """Once the entry is posted, the base follows the VAT lines of the entry, not the estimate."""
        self.base('cost')
        expense = self.expense(120.0, tax_ids=[Command.set(self._partly_deductible_tax().ids)])
        self.approve(expense)
        estimate = expense.expense_scan_reinvoiced_amount
        # Odoo 20 posts the entry made at the approval; Odoo 19 has a method that posts without a wizard.
        if hasattr(expense, '_post_without_wizard'):
            expense.sudo()._post_without_wizard()
        else:
            expense.sudo().account_move_id.action_post()
        self.assertEqual(expense.account_move_id.state, 'posted')
        self.assertAlmostEqual(expense.expense_scan_recoverable_vat, expense.tax_amount * 0.8, places=2)
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, estimate, places=2)
        self.assertAlmostEqual(self.line.qty_delivered, estimate, places=2)

    def test_an_expense_of_another_company_never_lands_on_this_order(self):
        """Two companies of one database: the line of an order is fed by the expenses of its own company only."""
        other = self.env['res.company'].create({'name': "Autre societe Zz"})
        employee = self.env['hr.employee'].with_company(other).create(
            {'name': "Salarie Autre", 'company_id': other.id})
        product = self.env['product.product'].create(
            {'name': "Categorie autre societe", 'can_be_expensed': True, 'standard_price': 0.0,
             'company_id': other.id})
        before = self.line.qty_delivered
        expense = self.env['hr.expense'].with_company(other).create({
            'name': "Frais autre", 'employee_id': employee.id, 'product_id': product.id,
            'total_amount_currency': 77.0, 'reinvoice_mode': 'none', 'company_id': other.id})
        # Approved without the entry: the other company has no chart of accounts to book it on.
        expense.sudo().write({'approval_state': 'approved'})
        self.assertEqual(self.line.qty_delivered, before)
        self.assertEqual(expense.expense_scan_reinvoiced_amount, 0.0)

    # -- people without any Sales right ---------------------------------------------------------

    def _user_with(self, name, groups):
        return self.env['res.users'].create({
            'name': name, 'login': '%s@example.com' % name.lower(),
            'group_ids': [Command.set([self.env.ref(g).id for g in groups])]})

    def test_an_employee_without_sales_rights_submits_a_re_invoiced_expense(self):
        """The employee only needs their expense rights: the order line is fed by the module, not by them."""
        user = self._user_with("Salarie", ['base.group_user'])
        employee = self.env['hr.employee'].create({
            'name': "Salarie Simple", 'user_id': user.id, 'expense_manager_id': self.env.ref('base.user_admin').id})
        self.env['project.task'].create({
            'name': "Tache", 'project_id': self.project.id, 'user_ids': [Command.set(user.ids)]})
        expense = self.env['hr.expense'].with_user(user).create({
            'name': "Taxi client", 'employee_id': employee.id, 'product_id': self.category.id,
            'total_amount_currency': 35.0, 'reinvoice_mode': 'project', 'project_id': self.project.id})
        expense.action_submit()
        self.assertEqual(expense.approval_state, 'submitted')

    def test_an_approver_without_sales_rights_approves_a_re_invoiced_expense(self):
        """Approving moves the order line, whoever approves: the approver has no Sales right of their own."""
        approver = self._user_with("Approbateur", ['base.group_user', 'hr_expense.group_hr_expense_team_approver'])
        employee = self.env['hr.employee'].create({
            'name': "Salarie Valide", 'expense_manager_id': approver.id})
        expense = self.env['hr.expense'].create({
            'name': "Hotel client", 'employee_id': employee.id, 'product_id': self.category.id,
            'total_amount_currency': 80.0, 'reinvoice_mode': 'project', 'project_id': self.project.id})
        expense.action_submit()
        expense.with_user(approver)._do_approve()
        self.assertEqual(expense.approval_state, 'approved')
        self.assertEqual(self.line.qty_delivered, 80.0)

    # -- what the forms say ---------------------------------------------------------------------

    def test_an_employee_with_no_project_is_told_what_to_do(self):
        self.company.expense_scan_limit_projects = True
        user = self._user_with("Sansmission", ['base.group_user'])
        employee = self.env['hr.employee'].create({'name': "Sans Mission", 'user_id': user.id})
        # The hint is read in English whatever the language of the database users.
        expense = self.env['hr.expense'].with_user(user).with_context(lang='en_US').new({
            'name': "Taxi", 'employee_id': employee.id, 'product_id': self.category.id,
            'total_amount_currency': 20.0, 'reinvoice_mode': 'project'})
        self.assertIn("Ask your manager", expense.expense_scan_hint_no_project)
        expense.reinvoice_mode = 'todo'
        self.assertFalse(expense.expense_scan_hint_no_project)

    def test_the_approver_reads_who_is_charged_how_much_and_on_which_order(self):
        approver = self._user_with("Approbateur lisant", ['base.group_user', 'hr_expense.group_hr_expense_team_approver'])
        employee = self.env['hr.employee'].create({'name': "Salarie Lu", 'expense_manager_id': approver.id})
        expense = self.expense(40.0, employee_id=employee.id)
        summary = expense.with_user(approver).expense_scan_reinvoice_summary
        self.assertIn(self.order.name, summary)
        self.assertIn(self.partner.display_name, summary)
        self.assertIn("40", summary)
        none = self.expense(40.0, mode='none', employee_id=employee.id)
        self.assertFalse(none.expense_scan_reinvoice_summary)

    def test_the_list_shows_the_project_and_the_reinvoiced_amount(self):
        arch = self.env['hr.expense'].get_view(
            self.env.ref('hr_expense.hr_expense_view_expenses_analysis_tree').id, 'list')['arch']
        self.assertIn('name="project_id"', arch)
        self.assertIn('name="expense_scan_reinvoiced_amount"', arch)

    # -- base of the re-invoicing: amount paid (default) or without the VAT recovered ----------

    def test_the_default_base_is_the_amount_paid_vat_included(self):
        company = self.env['res.company'].create({'name': "Societe neuve Zz"})
        self.assertEqual(company.expense_scan_reinvoice_base, 'paid')
        settings = self.env['res.config.settings'].create({})
        self.assertEqual(settings.expense_scan_reinvoice_base, self.company.expense_scan_reinvoice_base)

    def test_by_default_the_customer_is_charged_the_amount_paid_vat_included(self):
        """The VAT the company recovers is not taken off: the customer pays the receipt, then his own VAT."""
        expense = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.assertGreater(expense.tax_amount, 0.0)
        self.assertEqual(expense.expense_scan_reinvoiced_amount, 120.0)
        self.approve(expense)
        self.assertEqual(self.line.qty_delivered, 120.0)
        invoice = self.order._create_invoices()
        self.assertEqual(expense.expense_scan_invoice_id, invoice)
        expense_line = invoice.invoice_line_ids.filtered(lambda l: self.line in l.sale_line_ids)
        self.assertAlmostEqual(expense_line.price_subtotal, 120.0, places=2,
                               msg="the invoice line is the amount paid; its own tax comes on top")
        invoice.action_post()
        self.assertEqual(expense.account_move_id.state, 'posted')
        self.assertEqual(expense.expense_scan_reinvoiced_amount, 120.0)

    def test_the_amount_paid_whatever_the_share_of_the_vat_the_company_recovers(self):
        """Fuel at 80 % deductible, a foreign receipt, an entry already posted: the amount paid, each time."""
        fuel = self.expense(120.0, tax_ids=[Command.set(self._partly_deductible_tax().ids)])
        self.assertEqual(fuel.expense_scan_reinvoiced_amount, 120.0)
        self.approve(fuel)
        if hasattr(fuel, '_expense_scan_post_entries'):
            fuel.sudo()._expense_scan_post_entries()
        else:
            fuel.sudo()._post_without_wizard()
        self.assertEqual(fuel.account_move_id.state, 'posted')
        fuel.invalidate_recordset()
        self.assertEqual(fuel.expense_scan_reinvoiced_amount, 120.0)
        self.assertEqual(self.line.qty_delivered, 120.0)

    def test_a_foreign_receipt_with_vat_is_charged_its_amount_paid_in_the_company_currency(self):
        usd = self.env.ref('base.USD')
        if usd == self.company.currency_id:
            usd = self.env.ref('base.CHF')
        usd.active = True
        self.env['res.currency.rate'].create({
            'name': '2026-01-01', 'currency_id': usd.id, 'company_rate': 2.0, 'company_id': self.company.id})
        expense = self.expense(200.0, currency_id=usd.id, date='2026-06-01',
                               tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.assertGreater(expense.tax_amount, 0.0)
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, expense.total_amount, places=2)
        self.approve(expense)
        self.assertAlmostEqual(self.line.qty_delivered, expense.total_amount, places=2)

    def test_both_bases_leave_out_the_expenses_not_re_invoiced(self):
        tax = self._purchase_tax_20()
        for base in ('paid', 'cost'):
            self.base(base)
            kept = self.expense(48.0, mode='none', tax_ids=[Command.set(tax.ids)])
            self.approve(kept)
            self.assertEqual(kept.expense_scan_reinvoiced_amount, 0.0, base)
            self.assertEqual(self.line.qty_delivered, 0.0, base)
            self.assertFalse(self.env['hr.expense']._expense_scan_counted(self.project, self.company, self.order))

    def test_both_bases_keep_the_fixed_price_of_the_km(self):
        km = self.env.ref('uom.product_uom_km')
        mileage = self.env['product.product'].create({
            'name': "Kilometres base Zz", 'can_be_expensed': True, 'standard_price': 0.0,
            'uom_id': km.id, 'expense_scan_no_vat': True})
        self.order.write({'order_line': [Command.create({
            'product_id': mileage.id, 'product_uom_qty': 1.0, 'price_unit': 0.6})]})
        for base in ('paid', 'cost'):
            self.base(base)
            expense = self.expense(50.0, submit=False, product_id=mileage.id, quantity=100.0)
            self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, 60.0, places=2, msg=base)

    def test_changing_the_base_moves_the_amounts_and_the_line_of_the_expenses_not_invoiced(self):
        expense = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(expense)
        self.assertEqual(self.line.qty_delivered, 120.0)
        self.base('cost')
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, 100.0, places=2)
        self.assertAlmostEqual(self.line.qty_delivered, 100.0, places=2, msg="the line follows at once")
        self.base('paid')
        self.assertEqual(expense.expense_scan_reinvoiced_amount, 120.0)
        self.assertEqual(self.line.qty_delivered, 120.0)

    def test_an_invoiced_expense_keeps_the_amount_it_was_invoiced_at(self):
        """Invoiced without the VAT, then the base changes: nothing is billed again for it."""
        tax = self._purchase_tax_20()
        self.base('cost')
        first = self.expense(120.0, tax_ids=[Command.set(tax.ids)])
        self.approve(first)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertAlmostEqual(self.line.qty_invoiced, 100.0, places=2)
        self.base('paid')
        self.assertAlmostEqual(first.expense_scan_reinvoiced_amount, 100.0, places=2)
        self.assertAlmostEqual(first.expense_scan_invoiced_amount, 100.0, places=2)
        self.assertAlmostEqual(self.line.qty_to_invoice, 0.0, places=2, msg="no VAT billed afterwards")
        second = self.expense(60.0, tax_ids=[Command.set(tax.ids)])
        self.approve(second)
        self.assertAlmostEqual(self.line.qty_to_invoice, 60.0, places=2, msg="the new one at the amount paid")
        again = self.order._create_invoices()
        again.action_post()
        self.assertEqual(second.expense_scan_invoice_id, again)
        self.assertEqual(second.expense_scan_reinvoiced_amount, 60.0)
        # Cancelling the invoice gives the expense back, on the base of the day.
        invoice.button_draft()
        invoice.button_cancel()
        self.assertFalse(first.expense_scan_invoice_id)
        self.assertEqual(first.expense_scan_reinvoiced_amount, 120.0)

    def test_deleting_a_draft_invoice_gives_back_the_amount_of_the_day(self):
        self.base('cost')
        expense = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(expense)
        invoice = self.order._create_invoices()
        self.base('paid')
        self.assertAlmostEqual(expense.expense_scan_reinvoiced_amount, 100.0, places=2)
        invoice.unlink()
        self.assertFalse(expense.expense_scan_invoice_id)
        self.assertEqual(expense.expense_scan_reinvoiced_amount, 120.0)
        self.env['hr.expense']._expense_scan_sync_all()
        self.assertEqual(self.line.product_uom_qty, 120.0)

    def _matched_by_hand(self):
        """A draft whose expense line is typed by hand at the amount paid, 651.58, where the module counted
        640.20 without the VAT recovered: a train without VAT and a hotel with 11.38 of VAT."""
        self.base('cost')
        train = self.expense(583.30, tax_ids=[Command.clear()])
        hotel = self.expense(68.28, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(train | hotel)
        self.assertAlmostEqual(self.line.product_uom_qty, 640.20, places=2)
        invoice = self.order._create_invoices()
        self.assertEqual((train | hotel).expense_scan_invoice_id, invoice)
        self.line.product_uom_qty = 651.58
        if self.line.qty_delivered_method == 'manual':
            self.line.qty_delivered = 651.58
        invoice_line = invoice.invoice_line_ids.filtered(lambda l: self.line in l.sale_line_ids)
        invoice.write({'invoice_line_ids': [Command.update(invoice_line.id, {'quantity': 651.58})]})
        self.assertAlmostEqual(self.line.qty_invoiced, 651.58, places=2)
        return train, hotel, invoice

    def test_a_draft_matched_by_hand_keeps_its_figure_when_posted(self):
        """The case of the update: the draft was made and matched by hand on the old base, it is posted on
        the new one. The order line stays at the figure typed, the expenses are covered at the amount paid."""
        train, hotel, invoice = self._matched_by_hand()
        self.base('paid')
        self.assertAlmostEqual(self.line.product_uom_qty, 651.58, places=2, msg="never below the invoiced")
        self.assertAlmostEqual(hotel.expense_scan_reinvoiced_amount, 56.90, places=2,
                               msg="still the amount the draft reserved it at")
        invoice.action_post()
        self.assertEqual(invoice.state, 'posted')
        self.assertAlmostEqual(self.line.product_uom_qty, 651.58, places=2,
                               msg="the order line is not taken back to 640.20")
        self.assertAlmostEqual(self.line.qty_invoiced, 651.58, places=2)
        self.assertAlmostEqual(self.line.qty_to_invoice, 0.0, places=2)
        self.assertEqual((train | hotel).expense_scan_invoice_id, invoice, "both are covered")
        self.assertEqual((train | hotel).account_move_id.mapped('state'), ['posted'] * len((train | hotel).account_move_id))
        self.assertEqual(len((train | hotel).account_move_id), 2)
        self.assertEqual(hotel.expense_scan_reinvoiced_amount, 68.28, "covered at the amount paid")
        self.env['hr.expense']._expense_scan_sync_all()
        self.assertAlmostEqual(self.line.product_uom_qty, 651.58, places=2)
        # A new expense is billed in full on top.
        third = self.expense(50.0, tax_ids=[Command.clear()])
        self.approve(third)
        self.assertAlmostEqual(self.line.product_uom_qty, 701.58, places=2)
        self.assertAlmostEqual(self.line.qty_to_invoice, 50.0, places=2)
        # The client sheet of the invoice adds up to its line.
        lines, header = self._client_lines(train | hotel)
        invoice_line = invoice.invoice_line_ids.filtered(lambda l: self.line in l.sale_line_ids)
        self.assertAlmostEqual(header['total_ht'], invoice_line.price_subtotal, places=2)

    def test_a_draft_matched_by_hand_on_the_same_base_keeps_its_figure_when_posted(self):
        train, hotel, invoice = self._matched_by_hand()
        invoice.action_post()
        self.assertAlmostEqual(self.line.product_uom_qty, 651.58, places=2)
        self.assertAlmostEqual(self.line.qty_to_invoice, 0.0, places=2)
        self.assertEqual((train | hotel).expense_scan_invoice_id, invoice)
        self.assertEqual((train | hotel).account_move_id.mapped('state'), ['posted'] * len((train | hotel).account_move_id))
        self.assertEqual(len((train | hotel).account_move_id), 2)
        self.env['hr.expense']._expense_scan_sync_all()
        self.assertAlmostEqual(self.line.product_uom_qty, 651.58, places=2)

    def test_a_draft_left_as_it_was_on_the_old_base_still_covers_its_expenses(self):
        """Made without the VAT recovered, posted after the base turned to the amount paid, not matched:
        the expenses stay covered at the amount reserved, the line at what the invoice bills."""
        self.base('cost')
        train = self.expense(583.30, tax_ids=[Command.clear()])
        hotel = self.expense(68.28, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(train | hotel)
        invoice = self.order._create_invoices()
        self.base('paid')
        invoice.action_post()
        self.assertEqual((train | hotel).expense_scan_invoice_id, invoice)
        self.assertEqual((train | hotel).account_move_id.mapped('state'), ['posted'] * len((train | hotel).account_move_id))
        self.assertEqual(len((train | hotel).account_move_id), 2)
        self.assertAlmostEqual(hotel.expense_scan_reinvoiced_amount, 56.90, places=2)
        self.assertAlmostEqual(self.line.product_uom_qty, 640.20, places=2)
        self.assertAlmostEqual(self.line.qty_to_invoice, 0.0, places=2)

    def test_on_the_amount_paid_the_module_gives_the_figure_typed_by_hand(self):
        self.base('paid')
        train = self.expense(583.30, tax_ids=[Command.clear()])
        hotel = self.expense(68.28, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(train | hotel)
        self.assertAlmostEqual(self.line.product_uom_qty, 651.58, places=2)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertEqual((train | hotel).expense_scan_invoice_id, invoice)
        self.assertAlmostEqual(self.line.qty_invoiced, 651.58, places=2)

    # -- the client sheet says what the line bills ---------------------------------------------

    def _client_lines(self, expenses):
        Sheet = self.env['expense.scan.sheet'].with_context(expense_scan_sheet_kind='client')
        lines = Sheet._lines(expenses)
        return lines, Sheet._header(expenses, lines)

    def test_the_client_sheet_shows_the_amount_paid_as_what_is_re_invoiced(self):
        hotel = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        train = self.expense(30.0, tax_ids=[Command.clear()])
        self.approve(hotel | train)
        lines, header = self._client_lines(hotel | train)
        line = next(l for l in lines if l['expense'] == hotel)
        self.assertEqual((line['total_ht'], line['total_tva'], line['total_ttc'], line['taux_tva']),
                         (120.0, 0.0, 120.0, 0.0), "re-invoiced as paid: no VAT taken off")
        self.assertTrue(header['client'])
        self.assertAlmostEqual(header['total_ht'], self.line.qty_delivered, places=2)
        self.assertEqual([row['total_ht'] for row in header['vat_rows']], [150.0])
        # The internal sheet still gives the VAT of the receipt.
        internal = self.env['expense.scan.sheet'].with_context(expense_scan_sheet_kind='internal')._lines(hotel)[0]
        self.assertAlmostEqual(internal['total_ht'], 100.0, places=2)
        self.assertAlmostEqual(internal['total_tva'], 20.0, places=2)
        self.assertEqual(internal['taux_tva'], 0.2)
        # The dialog says the same total.
        wizard = self.env['expense.scan.sheet.wizard'].create({
            'expense_ids': [Command.set((hotel | train).ids)], 'scope': 'reinvoice'})
        self.assertIn("150", wizard.selected_summary)

    def test_the_client_sheet_on_the_base_without_the_vat_recovered(self):
        self.base('cost')
        hotel = self.expense(120.0, tax_ids=[Command.set(self._purchase_tax_20().ids)])
        self.approve(hotel)
        lines, header = self._client_lines(hotel)
        self.assertAlmostEqual(lines[0]['total_ht'], 100.0, places=2)
        self.assertAlmostEqual(lines[0]['total_tva'], 20.0, places=2)
        self.assertAlmostEqual(lines[0]['total_ttc'], 120.0, places=2)
        self.assertAlmostEqual(header['total_ht'], self.line.qty_delivered, places=2)

    # -- update to 3.10.0 ------------------------------------------------------------------------

    def test_the_update_recomputes_the_free_expenses_and_leaves_the_invoiced_ones(self):
        """Before 3.10.0 every amount was stored without the VAT recovered, and there was no amount invoiced."""
        tax = self._purchase_tax_20()
        self.base('cost')
        invoiced = self.expense(120.0, tax_ids=[Command.set(tax.ids)])
        self.approve(invoiced)
        invoice = self.order._create_invoices()
        free = self.expense(60.0, tax_ids=[Command.set(tax.ids)])
        self.env.flush_all()
        # The state of a database in 3.9.7.
        self.env.cr.execute("UPDATE res_company SET expense_scan_reinvoice_base = 'paid'")
        self.env.cr.execute(
            "UPDATE hr_expense SET expense_scan_invoiced_amount = NULL WHERE id IN %s",
            [(invoiced.id, free.id)])
        self.env.invalidate_all()
        self.assertAlmostEqual(free.expense_scan_reinvoiced_amount, 50.0, places=2)
        with self.assertLogs('expense_scan_migration_3_10_0', 'INFO') as logs:
            _migration('3.10.0', 'pre-migrate.py').migrate(self.env.cr, '19.0.3.9.7')
            self.env.invalidate_all()
            _migration('3.10.0', 'post-migrate.py').migrate(self.env.cr, '19.0.3.9.7')
        self.env.invalidate_all()
        self.assertEqual(free.expense_scan_reinvoiced_amount, 60.0, "recomputed on the amount paid")
        self.assertAlmostEqual(invoiced.expense_scan_reinvoiced_amount, 100.0, places=2, msg="left as invoiced")
        self.assertAlmostEqual(invoiced.expense_scan_invoiced_amount, 100.0, places=2)
        self.assertEqual(invoiced.expense_scan_invoice_id, invoice)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("expense_scan 3.10.0: expense %s (" % invoiced.id, logs.output[0])
        self.assertIn("kept at 100.0 instead of 120.0", logs.output[0])
        self.assertIn("(draft)", logs.output[0])
        self.assertNotIn(self.employee.name, logs.output[0])

    # ------------------------------------------------------------------
    # One way to re-invoice an expense, never both
    # ------------------------------------------------------------------

    def _reinvoiceable(self, **values):
        """An expense that Odoo could re-invoice on a line of its own ("Customer to Reinvoice")."""
        if 'sale_order_id' not in self.env['hr.expense']._fields:
            self.skipTest("sale_expense is not installed")
        self.category.reinvoice_policy = 'cost'
        expense = self.expense(100.0, **values)
        self.approve(expense)
        return expense

    def _odoo_lines(self):
        return self.order.order_line.filtered(lambda l: l.product_id == self.category and l.qty_to_invoice)

    def test_posting_after_the_invoice_adds_no_order_line(self):
        """"Customer to Reinvoice" left on a project expense (older data, import, RPC)."""
        expense = self._reinvoiceable(sale_order_id=self.order.id)
        self.assertEqual(expense.sale_order_id, self.order)
        invoice = self.order._create_invoices()
        self.assertEqual(expense.expense_scan_invoice_id, invoice)
        invoice.action_post()
        self.assertEqual(expense.account_move_id.state, 'posted')
        self.assertFalse(expense.sale_order_line_id)
        self.assertFalse(self._odoo_lines(), "already on the invoice: nothing left to bill")

    def test_posting_by_hand_between_draft_and_validation_adds_no_order_line(self):
        expense = self._reinvoiceable()
        invoice = self.order._create_invoices()
        expense.sudo().sale_order_id = self.order
        expense.sudo()._expense_scan_post_entries()
        self.assertEqual(expense.account_move_id.state, 'posted')
        self.assertFalse(self._odoo_lines())
        invoice.action_post()
        self.assertEqual(expense.expense_scan_invoice_id, invoice)

    def test_posting_before_the_invoice_adds_no_order_line_either(self):
        expense = self._reinvoiceable(sale_order_id=self.order.id)
        expense.sudo()._expense_scan_post_entries()
        self.assertFalse(self._odoo_lines(), "only the expense line carries it")
        self.assertEqual(self.line.qty_delivered, 100.0)
        invoice = self.order._create_invoices()
        self.assertEqual(expense.expense_scan_invoice_id, invoice)
        invoice.action_post()
        self.assertFalse(self._odoo_lines())
