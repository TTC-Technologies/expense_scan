# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Customer invoices that carry re-invoiced expenses.

A draft invoice made from a sales order reserves the expenses its expense line
covers: from then on they cannot be taken back or changed, since the invoice
bills them. Each keeps the amount it is invoiced at (``expense_scan_invoiced_amount``).
Posting the invoice posts the expenses in turn, unless they were
posted by hand before (to repay the employee without waiting for the
invoice). Deleting, cancelling or resetting the invoice frees them.

The expense lines of the orders are brought up to date first when a batch of
expenses is in progress (``hr.expense._expense_scan_batch_sync``), as they would
be outside one.
"""
from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare

from .hr_expense_invoicing import INTERNAL

XLSX_MIMETYPE = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'

#: Moves that bill or credit the expense line of a sales order.
CUSTOMER_TYPES = ('out_invoice', 'out_refund')


class AccountMove(models.Model):
    _inherit = 'account.move'

    expense_scan_expense_ids = fields.One2many(
        comodel_name='hr.expense',
        inverse_name='expense_scan_invoice_id',
        string="Re-invoiced expenses",
        readonly=True,
    )

    @api.model_create_multi
    def create(self, vals_list):
        default_type = self.env.context.get('default_move_type')
        if any(vals.get('move_type', default_type) in CUSTOMER_TYPES for vals in vals_list):
            self.env['hr.expense']._expense_scan_sync_pending()
        moves = super().create(vals_list)
        moves.filtered(lambda m: m.move_type == 'out_invoice')._expense_scan_reserve_expenses()
        return moves

    def _post(self, soft=True):
        if any(move.move_type in CUSTOMER_TYPES for move in self):
            self.env['hr.expense']._expense_scan_sync_pending()
        self._expense_scan_never_billed_twice()
        posted = super()._post(soft=soft)
        posted._expense_scan_one_order_line_per_expense()
        for move in posted.filtered(lambda m: m.move_type == 'out_invoice'):
            # The lines may have changed since the draft was made.
            covered = move._expense_scan_reserve_expenses()
            covered.filtered(lambda e: e.state == 'approved')._expense_scan_post_after_invoice(move)
        # A credit note that takes back the expense lines of the invoice gives the expenses
        # back: they can be invoiced again.
        for refund in posted.filtered(lambda m: m.move_type == 'out_refund' and m.reversed_entry_id):
            original = refund.reversed_entry_id
            if original.expense_scan_expense_ids and original._expense_scan_refunded_expense_lines():
                order_ids = original.expense_scan_expense_ids.sudo()._expense_scan_order_ids()
                given_back = [(expense, expense.expense_scan_invoiced_amount)
                              for expense in original.expense_scan_expense_ids.sudo()]
                original._expense_scan_release_expenses()
                for expense, amount in given_back:
                    expense.with_context(expense_scan_free=INTERNAL, expense_scan_no_sync=INTERNAL).write(
                        {'expense_scan_credited_invoice_id': original.id, 'expense_scan_credited_amount': amount})
                self.env['hr.expense']._expense_scan_sync_orders(order_ids)
        return posted

    def _expense_scan_never_billed_twice(self):
        """One way to re-invoice an expense, never both.

        An expense re-invoiced through its project reaches the order on the expense line, and one
        already on a customer invoice is billed there. With a "Customer to Reinvoice" left on it
        (older data, import), posting it would make Odoo add an order line as well, billing it a
        second time. That field is emptied before the entry is posted.
        """
        lines = self.sudo().line_ids
        Expense = self.env['hr.expense'].sudo()
        if 'expense_id' not in lines._fields or 'sale_order_id' not in Expense._fields:
            return
        twice = lines.expense_id.filtered(lambda e: e.sale_order_id and (
            e.expense_scan_invoice_id
            or (e.company_id.expense_scan_reinvoice and e.reinvoice_mode == 'project'
                and Expense._expense_scan_orders_of(e.project_id))))
        if twice:
            twice.with_context(expense_scan_free=INTERNAL, expense_scan_no_sync=INTERNAL).write(
                {'sale_order_id': False})

    def _expense_scan_one_order_line_per_expense(self):
        """What Odoo re-invoices for an expense ("Customer to reinvoice"): one order line.

        The line without tax that the receipt tax splits off the base is re-invoiced by Odoo as
        an expense of its own: a second order line, charged twice at the sales price. It is set
        to zero. At cost, the line kept carries the whole cost; when the company re-invoices
        expenses on the amount paid, that is the amount paid, VAT included.

        Done once the entry is posted: Sales overrides the re-invoicing methods, and may be
        loaded after this module, which does not depend on it.
        """
        if 'so_line' not in self.env['account.analytic.line']._fields:
            return
        Expense = self.env['hr.expense']
        product_lines = self.sudo().line_ids.filtered(lambda l: l.expense_id and l.display_type == 'product')
        for (move, expense), lines in product_lines.grouped(lambda l: (l.move_id, l.expense_id)).items():
            taxed = lines.filtered('tax_ids')[:1]
            main = taxed or lines[:1]
            kept = main.analytic_line_ids.so_line[:1]
            if not kept:
                continue
            extra = (lines - main).analytic_line_ids.so_line - kept
            at_cost = expense.product_id.reinvoice_policy == 'cost' and kept.product_uom_qty
            if at_cost:
                company = expense.company_id
                if company.expense_scan_reinvoice and company.expense_scan_reinvoice_base != 'cost':
                    total = Expense._expense_scan_in_currency(
                        expense, kept.order_id.currency_id, company, base=expense.total_amount)
                else:
                    # Odoo prices a re-invoiced line without its sign: a line without tax that is
                    # negative in the entry (tax rounded above the rate) is taken off.
                    total = kept.price_unit * kept.product_uom_qty + sum(
                        (-1 if line.balance < 0 else 1) * sale.price_unit * sale.product_uom_qty
                        for line in lines - main for sale in line.analytic_line_ids.so_line - kept)
                kept.price_unit = total / kept.product_uom_qty
            if extra:
                (lines - main).analytic_line_ids.write({'so_line': False})
                # A line of a confirmed order cannot be deleted: at zero, as Odoo leaves the
                # lines of an expense that is reset.
                extra.write({'expense_ids': [Command.clear()], 'product_uom_qty': 0.0, 'qty_delivered': 0.0})
                # One order line per expense: the one Odoo resets with the expense.
                kept.expense_ids = [Command.set(expense.ids)]

    def _expense_scan_refunded_expense_lines(self):
        """True when the posted credit notes take back every expense line of this invoice."""
        self.ensure_one()
        lines = self.invoice_line_ids.filtered(lambda l: l.display_type == 'product' and any(
            sale.product_id.can_be_expensed and sale.product_id.type == 'service'
            for sale in l.sale_line_ids))
        if not lines:
            return False
        refunds = self.reversal_move_ids.filtered(
            lambda m: m.state == 'posted' and m.move_type == 'out_refund')
        for line in lines:
            refunded = sum(
                back.price_subtotal for back in refunds.invoice_line_ids
                if back.sale_line_ids & line.sale_line_ids)
            if self.currency_id.compare_amounts(refunded, line.price_subtotal) < 0:
                return False
        return True

    def expense_scan_sheet_files(self, expenses=None, projects=None):
        """``[(file name, content, MIME type)]`` of the expenses this invoice bills.

        The Excel table, on the model chosen on their project, and the receipts. For the
        e-mail that sends the invoice. ``expenses`` and ``projects`` default to the expenses
        reserved by the invoice and their projects; another module can give others (those of a
        month, for instance).
        """
        self.ensure_one()
        expenses = (self.expense_scan_expense_ids if expenses is None else expenses).sudo()
        if not expenses:
            return []
        projects = (expenses.project_id if projects is None else projects).sudo()
        template = projects.expense_scan_sheet_template_id[:1]
        built = self.env['expense.scan.sheet'].sudo().with_context(
            expense_scan_sheet_project_ids=projects.ids, expense_scan_sheet_kind='client')._build(
            expenses, excel_template=template or False, receipts=True)
        return [(name, content, 'application/pdf' if name.endswith('.pdf') else XLSX_MIMETYPE)
                for name, content in built]

    def unlink(self):
        # Through the ORM, so that the amount re-invoiced of the expenses follows (the database
        # alone would only empty their invoice).
        self._expense_scan_release_expenses()
        return super().unlink()

    def button_draft(self):
        self._expense_scan_release_expenses()
        result = super().button_draft()
        self._expense_scan_take_back_expenses()
        return result

    def button_cancel(self):
        self._expense_scan_release_expenses()
        result = super().button_cancel()
        self._expense_scan_take_back_expenses()
        return result

    def _expense_scan_take_back_expenses(self):
        """A credit note that is no longer posted no longer gives the expenses back: they are on its
        invoice again."""
        refunds = self.filtered(lambda m: m.move_type == 'out_refund' and m.state != 'posted')
        for original in refunds.reversed_entry_id.filtered(
                lambda m: m.state == 'posted' and m.move_type == 'out_invoice'):
            expenses = self.env['hr.expense'].sudo().search(
                [('expense_scan_credited_invoice_id', '=', original.id)])
            if not expenses or original._expense_scan_refunded_expense_lines():
                continue
            elsewhere = expenses.filtered(
                lambda e: e.expense_scan_invoice_id and e.expense_scan_invoice_id != original)
            if elsewhere:
                raise UserError(_(
                    "The expenses this credit note gave back are now on %(invoices)s: the customer would be "
                    "charged twice. Cancel that invoice first.",
                    invoices=", ".join(elsewhere.expense_scan_invoice_id.mapped('display_name'))))
            for expense in expenses:
                expense.with_context(expense_scan_free=INTERNAL, expense_scan_no_sync=INTERNAL).write({
                    'expense_scan_invoice_id': original.id,
                    'expense_scan_invoiced_amount': expense.expense_scan_credited_amount,
                    'expense_scan_credited_invoice_id': False,
                    'expense_scan_credited_amount': 0.0})
            self.env['hr.expense']._expense_scan_sync_orders(expenses._expense_scan_order_ids())

    def _expense_scan_release_expenses(self):
        """An invoice that is deleted, cancelled or back to draft lets its expenses go."""
        if any(move.move_type in CUSTOMER_TYPES for move in self):
            self.env['hr.expense']._expense_scan_sync_pending()
        # An invoice that is itself taken back has nothing to take back after a credit note.
        credited = self.env['hr.expense'].sudo().search([('expense_scan_credited_invoice_id', 'in', self.ids)])
        if credited:
            credited.with_context(expense_scan_free=INTERNAL, expense_scan_no_sync=INTERNAL).write(
                {'expense_scan_credited_invoice_id': False, 'expense_scan_credited_amount': 0.0})
        expenses = self.env['hr.expense'].sudo().search([('expense_scan_invoice_id', 'in', self.ids)])
        if expenses:
            expenses.with_context(expense_scan_free=INTERNAL, expense_scan_no_sync=INTERNAL).write(
                {'expense_scan_invoice_id': False, 'expense_scan_invoiced_amount': 0.0})

    def _expense_scan_reserve_expenses(self):
        """Note on each invoice the expenses its expense line covers.

        Returns them. What was reserved and is no longer covered is freed.
        """
        Expense = self.env['hr.expense'].sudo()
        if 'sale_line_ids' not in self.env['account.move.line']._fields:
            return Expense
        everything = Expense
        for move in self:
            if not move.company_id.expense_scan_reinvoice:
                continue
            amounts = {}
            for line in move.invoice_line_ids.filtered(lambda l: l.display_type == 'product'):
                sale_line = line.sale_line_ids.filtered(
                    lambda l: l.product_id.can_be_expensed and l.product_id.type == 'service')[:1]
                if sale_line:
                    amounts.update(move._expense_scan_cover_line(line, sale_line))
            covered = Expense.browse([expense.id for expense in amounts])
            free = {'expense_scan_free': INTERNAL, 'expense_scan_no_sync': INTERNAL}
            (move.expense_scan_expense_ids.sudo() - covered).with_context(**free).write(
                {'expense_scan_invoice_id': False, 'expense_scan_invoiced_amount': 0.0})
            # Each expense keeps the amount the invoice covers it for.
            currency = move.company_id.currency_id
            for expense, amount in amounts.items():
                if expense.expense_scan_invoice_id != move or currency.compare_amounts(
                        expense.expense_scan_invoiced_amount, amount):
                    expense.with_context(**free).write(
                        {'expense_scan_invoice_id': move.id, 'expense_scan_invoiced_amount': amount})
            everything |= covered
        return everything

    def _expense_scan_expenses_of_line(self, line, sale_line):
        """Oldest expenses first, as long as the amount of the line allows."""
        self.ensure_one()
        return self.env['hr.expense'].sudo().browse(
            [expense.id for expense in self._expense_scan_cover_line(line, sale_line)])

    def _expense_scan_cover_line(self, line, sale_line):
        """``{expense: amount re-invoiced in the company currency}`` that the invoice line covers.

        Oldest expenses first, as long as the amount of the line allows. Each at its amount of the
        day; an expense this invoice already carries at another amount (a draft made before the
        setting changed) keeps that one when the line has no room for the new.
        """
        self.ensure_one()
        Expense = self.env['hr.expense'].sudo()
        projects = Expense._expense_scan_projects_of(sale_line.order_id)
        if not projects:
            return {}
        candidates = Expense._expense_scan_counted(projects, self.company_id, sale_line.order_id).filtered(
            lambda e: not e.expense_scan_invoice_id or e.expense_scan_invoice_id == self
        ).sorted(lambda e: (e.date or fields.Date.today(), e.id))
        invoice_currency = self.currency_id
        left = line.price_subtotal
        # Half a cent of the invoice currency for the sum of the expenses: the line was rounded once.
        margin = invoice_currency.rounding / 2
        covered = {}
        for expense in candidates:
            # The same base as the order line. In the invoice currency, at the rate of the day of the
            # expense, as the order line was computed.
            amounts = [expense._expense_scan_reinvoice_base()]
            if expense.expense_scan_invoice_id == self:
                amounts.append(expense.expense_scan_invoiced_amount)
            for amount in amounts:
                cost = Expense._expense_scan_in_currency(expense, invoice_currency, self.company_id, base=amount)
                if float_compare(cost, left + margin,
                                 precision_rounding=invoice_currency.rounding) <= 0:
                    covered[expense] = amount
                    left -= cost
                    break
        return covered
