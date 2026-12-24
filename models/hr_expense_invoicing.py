# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Re-invoicing the expenses of a project on one line of its sales order.

Odoo's own mechanism (``sale_expense``) adds one order line per expense, once
the expense is posted. Here the approved expenses of a project are added up on
the order's expense line (the line whose product can be expensed): its
quantity is the amount re-invoiced, at a unit price of 1. The next invoice takes
what has not been invoiced yet and posts the expenses it covers.

The amount re-invoiced of an expense is the amount paid, VAT included, or the
amount less the VAT the company recovers, after the company setting
``expense_scan_reinvoice_base``. Once an invoice carries the expense, it keeps
the amount it was invoiced at (``expense_scan_invoiced_amount``), whatever the
setting or the accounting do afterwards.

The line is updated at each change of an expense, or once at the end of a
batch (``_expense_scan_batch_sync``) for loops over many expenses.

Everything is optional. Without Sales, without a project or with the company
setting off, nothing happens.
"""
import contextlib
import logging
import secrets
import weakref

import psycopg2

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import float_compare, float_round

_logger = logging.getLogger(__name__)

#: Marker the module puts in the context of its own calls (``expense_scan_free``,
#: ``expense_scan_no_sync``). A client can send any context, but cannot guess this.
INTERNAL = secrets.token_hex(8)

#: Rounding of the amounts moved between expenses and order lines.
CENT = 0.005

#: Orders whose expense line waits for the end of a batch, per cursor (see
#: ``_expense_scan_batch_sync``). Not in the cursor's own caches: Odoo clears
#: them when a savepoint rolls back, which would lose the orders noted before.
_PENDING = weakref.WeakKeyDictionary()

#: Set by the invoicing only: the invoice of an expense and the amount it bills.
INVOICE_FIELDS = frozenset({
    'expense_scan_invoice_id', 'expense_scan_invoiced_amount',
    'expense_scan_credited_invoice_id', 'expense_scan_credited_amount'})


class HrExpense(models.Model):
    _inherit = 'hr.expense'

    expense_scan_invoice_id = fields.Many2one(
        comodel_name='account.move',
        string="Re-invoiced on",
        readonly=True,
        copy=False,
        index='btree_not_null',
        ondelete='set null',
        help="Customer invoice that carries this expense, draft or posted. "
             "Cleared if the invoice is deleted, cancelled or goes back to "
             "draft.",
    )

    expense_scan_reinvoiced_amount = fields.Monetary(
        string="Re-invoiced amount",
        currency_field='company_currency_id',
        compute='_compute_expense_scan_reinvoiced_amount',
        store=True,
        help="What a re-invoiced expense charges the customer, before the VAT of the invoice; zero "
             "otherwise. The amount paid, VAT included, or the amount less the VAT the company "
             "recovers, after the setting of the company. Once on an invoice, the amount invoiced. "
             "Its total at the bottom of the list is what goes to the customers.",
    )

    expense_scan_invoiced_amount = fields.Monetary(
        string="Amount invoiced",
        currency_field='company_currency_id',
        readonly=True,
        copy=False,
        help="Amount re-invoiced of the expense when an invoice reserved it, in the company currency. "
             "It stays as long as the invoice carries the expense.",
    )

    expense_scan_credited_invoice_id = fields.Many2one(
        comodel_name='account.move',
        string="Credited invoice",
        readonly=True,
        copy=False,
        index='btree_not_null',
        ondelete='set null',
        help="Invoice whose credit note gave this expense back. Should the credit note be cancelled or go "
             "back to draft, the expense is on that invoice again.",
    )

    expense_scan_credited_amount = fields.Monetary(
        string="Credited amount",
        currency_field='company_currency_id',
        readonly=True,
        copy=False,
        help="Amount re-invoiced of the expense on the credited invoice.",
    )

    def _expense_scan_reinvoice_base(self):
        """What the customer is charged for this expense, before the VAT of the customer invoice.

        - A trip on an order that fixes the price of the kilometre: that price.
        - Setting "Amount paid" (the default): the whole amount, VAT included.
        - Setting "Without the VAT the company recovers": the amount less that VAT. With no tax
          (train, plane without recoverable VAT) it is the whole amount too.
        """
        self.ensure_one()
        fixed = self._expense_scan_fixed_distance_amount()
        if fixed is not None:
            return fixed
        company = self.company_id or self.env.company
        if company.expense_scan_reinvoice_base != 'cost':
            return self.total_amount
        return self.total_amount - self._expense_scan_recovered_vat()

    def _expense_scan_fixed_distance_amount(self):
        """A trip on an order that fixes the price of the kilometre: that price, not the scale.

        The scale a trip is reimbursed at falls with the distance driven in the year, so one customer
        trip would be charged 0.64 or 0.36 per km according to the date. When the order has a line for
        the same category with a price, the kilometres are charged at it. None when there is none.
        """
        self.ensure_one()
        if self.reinvoice_mode != 'project' or not self.project_id or not self.product_id \
                or not self._expense_scan_is_distance():
            return None
        order = self._expense_scan_orders_of(self.project_id)[:1]
        line = order.sudo().order_line.filtered(
            lambda l: l.product_id == self.product_id and l.price_unit > 0)[:1]
        if not line:
            return None
        amount = self.quantity * line.price_unit
        company = self.company_id or self.env.company
        if order.currency_id != company.currency_id:
            amount = order.currency_id._convert(
                amount, company.currency_id, company, self.date or fields.Date.context_today(self))
        return company.currency_id.round(amount)

    def _expense_scan_recovered_vat(self):
        """The VAT of the expense that the company really recovers, in its currency.

        - A flat rate (mileage, scale) carries no VAT, whatever a tax written by hand says.
        - Once the entry is posted: what the accounting recovers, corrections included.
        - Before: the tax of the expense, less the part of a partly deductible tax that the
          company cannot recover (fuel at 80 %, say): the customer pays that part.
        """
        self.ensure_one()
        if self._expense_scan_no_vat():
            return 0.0
        currency = self.company_currency_id
        if self.account_move_id.state == 'posted':
            return self.expense_scan_recoverable_vat
        if not self.tax_amount or not self.tax_ids:
            return self.tax_amount
        base, closing = self._expense_scan_vat_compute(self.tax_ids, self.total_amount, included=True)
        full = self.total_amount - base
        if currency.is_zero(full) or currency.compare_amounts(closing, full) >= 0:
            return self.tax_amount
        return currency.round(self.tax_amount * closing / full)

    @api.depends('reinvoice_mode', 'total_amount', 'tax_amount', 'tax_ids', 'quantity', 'product_id',
                 'product_id.expense_scan_no_vat', 'project_id', 'date', 'company_id',
                 'company_id.expense_scan_reinvoice_base', 'expense_scan_invoice_id',
                 'expense_scan_invoiced_amount')
    def _compute_expense_scan_reinvoiced_amount(self):
        for expense in self:
            if expense.reinvoice_mode != 'project':
                expense.expense_scan_reinvoiced_amount = 0.0
            elif expense.expense_scan_invoice_id:
                # The invoice bills it: changing the setting does not change what was invoiced.
                expense.expense_scan_reinvoiced_amount = expense.expense_scan_invoiced_amount
            else:
                expense.expense_scan_reinvoiced_amount = expense._expense_scan_reinvoice_base()

    def _expense_scan_charged(self):
        """The amount re-invoiced, in the company currency: the amount invoiced once on an invoice."""
        self.ensure_one()
        if self.expense_scan_invoice_id:
            return self.expense_scan_invoiced_amount
        return self._expense_scan_reinvoice_base()

    #: Fields whose change can move an expense onto or off the order line.
    SYNC_FIELDS = frozenset({
        'reinvoice_mode', 'project_id', 'approval_state', 'total_amount',
        'total_amount_currency', 'tax_ids', 'tax_amount', 'quantity', 'price_unit',
        'currency_id', 'company_id', 'date', 'product_id', 'employee_id',
    })

    #: Fields that cannot change while an invoice carries the expense.
    LOCKED_FIELDS = frozenset({
        'reinvoice_mode', 'project_id', 'total_amount', 'total_amount_currency',
        'tax_ids', 'quantity', 'price_unit', 'currency_id', 'date', 'product_id',
        'employee_id', 'company_id', 'payment_mode',
    })

    # ------------------------------------------------------------------
    # Keeping the order line up to date
    # ------------------------------------------------------------------

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su and (
                any(INVOICE_FIELDS & set(vals) for vals in vals_list)
                or any('default_%s' % name in self.env.context for name in INVOICE_FIELDS)):
            raise AccessError(_("The invoice of an expense is set by the invoicing, not by hand."))
        expenses = super().create(vals_list)
        expenses._expense_scan_sync_after()
        return expenses

    def write(self, vals):
        if INVOICE_FIELDS & set(vals) and not self.env.su:
            raise AccessError(_("The invoice of an expense is set by the invoicing, not by hand."))
        self._expense_scan_check_not_invoiced(vals)
        watch = bool(self.SYNC_FIELDS & set(vals)) \
            and self.env.context.get('expense_scan_no_sync') != INTERNAL
        before = self._expense_scan_order_ids() if watch else set()
        result = super().write(vals)
        if watch:
            self.env['hr.expense']._expense_scan_sync_soon(before | self._expense_scan_order_ids())
        return result

    def _expense_scan_check_not_invoiced(self, vals):
        """An expense on an invoice stays as it is.

        The invoice bills it as approved and re-invoiced: taking it back or
        changing it would leave the invoice and the expenses disagreeing. The
        way out is to delete (or cancel) the invoice, change the expenses,
        then invoice again.
        """
        # The flag only counts for the server's own calls: a client can send any context.
        if self.env.context.get('expense_scan_free') == INTERNAL:
            return
        touches = bool(self.LOCKED_FIELDS & set(vals)) or (
            'approval_state' in vals and vals['approval_state'] != 'approved')
        if not touches:
            return
        invoiced = self.sudo().filtered('expense_scan_invoice_id')
        if invoiced:
            expense = invoiced[:1]
            raise UserError(_(
                "%(expense)s is on the invoice %(invoice)s. Delete or cancel the invoice first, "
                "change the expenses, then invoice again.",
                expense=expense.name or expense.display_name,
                invoice=expense.expense_scan_invoice_id.display_name))

    def _expense_scan_sync_after(self):
        order_ids = self._expense_scan_order_ids()
        if order_ids:
            self.env['hr.expense']._expense_scan_sync_soon(order_ids)

    def _expense_scan_order_ids(self):
        """Orders the expenses are re-invoiced on, through their project."""
        if 'sale.order' not in self.env:
            return set()
        projects = self.sudo().filtered(
            lambda e: e.company_id.expense_scan_reinvoice and e.reinvoice_mode == 'project').project_id
        return set(self._expense_scan_orders_of(projects).ids)

    @api.model
    def _expense_scan_orders_of(self, projects):
        """The sales orders a set of projects is re-invoiced on."""
        orders = self.env['sale.order'].sudo()
        for project in projects.sudo():
            for name in ('reinvoiced_sale_order_id', 'sale_order_id'):
                if name in project._fields and project[name]:
                    orders |= project[name]
                    break
        return orders

    @api.model
    def _expense_scan_projects_of(self, order):
        """Projects re-invoiced on this order."""
        Project = self.env['project.project'].sudo()
        domain = [('company_id', 'in', [False, order.company_id.id])]
        names = [name for name in ('reinvoiced_sale_order_id', 'sale_order_id') if name in Project._fields]
        if not names:
            return Project
        links = [(name, '=', order.id) for name in names]
        projects = Project.search(domain + ['|'] * (len(links) - 1) + links)
        # A project is re-invoiced on one order: the one `_expense_scan_orders_of` gives it.
        return projects.filtered(lambda p: order in self._expense_scan_orders_of(p))

    @api.model
    @contextlib.contextmanager
    def _expense_scan_batch_sync(self):
        """Update the expense line of each order once, at the end of a batch.

        Every update reads all the expenses of the projects of the order: a
        loop that changes expenses one by one would read them again for each
        one. Inside the block, the changes only note their orders; leaving it
        updates each order once, with the same result as one change of all
        the expenses together. For a module that creates or changes many
        expenses::

            with self.env['hr.expense']._expense_scan_batch_sync():
                for values in vals_list:
                    self.env['hr.expense'].create(values)

        Blocks nest: the outermost one updates the lines. Inside it, the line
        is behind: code that reads it there (an invoice made from the order,
        for instance) calls ``_expense_scan_sync_pending`` first. The
        invoices of the module do so.
        """
        cr = self.env.cr
        if cr in _PENDING:
            yield
            return
        _PENDING[cr] = set()
        try:
            yield
        except psycopg2.Error:
            # The transaction is aborted: nothing can be written, the caller rolls back.
            _PENDING.pop(cr, None)
            raise
        finally:
            # Also after an error the caller may catch: its changes stay, the lines follow.
            order_ids = _PENDING.pop(cr, None)
            if order_ids:
                self._expense_scan_sync_orders(order_ids)

    @api.model
    def _expense_scan_sync_soon(self, order_ids):
        """Update the lines now, or at the end of the batch in progress."""
        pending = _PENDING.get(self.env.cr)
        if pending is None:
            self._expense_scan_sync_orders(order_ids)
        else:
            pending.update(order_ids)

    @api.model
    def _expense_scan_sync_pending(self):
        """Update now the lines a batch in progress has left behind; the batch goes on."""
        pending = _PENDING.get(self.env.cr)
        if pending:
            order_ids = set(pending)
            pending.clear()
            self._expense_scan_sync_orders(order_ids)

    @api.model
    def _expense_scan_sync_orders(self, order_ids):
        """Bring the expense line of each order in line with the expenses, now."""
        if 'sale.order' not in self.env or not order_ids:
            return
        for order in self.env['sale.order'].sudo().browse(sorted(order_ids)).exists():
            if order.state != 'sale' or not order.company_id.expense_scan_reinvoice:
                continue
            try:
                with self.env.cr.savepoint():
                    self._expense_scan_sync_order(order)
            except Exception:  # noqa: BLE001 - never block an approval
                _logger.warning("Could not update the expense line of %s", order.name, exc_info=True)

    @api.model
    def _expense_scan_sync_all(self):
        """Safety net (cron): every confirmed order that has projects."""
        if 'sale.order' not in self.env:
            return
        Project = self.env['project.project'].sudo()
        names = [name for name in ('reinvoiced_sale_order_id', 'sale_order_id') if name in Project._fields]
        if not names:
            return
        links = [(name, '!=', False) for name in names]
        projects = Project.search(['|'] * (len(links) - 1) + links)
        order_ids = set(self._expense_scan_orders_of(projects).filtered(
            lambda o: o.state == 'sale' and o.company_id.expense_scan_reinvoice).ids)
        self._expense_scan_sync_orders(order_ids)

    @api.model
    def _expense_scan_in_period(self, expenses, order):
        """Expenses that belong to the period of the order (all, unless a module narrows it)."""
        return expenses

    @api.model
    def _expense_scan_counted(self, projects, company, order=None):
        """Approved expenses to re-invoice on these projects, within the period of the order."""
        expenses = self.sudo().search([
            ('company_id', '=', company.id),
            ('project_id', 'in', projects.ids),
            ('reinvoice_mode', '=', 'project'),
            ('approval_state', '=', 'approved'),
        ])
        if 'sale_order_line_id' in self._fields:
            # Already carried by an order line of Odoo's own mechanism.
            expenses = expenses.filtered(lambda e: not e.sale_order_line_id)
        return self._expense_scan_in_period(expenses, order) if order else expenses

    @api.model
    def _expense_scan_waiting(self, projects, company, order=None):
        """Expenses of these projects that hold the order line back.

        Those waiting for the manager, and those whose re-invoicing is still
        to decide: the line only moves once they are all settled. With an
        order, only those of its period.
        """
        base = [('company_id', '=', company.id), ('project_id', 'in', projects.ids)]
        Expense = self.sudo()
        waiting = Expense.search(base + [('state', '=', 'submitted'), ('reinvoice_mode', '!=', 'none')]) \
            | Expense.search(base + [('reinvoice_mode', '=', 'todo'), ('state', 'not in', ('refused',))])
        return self._expense_scan_in_period(waiting, order) if order else waiting

    @api.model
    def _expense_scan_order_line(self, order):
        """The order's expense line: its product can be expensed."""
        lines = order.order_line.filtered(
            lambda l: not l.display_type and l.product_id.can_be_expensed and l.product_id.type == 'service')
        return lines.sorted(lambda l: (l.sequence, l.id))[:1]

    @api.model
    def _expense_scan_sets_delivered(self, line):
        """The module sets the delivered quantity of its line when nothing else computes it.

        Since Odoo 20 a product with a re-invoice policy gets its delivered quantity from analytic lines;
        the line the module keeps is not one of those (no expense is linked to it).
        """
        return line.qty_delivered_method == 'manual' or (
            line.qty_delivered_method == 'analytic' and not line.is_expense)

    @api.model
    def _expense_scan_line_product(self, company):
        """Product of an expense line added by the module, when the order has none."""
        domain = [('can_be_expensed', '=', True), ('type', '=', 'service'),
                  ('reinvoice_policy', 'in', ('cost', 'sales_price')),
                  ('company_id', 'in', [False, company.id])]
        products = self.env['product.product'].sudo().search(domain, order='id')
        # The general category of expenses before whichever category was created first (meals,
        # for a hotel); then a product that carries a sales tax.
        generic = company._expense_scan_default_product()
        if generic in products:
            return generic
        return (products.filtered(lambda p: p.taxes_id.filtered(
            lambda t: t.company_id in company.parent_ids)) or products)[:1]

    @api.model
    def _expense_scan_flag_waiting(self, order, waiting):
        """An activity on the order while expenses hold its line back."""
        activity_type = self.env.ref('expense_scan.mail_activity_type_waiting', raise_if_not_found=False)
        if not activity_type or 'activity_ids' not in order._fields:
            return
        existing = order.activity_ids.filtered(lambda a: a.activity_type_id == activity_type)
        if not waiting:
            existing.unlink()
            return
        note = _("%(count)s expense(s) wait for the manager or for a decision. The expense line "
                 "of this order does not move until they are settled.", count=len(waiting))
        if existing:
            existing.write({'note': note})
        else:
            order.activity_schedule(
                'expense_scan.mail_activity_type_waiting',
                summary=_("Expenses to settle before invoicing"), note=note,
                user_id=(order.user_id or self.env.user).id)

    @api.model
    def _expense_scan_in_currency(self, expense, currency, company, base=None):
        """The amount re-invoiced of an expense in ``currency``, at the rate of the expense date.

        An expense on an invoice counts for the amount invoiced: the line never bills it again at
        another amount (a setting changed since). ``base``: another amount of the expense, in the
        company currency.
        """
        if base is None:
            base = expense._expense_scan_charged()
        if currency == company.currency_id:
            return base
        return company.currency_id._convert(
            base, currency, company, expense.date or fields.Date.context_today(self), round=False)

    @api.model
    def _expense_scan_hold_line(self, order, line, amount):
        """While expenses wait, the line goes down but never up.

        Nothing new reaches the invoice before every expense is settled; an
        expense taken back (unapproved, switched to "no") leaves it at once.
        A product invoiced on the ordered quantity would otherwise bill the
        figure typed in the quotation.
        """
        if not line or order.locked:
            return
        unit = line.price_unit if line.price_unit > 0 else 1.0
        held = max(min(line.qty_delivered, amount / unit), line.qty_invoiced)
        values = {}
        if self._expense_scan_sets_delivered(line) and float_compare(line.qty_delivered, held, precision_digits=2):
            values['qty_delivered'] = held
        if line.product_id.invoice_policy == 'order' and float_compare(line.product_uom_qty, held, precision_digits=2):
            values['product_uom_qty'] = held
        if values:
            line.sudo().write(values)

    @api.model
    def _expense_scan_sync_order(self, order):
        company = order.company_id
        projects = self._expense_scan_projects_of(order)
        if not projects:
            return
        waiting = self._expense_scan_waiting(projects, company, order)
        self._expense_scan_flag_waiting(order, waiting)
        counted = self._expense_scan_counted(projects, company, order)
        # Each cost at the rate of the day it was paid: the customer is charged what the company
        # really spent, not what a later order date would convert it to. An expense on an invoice
        # counts for its amount invoiced.
        amount = sum(self._expense_scan_in_currency(expense, order.currency_id, company)
                     for expense in counted)
        # Refunds can leave a negative total: the line never goes below zero.
        amount = order.currency_id.round(max(amount, 0.0))

        line = self._expense_scan_order_line(order)
        if waiting:
            self._expense_scan_hold_line(order, line, amount)
            return
        if line and not amount and not line.qty_delivered and not line.qty_invoiced:
            # Nothing to say yet: the quotation keeps its own figures.
            return
        if not line:
            if not amount or order.locked:
                return
            product = self._expense_scan_line_product(company)
            if not product:
                return
            last = max(order.order_line.mapped('sequence') or [0])
            # A category other than the general one would give the line its name ("Meals" for a hotel).
            naming = {}
            if product != company._expense_scan_default_product():
                lang = order.partner_id.lang or self.env.lang
                naming['name'] = self.with_context(lang=lang).env._("Re-invoiced expenses")
            line = self.env['sale.order.line'].sudo().create({
                **naming,
                'order_id': order.id,
                'product_id': product.id,
                'product_uom_qty': amount,
                'price_unit': 1.0,
                'sequence': last + 1,
            })
            # The amount is what the expenses charge (see `_expense_scan_reinvoice_base`); the
            # order's own tax is then added to it as to any line.
            if self._expense_scan_sets_delivered(line):
                line.qty_delivered = amount
            return
        if order.locked:
            return

        # A line priced otherwise than 1 keeps its price: the quantity follows.
        unit = line.price_unit if line.price_unit > 0 else 1.0
        quantity = float_round(amount / unit, precision_digits=2)
        # Never below what is invoiced, drafts included: a line matched by hand on its invoice (another
        # figure typed on the order line and on the invoice line) keeps that figure, before and after
        # the invoice is posted. The next invoice only bills what the expenses add above it.
        quantity = max(quantity, line.qty_invoiced)
        values = {}
        if float_compare(line.product_uom_qty, quantity, precision_digits=2):
            values['product_uom_qty'] = quantity
        if self._expense_scan_sets_delivered(line) and float_compare(line.qty_delivered, quantity, precision_digits=2):
            values['qty_delivered'] = quantity
        if line.price_unit <= 0:
            values['price_unit'] = unit
        if values:
            line.sudo().write(values)

    def _expense_scan_post_entries(self):
        """Post the journal entries of the approved expenses (Odoo creates them as drafts at the approval)."""
        drafts = self.sudo().account_move_id.filtered(lambda m: m.state == 'draft')
        if drafts:
            drafts.action_post()

    def _expense_scan_post_after_invoice(self, move):
        """Post the expenses an invoice has just covered.

        A failure (no journal, no partner for the employee...) must not undo
        the invoice: the expense stays approved and says why in its chatter.
        """
        for expense in self:
            try:
                with self.env.cr.savepoint():
                    expense._expense_scan_post_entries()
            except Exception as error:  # noqa: BLE001
                _logger.warning("Could not post expense %s after invoice %s",
                                expense.id, move.name, exc_info=True)
                expense.message_post(body=_(
                    "The invoice %(invoice)s carries this expense, but it could not be "
                    "posted: %(error)s", invoice=move.name, error=error))

    # ------------------------------------------------------------------
    # Taking an expense back
    # ------------------------------------------------------------------

    def _do_reset_approval(self):
        """Back to draft: only an expense that is on no invoice.

        An invoice, draft or posted, bills the expense: the way out is to
        cancel the invoice or to issue a credit note, which give the expenses
        back.
        """
        linked = self.sudo().filtered('expense_scan_invoice_id')
        if linked:
            expense = linked[0]
            raise UserError(_(
                "%(expense)s is on the invoice %(invoice)s. Cancel the invoice (or issue a "
                "credit note) first.",
                expense=expense.name or expense.display_name,
                invoice=expense.expense_scan_invoice_id.display_name))
        return super()._do_reset_approval()

    def action_expense_scan_unapprove(self):
        """Take back an approval made by mistake.

        The expense waits for the manager again: neither refused nor back to
        draft. Not possible once it is posted or on an invoice.
        """
        self._check_can_approve()
        for expense in self:
            if expense.state != 'approved':
                raise UserError(_("%s is not approved: only an approval can be taken back.",
                                  expense.name or expense.display_name))
            # Odoo 20 keeps the state "approved" under a posted entry: taking the approval back would
            # leave the expense on the entry and out of the re-invoicing line.
            if expense.sudo().account_move_id.filtered(lambda move: move.state != 'draft'):
                raise UserError(_("%s is already posted: an approval cannot be taken back.",
                                  expense.name or expense.display_name))
        self._expense_scan_check_not_invoiced({'approval_state': 'submitted'})
        # The entry made at the approval goes with it; the expenses sharing it get a new one.
        drafts = self.sudo().account_move_id.filtered(lambda m: m.state == 'draft')
        sharing = drafts.expense_ids - self
        drafts.unlink()
        self.sudo().write({'approval_state': 'submitted', 'approval_date': False})
        if sharing:
            sharing._create_move()
        self.sudo().update_activities_and_mails()
        return True

    @api.model
    def expense_scan_order_warning(self, order_id, button_name=None):
        """Text to confirm before invoicing an order, or False.

        Asked by the "Create Invoice" button of the sales order: expenses of
        its missions still wait for the manager or for a decision, and the
        expense line will not carry them.
        """
        if 'sale.order' not in self.env:
            return False
        action = self.env.ref('sale.action_view_sale_advance_payment_inv', raise_if_not_found=False)
        if not action or str(action.id) != str(button_name):
            return False
        order = self.env['sale.order'].browse(order_id).exists()
        if not order or not order.company_id.expense_scan_reinvoice:
            return False
        projects = self._expense_scan_projects_of(order)
        waiting = self._expense_scan_waiting(projects, order.company_id, order) if projects else False
        if not waiting:
            return False
        return _(
            "%(count)s expense(s) of this order's missions wait for the manager or for a "
            "decision. The expense line does not include them yet.",
            count=len(waiting))

    # Recent Odoo 20 keeps an expense paid by the employee "approved" under a posted entry: the buttons
    # that depend on the posting read it from the entry.
    expense_scan_posted = fields.Boolean("Entry posted", compute='_compute_expense_scan_posted')

    @api.depends('account_move_id.state')
    def _compute_expense_scan_posted(self):
        for expense in self:
            expense.expense_scan_posted = expense.sudo().account_move_id.state == 'posted'

    # ------------------------------------------------------------------
    # Deciding at approval
    # ------------------------------------------------------------------

    def _expense_scan_check_decided(self):
        """The manager settles the re-invoicing when approving."""
        undecided = self.filtered(
            lambda e: e.company_id.expense_scan_reinvoice and e.reinvoice_mode == 'todo')
        if undecided:
            raise UserError(_(
                "Decide whether to re-invoice these expenses before approving them "
                "(Yes or No, in the Re-invoice column of the list or in the expense):\n%s",
                "\n".join("- %s" % (e.name or e.display_name) for e in undecided[:20])))

    def _do_approve(self):
        self._expense_scan_check_decided()
        # Odoo approves the expenses one by one: the order lines are updated once, at the end.
        # Odoo 20 makes one entry for all the employee's expenses approved together, and posts it as a
        # whole. An expense the module may hold back (re-invoiced on a project) gets an entry of its own:
        # posting it, refusing it or taking its approval back leaves the others alone.
        own_entry = self.filtered(lambda e: e.company_id.expense_scan_reinvoice and e.reinvoice_mode == 'project')
        with self._expense_scan_batch_sync():
            for expense in own_entry:
                super(HrExpense, expense)._do_approve()
            rest = self - own_entry
            if rest:
                super(HrExpense, rest)._do_approve()

    # ------------------------------------------------------------------
    # Toggle in the list
    # ------------------------------------------------------------------

    def action_expense_scan_set_reinvoice(self, mode=None):
        """Set the re-invoicing of the expenses from the list.

        Without ``mode``, the next answer in the loop "to decide, no, yes".
        "Yes" looks for the project of the receipt date, as the scan does;
        without a project found, the expense has to be opened. An approved
        expense stays decided, so the loop skips "to decide" for it.
        """
        if mode not in (None, 'project', 'none', 'todo'):
            raise UserError(_("Unknown choice."))
        with self._expense_scan_batch_sync():
            for expense in self:
                expense._expense_scan_apply_reinvoice(mode or expense._expense_scan_next_reinvoice())
        return True

    def action_expense_scan_set_reinvoice_many(self, mode):
        """The same answer for a selection; those that cannot take it are left.

        Returns the names of the expenses left aside, with the reason, so
        that the list can say which ones to open.
        """
        if mode not in ('project', 'none', 'todo'):
            raise UserError(_("Unknown choice."))
        left = []
        with self._expense_scan_batch_sync():
            for expense in self:
                try:
                    with self.env.cr.savepoint():
                        expense._expense_scan_apply_reinvoice(mode)
                except (UserError, AccessError) as error:
                    left.append(str(error.args[0] if error.args else error))
        return {'done': len(self) - len(left), 'left': left}

    def _expense_scan_apply_reinvoice(self, choice):
        self.ensure_one()
        if not self.is_editable and not self.env.su:
            raise AccessError(_("You cannot edit this expense."))
        # An expense is locked once its entry is posted, even when Odoo 20 still shows it approved.
        if self.state in ('posted', 'in_payment', 'paid', 'refused') or self.expense_scan_invoice_id                 or self.sudo().account_move_id.state == 'posted':
            raise UserError(_("The re-invoicing of %s can no longer change.", self.name))
        if choice == 'todo' and self.state == 'approved':
            raise UserError(_("%s is approved: its re-invoicing has to stay decided.", self.name))
        values = {'reinvoice_mode': choice}
        if choice == 'project':
            project = self.project_id or self._expense_scan_find_project(self.date)
            if not project:
                raise UserError(_(
                    "No project found for %s: open the expense and choose one.", self.name))
            values = self._expense_scan_project_values(project, reinvoice=True)
        # "To decide" keeps the project: the loop must be able to come back to "yes".
        self.write(values)

    # ------------------------------------------------------------------
    # Reimbursing the employee
    # ------------------------------------------------------------------

    def action_expense_scan_pay(self):
        """Reimburse the employee for a selection in one go.

        Approved expenses are posted first; then one payment per employee
        settles them together with the expenses already posted (those an
        invoice posted, for instance).
        """
        if not self.env.su and not self.env.user.has_group('account.group_account_invoice'):
            raise AccessError(_("Only accountants can reimburse the employees."))
        expenses = self.filtered(lambda e: e.payment_mode == 'own_account')
        if not expenses:
            raise UserError(_("Select expenses paid by the employee."))
        wrong = expenses.filtered(lambda e: e.state not in ('approved', 'posted'))
        if wrong:
            raise UserError(_(
                "Only approved or posted expenses can be paid:\n%s",
                "\n".join("- %s" % (e.name or e.display_name) for e in wrong[:20])))
        to_post = expenses.filtered(lambda e: e.state == 'approved')
        if to_post:
            to_post._expense_scan_post_entries()
        moves = expenses.account_move_id.filtered(
            lambda m: m.state == 'posted' and m.payment_state in ('not_paid', 'partial'))
        if not moves:
            raise UserError(_("These expenses are already paid."))
        action = moves.action_register_payment()
        action['context'] = dict(action.get('context') or {}, default_group_payment=True)
        return action

    def _expense_scan_next_reinvoice(self):
        """To decide, then no, then yes, then to decide again.

        An approved expense stays decided: its answer goes from yes back to no.
        """
        self.ensure_one()
        order = {'todo': 'none', 'none': 'project', 'project': 'todo'}
        choice = order.get(self.reinvoice_mode, 'none')
        if choice == 'todo' and self.state == 'approved':
            choice = 'none'
        return choice
