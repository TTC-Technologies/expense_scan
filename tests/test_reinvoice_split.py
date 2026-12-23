# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""A receipt tax splits the base of the entry in two lines. Odoo's own re-invoicing
("Customer to reinvoice") must still charge the customer once, on one order line.

These scenarios need Sales, ``sale_expense`` and a chart of accounts: without them they skip.
"""
import unittest

from odoo import Command
from odoo.tests import common, tagged

from .tax_setup import ensure_fiscal_country


@tagged('post_install', '-at_install')
class TestReinvoiceSplit(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if 'sale.order' not in cls.env or 'sale_order_id' not in cls.env['hr.expense']._fields:
            raise unittest.SkipTest("sale_expense is not installed")
        cls.company = cls.env.company
        if not cls.company.chart_template:
            raise unittest.SkipTest("no chart of accounts")
        ensure_fiscal_country(cls.env)
        cls.company.expense_scan_reinvoice = True
        cls.company.expense_scan_reinvoice_base = 'paid'
        vat_account = cls.env['account.account'].create({
            'name': "Deductible VAT (split test)", 'code': 'TESTSPL445', 'account_type': 'asset_current'})
        lines = [Command.create({'repartition_type': 'base'}),
                 Command.create({'repartition_type': 'tax', 'account_id': vat_account.id})]
        cls.tax = cls.env['account.tax'].create({
            'name': "Split VAT 20 %", 'amount': 20.0, 'amount_type': 'percent',
            'type_tax_use': 'purchase', 'company_id': cls.company.id,
            'invoice_repartition_line_ids': lines, 'refund_repartition_line_ids': lines})
        cls.employee = cls.env['hr.employee'].create({'name': "Noa Découpe"})
        partner = cls.env['res.partner'].create({'name': "Client Découpe"})
        service = cls.env['product.product'].create(
            {'name': "Mission découpe", 'type': 'service', 'list_price': 500.0})
        cls.partner, cls.service = partner, service
        cls.order = cls.new_order()
        plan = cls.env['account.analytic.plan'].create({'name': "Plan découpe"})
        cls.analytic = cls.env['account.analytic.account'].create(
            {'name': "Affaire découpe", 'plan_id': plan.id})

    @classmethod
    def new_order(cls):
        order = cls.env['sale.order'].create({
            'partner_id': cls.partner.id,
            'order_line': [Command.create({'product_id': cls.service.id, 'product_uom_qty': 1.0})]})
        order.action_confirm()
        return order

    def new_product(self, policy, invoicing='order'):
        return self.env['product.product'].create({
            'name': "Repas %s %s" % (policy, invoicing), 'type': 'service', 'can_be_expensed': True,
            'standard_price': 0.0, 'list_price': 20.0, 'reinvoice_policy': policy, 'invoice_policy': invoicing,
            'taxes_id': [Command.clear()], 'supplier_taxes_id': [Command.clear()]})

    def post(self, policy, total=12.0, tax=1.0, taxed=True, order=None, product=None):
        product = product or self.new_product(policy)
        expense = self.env['hr.expense'].create({
            'name': "Déjeuner", 'employee_id': self.employee.id, 'product_id': product.id,
            'total_amount_currency': total, 'reinvoice_mode': 'none',
            'sale_order_id': (order or self.order).id, 'analytic_distribution': {str(self.analytic.id): 100},
            'tax_ids': [Command.set(self.tax.ids if taxed else [])]})
        expense.scan_tax_amount = tax
        expense.action_submit()
        expense._do_approve()
        expense._expense_scan_post_entries()
        return expense

    def order_lines(self):
        return self.order.order_line.filtered(lambda l: l.is_expense and l.product_uom_qty)

    def test_sales_price_is_charged_once(self):
        self.post('sales_price')
        lines = self.order_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.price_unit * lines.product_uom_qty, 20.0)
        self.assertEqual(lines.qty_delivered, lines.product_uom_qty)

    def assertOneLine(self, amount):
        lines = self.order_lines()
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines.price_unit * lines.product_uom_qty, amount, 2)
        self.assertEqual(lines.qty_delivered, lines.product_uom_qty)
        return lines

    def test_cost_on_the_amount_paid(self):
        expense = self.post('cost')
        self.assertOneLine(12.0)
        entry = expense.account_move_id
        self.assertEqual(len(entry.line_ids.filtered(lambda l: l.display_type == 'product')), 2)

    def test_cost_with_the_tax_of_one_rate(self):
        self.post('cost', tax=2.0)  # the whole 20 %: no split
        self.assertOneLine(12.0)

    def test_cost_without_tax(self):
        self.post('cost', tax=0.0, taxed=False)
        self.assertOneLine(12.0)

    def test_cost_with_several_rates(self):
        self.post('cost', total=30.0, tax=2.7)
        self.assertOneLine(30.0)

    def test_cost_without_the_recovered_vat(self):
        self.company.expense_scan_reinvoice_base = 'cost'
        self.post('cost')
        self.assertOneLine(11.0)

    def test_cost_left_to_odoo_without_the_module_re_invoicing(self):
        self.company.expense_scan_reinvoice = False
        self.post('cost')
        self.assertOneLine(11.0)

    def test_two_expenses_two_lines(self):
        self.post('cost')
        self.post('cost', total=24.0, tax=2.0)
        self.assertEqual(sorted(self.order_lines().mapped('price_unit')), [12.0, 24.0])

    def test_reset_entry_resets_the_line(self):
        expense = self.post('cost')
        expense.account_move_id.button_draft()
        self.assertFalse(self.order_lines())
        expense.account_move_id.action_post()
        self.assertOneLine(12.0)

    def test_expense_cancelled_then_approved_again(self):
        expense = self.post('cost')
        entry = expense.account_move_id
        entry.button_draft()
        entry.button_cancel()
        expense.action_reset()
        self.assertFalse(self.order_lines())
        expense.action_submit()
        expense._do_approve()
        expense._expense_scan_post_entries()
        self.assertOneLine(12.0)

    def test_credit_note_of_the_customer_invoice(self):
        self.post('cost')
        line = self.assertOneLine(12.0)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.assertEqual(line.qty_invoiced, line.product_uom_qty)
        credit = invoice._reverse_moves([{'invoice_date': invoice.invoice_date}])
        credit.action_post()
        self.assertEqual(line.qty_invoiced, 0.0)
        self.assertOneLine(12.0)

    def test_cost_with_a_tax_rounded_above_the_rate(self):
        """The line without tax is then negative: it is taken off, not added."""
        self.company.expense_scan_reinvoice_base = 'cost'
        expense = self.post('cost', tax=2.01)
        untaxed = expense.account_move_id.line_ids.filtered(
            lambda l: l.display_type == 'product' and not l.tax_ids)
        self.assertLess(untaxed.balance, 0.0)
        self.assertOneLine(9.99)

    def test_cost_left_to_odoo_with_a_tax_rounded_above_the_rate(self):
        self.company.expense_scan_reinvoice = False
        self.post('cost', tax=2.01)
        self.assertOneLine(9.99)

    def test_every_rounding_of_the_receipt_tax(self):
        """One order line per expense, at its amount, whatever the policies and the side the
        receipt tax is rounded to, and the same after a credit note."""
        self.company.expense_scan_reinvoice = False
        # total, receipt tax at 20 %: as the rate gives, one cent above, one below, several rates
        taxes = {'equal': 2.07, 'above': 2.08, 'below': 2.06, 'several rates': 1.13}
        for policy in ('cost', 'sales_price'):
            for invoicing in ('order', 'delivery'):
                for side, tax in taxes.items():
                    with self.subTest(policy=policy, invoicing=invoicing, side=side):
                        order = self.new_order()
                        product = self.new_product(policy, invoicing)
                        amounts = []
                        for unused in range(2):  # the second one may reuse the line of the first
                            self.post(policy, total=12.41, tax=tax, order=order, product=product)
                            amounts.append(20.0 if policy == 'sales_price' else round(12.41 - tax, 2))
                            self.assertCharged(order, sum(amounts))
                        invoice = order._create_invoices()
                        self.assertAlmostEqual(self.charged_on(invoice), sum(amounts), 2)
                        invoice.action_post()
                        credit = invoice._reverse_moves([{'invoice_date': invoice.invoice_date}])
                        credit.action_post()
                        self.assertAlmostEqual(self.charged_on(credit), sum(amounts), 2)
                        self.assertCharged(order, sum(amounts))

    def charged_on(self, move):
        return sum(move.invoice_line_ids.filtered(lambda l: any(l.sale_line_ids.mapped('is_expense'))).mapped(
            'price_subtotal'))

    def assertCharged(self, order, amount):
        lines = order.order_line.filtered('is_expense')
        self.assertAlmostEqual(sum(l.price_unit * l.qty_delivered for l in lines), amount, 2)
        self.assertEqual(sum(lines.mapped('qty_delivered')), sum(lines.mapped('product_uom_qty')))

    def test_price_corrected_by_hand_is_kept(self):
        """How a line made by an earlier version is put right: its price, before invoicing."""
        self.company.expense_scan_reinvoice = False
        order = self.new_order()
        self.post('cost', total=12.41, tax=2.08, order=order)
        line = order.order_line.filtered(lambda l: l.is_expense and l.qty_delivered)
        line.price_unit = 10.0
        line._compute_price_unit()
        self.assertEqual(line.price_unit, 10.0)
        self.assertAlmostEqual(self.charged_on(order._create_invoices()), 10.0, 2)
