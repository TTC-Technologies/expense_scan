# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Exchange rates of the European Central Bank.

Odoo Community updates no exchange rate on its own. Without a rate, a
receipt in euros scanned by a Swedish company is converted one for one: the
list shows 29.19 kr for 29.19 EUR. The reference rates of the ECB, free and
without an account, cover about thirty currencies.

The download is the module's only network request: it happens in a
scheduled task, never while a receipt is read, and sends nothing but the
request for a public file.
"""
import csv
import io
import logging
import xml.etree.ElementTree as ET
import zipfile
from datetime import date

import requests

from odoo import api, fields, models
from odoo.tools import format_amount, format_date

_logger = logging.getLogger(__name__)

#: Reference rates of the last ninety days: a receipt a few weeks old is
#: converted at the rate of its own day.
ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist-90d.xml"
#: Every rate since 1999 (about 600 KB): only downloaded for an expense older
#: than the rates already known.
ECB_HISTORY_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-hist.zip"
ECB_TIMEOUT = 15
#: Days without a published rate that are not a gap: a weekend, or Easter (Thursday to Tuesday).
ECB_CLOSED_DAYS = 5
#: Currencies the ECB published once and no longer does: only their history file has their rates.
ECB_DISCONTINUED = {'BGN', 'CYP', 'EEK', 'HRK', 'LTL', 'LVL', 'MTL', 'ROL', 'RUB', 'SIT', 'SKK', 'TRL'}


def parse_ecb(xml_text):
    """``{date: {code: units per euro}}`` from an ECB reference rates file."""
    rates = {}
    for day in ET.fromstring(xml_text).iter():
        if not day.tag.endswith('Cube') or 'time' not in day.attrib:
            continue
        values = {cube.attrib['currency']: float(cube.attrib['rate'])
                  for cube in day if 'currency' in cube.attrib}
        values['EUR'] = 1.0
        rates[date.fromisoformat(day.attrib['time'])] = values
    return rates


def parse_ecb_history(zip_bytes):
    """``{date: {code: units per euro}}`` from the ECB history archive (CSV)."""
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        text = archive.read(archive.namelist()[0]).decode('utf-8')
    rates = {}
    for row in csv.DictReader(io.StringIO(text)):
        day = row.pop('Date', None)
        if not day:
            continue
        values = {}
        for code, value in row.items():
            try:
                values[(code or '').strip()] = float(value)
            except (TypeError, ValueError):
                continue  # "N/A", or the empty last column
        values['EUR'] = 1.0
        rates[date.fromisoformat(day.strip())] = values
    return rates


class ResCurrency(models.Model):
    _inherit = 'res.currency'

    @api.model
    def _expense_scan_ecb_download(self):
        response = requests.get(ECB_URL, timeout=ECB_TIMEOUT)
        response.raise_for_status()
        return response.text

    @api.model
    def _cron_expense_scan_ecb_rates(self):
        """Create the missing rates of the active currencies, for each company
        that asked for them."""
        companies = self.env['res.company'].search([('expense_scan_ecb_rates', '=', True)])
        if not companies:
            return
        try:
            daily = parse_ecb(self._expense_scan_ecb_download())
        except Exception:  # noqa: BLE001 - no network, ECB unavailable: next run
            _logger.warning("ECB exchange rates not downloaded", exc_info=True)
            return
        currencies = self.search([])
        # A branch reads the rates of its parent company: create them once, on the root.
        for company in companies.root_id:
            self._expense_scan_create_ecb_rates(daily, company, currencies)
        published = {code for values in daily.values() for code in values}
        self._expense_scan_backfill_old_expenses(companies, published)

    @api.model
    def _expense_scan_ecb_history_download(self):
        response = requests.get(ECB_HISTORY_URL, timeout=ECB_TIMEOUT * 4)
        response.raise_for_status()
        return response.content

    @api.model
    def _expense_scan_backfill_old_expenses(self, companies, published):
        """Rate of its own day for an expense not posted yet, whatever the gap in the rates known.

        Without it, Odoo converts a receipt of 2024 at the oldest rate it has, from months later; and
        when the task stopped for longer than the ninety days of the daily file, the receipts of that gap
        at the last rate before it. The whole history is downloaded only then, and only the rates of the
        days concerned are created. A posted expense is never touched, nor an amount converted by hand.
        """
        Rate = self.env['res.currency.rate'].sudo()
        history = None
        for company in companies:
            expenses = self.env['hr.expense'].sudo().search([
                ('company_id', '=', company.id), ('state', 'in', ('draft', 'submitted', 'approved')),
                ('currency_id', '!=', company.currency_id.id), ('date', '!=', False)])
            old, stale = [], []
            rate_company = company.root_id
            for expense in expenses:
                if expense.account_move_id.state == 'posted':
                    continue
                known = Rate.search([('currency_id', '=', expense.currency_id.id),
                                     ('company_id', '=', rate_company.id),
                                     ('name', '<=', expense.date)], order='name desc', limit=1)
                company_currency = company.currency_id
                automatic = expense.currency_id._convert(
                    expense.total_amount_currency, company_currency, company, expense.date)
                # The ECB publishes on working days: a few days without a rate are the weekend or a
                # holiday (Easter: Thursday to Tuesday), more is a gap.
                gap = not known or (expense.date - known.name).days > ECB_CLOSED_DAYS
                if not gap and company_currency.compare_amounts(expense.total_amount, automatic) == 0:
                    continue
                if not self._expense_scan_is_automatic_amount(expense, company, rate_company):
                    continue  # converted by hand: kept
                if gap:
                    # A currency the ECB never published (dirham...) is not looked for in the whole history
                    # every night.
                    if {expense.currency_id.name, company_currency.name} - published - ECB_DISCONTINUED:
                        continue
                    old.append(expense)
                else:
                    # The rate of its day exists (the daily file filled it after an outage) but the amount
                    # was converted before, at the last rate then known: convert it again.
                    stale.append(expense)
            for expense in stale:
                self._expense_scan_reconvert(expense, company)
            if not old:
                continue
            if history is None:
                try:
                    history = parse_ecb_history(self._expense_scan_ecb_history_download())
                except Exception:  # noqa: BLE001 - next run
                    _logger.warning("ECB rate history not downloaded", exc_info=True)
                    return
            for expense in old:
                days = [day for day in history
                        if day <= expense.date and expense.currency_id.name in history[day]]
                if not days:
                    continue
                # The rate of the day, and of the day published before: Odoo 20 converts at the last rate
                # before the date, Odoo 19 at the last one on the date or before.
                self._expense_scan_create_ecb_rates(
                    {day: history[day] for day in sorted(days)[-2:]}, rate_company, expense.currency_id)
                self._expense_scan_reconvert(expense, company)

    @api.model
    def _expense_scan_reconvert(self, expense, company):
        """Converted before at another day's rate: converted again at the rate of its day."""
        # The rates read before stay in the caches of the transaction (Odoo 20): read again.
        self.env.cr.cache.pop('res.currency.rate.values', None)
        self.env['res.currency'].invalidate_model(['rate', 'inverse_rate'])
        before = expense.total_amount
        expense.total_amount = expense.currency_id._convert(
            expense.total_amount_currency, company.currency_id, company, expense.date)
        # A draft is still being written; past it, somebody has read the amount: say that it changed.
        if expense.state != 'draft' and company.currency_id.compare_amounts(before, expense.total_amount):
            speaker = expense.with_context(lang=expense._expense_scan_policy_lang())
            speaker.message_post(body=speaker.env._(
                "Amount converted again at the European Central Bank rate of %(date)s: %(before)s became %(after)s.",
                date=format_date(speaker.env, expense.date),
                before=format_amount(speaker.env, before, company.currency_id),
                after=format_amount(speaker.env, expense.total_amount, company.currency_id)))

    @api.model
    def _expense_scan_is_automatic_amount(self, expense, company, rate_company):
        """True when the amount is one the module or Odoo computes: counted one for one, or converted at
        one of the rates known for the currency: the last one before an outage of the daily task, or the oldest
        one when the receipt predates them all (Odoo's choice).

        An amount typed by hand matches none of them and is never touched.
        """
        company_currency = company.currency_id
        if company_currency.compare_amounts(expense.total_amount, expense.total_amount_currency) == 0:
            return True
        rates = self.env['res.currency.rate'].sudo().search([
            ('currency_id', '=', expense.currency_id.id), ('company_id', '=', rate_company.id)],
            order='name desc', limit=400)
        return any(
            company_currency.compare_amounts(
                expense.total_amount,
                expense.currency_id._convert(
                    expense.total_amount_currency, company_currency, company, rate.name)) == 0
            for rate in rates)

    @api.model
    def _expense_scan_create_ecb_rates(self, daily, company, currencies):
        """Rates of ``currencies`` against the company currency, for each day
        of ``daily`` not known yet. Returns the rates created."""
        base = company.currency_id.name
        Rate = self.env['res.currency.rate'].sudo()
        existing = {(rate.currency_id.id, rate.name) for rate in Rate.search([
            ('company_id', '=', company.id), ('currency_id', 'in', currencies.ids)])}
        vals_list = []
        for day, values in daily.items():
            if base not in values:
                continue  # company currency not published by the ECB
            for currency in currencies:
                if currency == company.currency_id or currency.name not in values:
                    continue
                if (currency.id, day) in existing:
                    continue
                vals_list.append({
                    'currency_id': currency.id,
                    'company_id': company.id,
                    'name': day,
                    # Odoo: units of this currency for one unit of the
                    # company currency.
                    'rate': values[currency.name] / values[base],
                })
        return Rate.create(vals_list) if vals_list else Rate


class ResCurrencyRate(models.Model):
    _inherit = 'res.currency.rate'

    @api.model_create_multi
    def create(self, vals_list):
        rates = super().create(vals_list)
        rates._expense_scan_convert_draft_expenses()
        return rates

    def _expense_scan_convert_draft_expenses(self):
        """Convert the draft expenses still counted one for one.

        Odoo keeps the conversion of an existing expense: the rate is read
        back from the amount already converted. An expense recorded before
        any rate existed stays at one for one; its conversion is redone once
        a rate arrives. An amount converted by hand (another rate) is left.
        """
        Expense = self.env['hr.expense'].sudo()
        expenses = Expense.search([
            ('currency_id', 'in', self.currency_id.ids), ('state', '=', 'draft')])
        today = fields.Date.context_today(self)
        for expense in expenses:
            company_currency = expense.company_currency_id
            if expense.currency_id == company_currency \
                    or company_currency.compare_amounts(
                        expense.total_amount, expense.total_amount_currency) != 0:
                continue
            converted = expense.currency_id._convert(
                expense.total_amount_currency, company_currency,
                expense.company_id, expense.date or today)
            if company_currency.compare_amounts(converted, expense.total_amount_currency):
                expense.total_amount = converted
