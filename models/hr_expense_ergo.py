# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Help on the expense: amounts that do not add up, the mission of the day, submitting the drafts at once.

Nothing here changes an amount, and no customer is set without the user asking for it.
"""
from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..ocr import parser

#: Above this gap, the amounts of the receipt do not add up (rounding line by line stays below).
AMOUNT_TOLERANCE = 0.02


class HrExpense(models.Model):
    _inherit = 'hr.expense'

    expense_scan_amount_warning = fields.Char(
        string="Amounts to check", compute='_compute_expense_scan_amount_warning',
        help="The amount before tax and the tax printed on the receipt do not add up to the total.")
    expense_scan_mission_label = fields.Char(
        string="Mission of the day", compute='_compute_expense_scan_mission_label', compute_sudo=False,
        help="Customer of the mission at the date of the expense, offered when none is set.")

    # ------------------------------------------------------------------
    # Before tax + tax against the total
    # ------------------------------------------------------------------

    def _expense_scan_receipt_amounts(self, result):
        """What the receipt prints besides its total, kept with the values read."""
        net = parser.extract_net_amount(result.lines)
        if net is None or (result.value('tax_rate') is None and result.value('tax_rate_max') is not None):
            return {}  # several rates: a single amount before tax is only one of them
        return {'receipt_net': net, 'receipt_tax': result.value('tax_amount')}

    @api.depends('expense_scan_read_values', 'total_amount_currency', 'scan_tax_amount', 'currency_id', 'state')
    @api.depends_context('lang')
    def _compute_expense_scan_amount_warning(self):
        for expense in self:
            expense.expense_scan_amount_warning = expense._expense_scan_amount_gap_text()

    def _expense_scan_amount_gap_text(self):
        self.ensure_one()
        if self.state not in ('draft', 'submitted'):
            return False
        net = self._expense_scan_read_value('receipt_net')
        tax = self._expense_scan_read_value('receipt_tax')
        company = self.company_id or self.env.company
        if company.expense_scan_apply_tax and self.scan_tax_amount:
            tax = self.scan_tax_amount  # the amount corrected by the user wins over the one read
        total = self.total_amount_currency
        if not (net and tax and total):
            return False
        gap = total - net - tax
        if abs(gap) <= AMOUNT_TOLERANCE + 1e-9:
            return False
        return _(
            "Before tax (%(net)s) plus tax (%(tax)s) makes %(sum)s, the total is %(total)s: a gap of %(gap)s. "
            "Check the amounts on the receipt.",
            net=self._expense_scan_money(net), tax=self._expense_scan_money(tax),
            sum=self._expense_scan_money(net + tax), total=self._expense_scan_money(total),
            gap=self._expense_scan_money(abs(gap)))

    # ------------------------------------------------------------------
    # The customer of the mission of the day, on request
    # ------------------------------------------------------------------

    def _expense_scan_mission_depends(self):
        names = ['date', 'employee_id', 'product_id', 'project_id', 'state']
        return names + [name for name in ('sale_order_id',) if name in self._fields]

    @api.depends(lambda self: self._expense_scan_mission_depends())
    @api.depends_context('lang', 'uid')
    def _compute_expense_scan_mission_label(self):
        for expense in self:
            found = expense._expense_scan_mission_customer()
            expense.expense_scan_mission_label = _(
                "Apply the customer of the mission: %s", found[2].sudo().display_name) if found else False

    def _expense_scan_mission_customer(self):
        """``(project, order, customer)`` to offer on this expense, or ``None``.

        With the re-invoicing of the module, the customer comes with the project; without it, with the sales
        order of Odoo's "Customer to Reinvoice" field. Never applied by itself.
        """
        self.ensure_one()
        company = self.company_id or self.env.company
        if self.state != 'draft' or not self.employee_id or not self.is_editable or 'sale.order' not in self.env:
            return None
        if company.expense_scan_reinvoice:
            if self.project_id or self.reinvoice_mode == 'todo':
                return None
        elif 'sale_order_id' not in self._fields or not self.can_be_reinvoiced or self.sale_order_id:
            return None
        project = self._expense_scan_find_project(self.date or fields.Date.context_today(self))
        if not project or 'reinvoiced_sale_order_id' not in project._fields:
            return None
        project = project.sudo()
        order = project.reinvoiced_sale_order_id
        if not order or order.state != 'sale' or order.company_id != company:
            return None
        return project, order, order.partner_id

    def action_expense_scan_apply_mission(self):
        """The user takes the customer offered."""
        self.ensure_one()
        self.check_access('write')
        found = self._expense_scan_mission_customer()
        if not found:
            raise UserError(_("No mission customer can be applied to this expense."))
        project, order, _customer = found
        if (self.company_id or self.env.company).expense_scan_reinvoice:
            # Elevated rights, as the scan does: the analytic account and the order are not the employee's.
            self.sudo().write(self._expense_scan_project_values(project.with_env(self.env)))
        else:
            self.write({'sale_order_id': order.id})
        return True

    # ------------------------------------------------------------------
    # Submit the drafts at once
    # ------------------------------------------------------------------

    def _expense_scan_incomplete_reason(self):
        """Why a draft cannot go up without being opened, ``False`` if it can."""
        self.ensure_one()
        if not self.product_id:
            return _("no category")
        if self.currency_id.is_zero(self.total_amount_currency):
            return _("no amount")
        if self.scan_state == 'running':
            return _("receipt being read")
        if self.expense_scan_date_state == 'missing':
            return _("date to confirm")
        if self.expense_scan_todo_pending:
            return _("points to check")
        if self.expense_scan_amount_warning:
            return _("amounts that do not add up")
        if self.expense_scan_nights_required and not self.expense_scan_nights:
            return _("number of nights missing")
        if self.expense_scan_reinvoice and self.reinvoice_mode == 'project' and not self.project_id:
            return _("project missing")
        if self.expense_scan_route_corrected and not (self.expense_scan_route_reason or '').strip():
            return _("reason of the distance missing")
        if self.scan_tax_amount and not self.tax_ids and not self.expense_scan_no_vat:
            return _("tax rate missing")
        return False

    def action_expense_scan_submit_drafts(self):
        """Submit the complete drafts of the user, and say how many stay and why.

        The selection is ignored: the button of the cards has none.
        """
        drafts = self.search([('state', '=', 'draft'), ('employee_id.user_id', '=', self.env.uid),
                              ('company_id', 'in', self.env.companies.ids)])
        sent, left = 0, []
        for expense in drafts:
            reason = expense._expense_scan_incomplete_reason()
            if not reason:
                try:
                    with self.env.cr.savepoint():
                        expense.action_submit()
                    sent += 1
                    continue
                except UserError as error:  # what Odoo or another module refuses
                    reason = str(error)
            left.append("%s (%s)" % (expense.name, reason))
        if not drafts:
            message = _("No draft expense to submit.")
        else:
            message = _("Expenses submitted: %s.", sent)
            if left:
                shown = ", ".join(left[:5]) + (", ..." if len(left) > 5 else "")
                message = "%s %s" % (message, _("Left in draft: %(count)s. %(details)s", count=len(left),
                                                details=shown))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'type': 'warning' if left else 'success',
                'sticky': bool(left),
                'message': message,
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }
