# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Exchange rates of the European Central Bank, without network access."""
from datetime import date
from unittest.mock import patch

from odoo.tests import common, tagged

from ..models.currency_rates import parse_ecb

ECB_XML = """<?xml version="1.0" encoding="UTF-8"?>
<gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
                 xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref">
  <Cube>
    <Cube time="2026-09-02">
      <Cube currency="USD" rate="1.1000"/><Cube currency="SEK" rate="11.00"/>
      <Cube currency="XTZ" rate="%(xtz)s"/>
    </Cube>
    <Cube time="2026-09-01">
      <Cube currency="USD" rate="1.0900"/><Cube currency="SEK" rate="11.10"/>
    </Cube>
  </Cube>
</gesmes:Envelope>"""


@tagged('post_install', '-at_install')
class TestEcbRates(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.Currency = cls.env['res.currency']
        # Test currency, without any rate: never touched by other data.
        cls.xtz = cls.Currency.create({'name': 'XTZ', 'symbol': 'Tz', 'active': True})
        cls.employee = cls.env['hr.employee'].create({'name': "Nils Kurs"})
        cls.product = cls.env['product.product'].create({
            'name': "Kurs", 'can_be_expensed': True, 'supplier_taxes_id': [(5, 0, 0)]})

    def daily(self):
        """Two days of rates; XTZ worth half the company currency."""
        base = self.company.currency_id.name
        values = {date(2026, 9, 2): {'EUR': 1.0, 'USD': 1.1, 'SEK': 11.0},
                  date(2026, 9, 1): {'EUR': 1.0, 'USD': 1.09, 'SEK': 11.1}}
        if base not in values[date(2026, 9, 2)]:
            self.skipTest("company currency not in the sample")
        values[date(2026, 9, 2)]['XTZ'] = 2.0 * values[date(2026, 9, 2)][base]
        return values

    def test_the_ecb_file_is_read(self):
        rates = parse_ecb(ECB_XML % {'xtz': '2.0'})
        self.assertEqual(rates[date(2026, 9, 2)]['USD'], 1.1)
        self.assertEqual(rates[date(2026, 9, 1)]['EUR'], 1.0)
        self.assertNotIn('XTZ', rates[date(2026, 9, 1)])

    def test_rates_are_created_once(self):
        created = self.Currency._expense_scan_create_ecb_rates(
            self.daily(), self.company, self.xtz)
        self.assertEqual(len(created), 1)
        self.assertAlmostEqual(created.rate, 2.0)
        again = self.Currency._expense_scan_create_ecb_rates(
            self.daily(), self.company, self.xtz)
        self.assertFalse(again)

    def test_a_draft_expense_counted_one_for_one_is_converted(self):
        """10 XTZ recorded before any rate: 5 in the company currency afterwards."""
        expense = self.env['hr.expense'].create({
            'name': "Kurs", 'employee_id': self.employee.id, 'product_id': self.product.id,
            'currency_id': self.xtz.id, 'total_amount_currency': 10.0,
            'date': date(2026, 9, 2)})
        self.assertEqual(expense.total_amount, 10.0)
        self.Currency._expense_scan_create_ecb_rates(self.daily(), self.company, self.xtz)
        self.assertAlmostEqual(expense.total_amount, 5.0)

    def test_the_task_needs_no_network_to_fail_quietly(self):
        self.company.expense_scan_ecb_rates = True
        Model = type(self.Currency)
        with patch.object(Model, '_expense_scan_ecb_download', autospec=True,
                          side_effect=OSError("no network")):
            self.Currency._cron_expense_scan_ecb_rates()  # no exception
        base = self.company.currency_id.name
        if base not in ('EUR', 'USD', 'SEK'):
            self.skipTest("company currency not in the sample")
        xtz = {'EUR': '2.0', 'USD': '2.2', 'SEK': '22.0'}[base]
        with patch.object(Model, '_expense_scan_ecb_download', autospec=True,
                          return_value=ECB_XML % {'xtz': xtz}):
            self.Currency._cron_expense_scan_ecb_rates()
        rate = self.env['res.currency.rate'].search([
            ('currency_id', '=', self.xtz.id), ('company_id', '=', self.company.id)])
        self.assertAlmostEqual(rate.rate, 2.0)

    def test_an_old_expense_gets_the_rate_of_its_day(self):
        """A receipt of 2024: converted at its day's rate, not at the oldest rate known."""
        import io
        import zipfile
        base = self.company.currency_id.name
        unit = {'EUR': 1.0, 'USD': 1.05, 'SEK': 11.5}.get(base)
        if not unit:
            self.skipTest("company currency not in the sample")
        self.company.expense_scan_ecb_rates = True
        expense = self.env['hr.expense'].create({
            'name': "Gammal", 'employee_id': self.employee.id, 'product_id': self.product.id,
            'currency_id': self.xtz.id, 'total_amount_currency': 10.0,
            'date': date(2024, 11, 28)})
        history = io.BytesIO()
        with zipfile.ZipFile(history, 'w') as archive:
            archive.writestr('eurofxref-hist.csv', (
                "Date,USD,SEK,XTZ,\n"
                # XTZ worth half the company currency on 2024-11-28.
                "2024-11-28,1.05,11.5,%s,\n" % (2 * unit)
                + "2024-11-27,1.04,11.4,N/A,\n"))
        daily = ECB_XML % {'xtz': {'EUR': '3.0', 'USD': '3.3', 'SEK': '33.0'}[base]}
        Model = type(self.Currency)
        with patch.object(Model, '_expense_scan_ecb_download', autospec=True, return_value=daily), \
                patch.object(Model, '_expense_scan_ecb_history_download', autospec=True,
                             return_value=history.getvalue()):
            self.Currency._cron_expense_scan_ecb_rates()
        self.assertAlmostEqual(expense.total_amount, 5.0)

    # -- a gap in the rates, a rate from later ----------------------------------------------

    def run_task_with_history(self, unit):
        """The daily task, with a history where XTZ is worth half the company currency on 2024-11-28."""
        import io
        import zipfile
        history = io.BytesIO()
        with zipfile.ZipFile(history, 'w') as archive:
            archive.writestr('eurofxref-hist.csv', (
                "Date,USD,SEK,XTZ,\n2024-11-28,1.05,11.5,%s,\n2024-11-27,1.05,11.5,%s,\n"
                "2024-01-10,1.04,11.4,%s,\n" % (2 * unit, 2 * unit, 4 * unit)))
        daily = ECB_XML % {'xtz': '3.0'}
        Model = type(self.Currency)
        with patch.object(Model, '_expense_scan_ecb_download', autospec=True, return_value=daily), \
                patch.object(Model, '_expense_scan_ecb_history_download', autospec=True,
                             return_value=history.getvalue()):
            self.Currency._cron_expense_scan_ecb_rates()

    def unit(self):
        unit = {'EUR': 1.0, 'USD': 1.05, 'SEK': 11.5}.get(self.company.currency_id.name)
        if not unit:
            self.skipTest("company currency not in the sample")
        self.company.expense_scan_ecb_rates = True
        return unit

    def test_a_gap_longer_than_the_daily_file_is_filled(self):
        """The task stopped for months: a receipt of the gap takes its day's rate, not the last one before."""
        unit = self.unit()
        # A rate from before the gap: XTZ worth a quarter of the company currency.
        self.env['res.currency.rate'].create({'currency_id': self.xtz.id, 'company_id': self.company.id,
                                              'name': '2024-01-10', 'rate': 4.0})
        expense = self.env['hr.expense'].create({
            'name': "Lucka", 'employee_id': self.employee.id, 'product_id': self.product.id,
            'currency_id': self.xtz.id, 'total_amount_currency': 10.0, 'date': date(2024, 11, 28)})
        self.assertAlmostEqual(expense.total_amount, 2.5)
        # Submitted, not posted (submitting would approve and post it at once where nobody approves).
        expense.approval_state = 'submitted'
        self.assertFalse(expense.account_move_id)
        self.run_task_with_history(unit)
        self.assertAlmostEqual(expense.total_amount, 5.0)

    def test_an_amount_converted_by_hand_is_kept(self):
        unit = self.unit()
        self.env['res.currency.rate'].create({'currency_id': self.xtz.id, 'company_id': self.company.id,
                                              'name': '2024-01-10', 'rate': 4.0})
        expense = self.env['hr.expense'].create({
            'name': "Hand", 'employee_id': self.employee.id, 'product_id': self.product.id,
            'currency_id': self.xtz.id, 'total_amount_currency': 10.0, 'date': date(2024, 11, 28)})
        expense.total_amount = 4.2
        self.run_task_with_history(unit)
        self.assertAlmostEqual(expense.total_amount, 4.2)

    def test_a_rate_from_after_the_expense_does_not_count(self):
        expense = self.env['hr.expense'].create({
            'name': "Senare", 'employee_id': self.employee.id, 'product_id': self.product.id,
            'currency_id': self.xtz.id, 'total_amount_currency': 10.0, 'date': date(2024, 11, 28)})
        self.env['res.currency.rate'].create({'currency_id': self.xtz.id, 'company_id': self.company.id,
                                              'name': '2025-03-01', 'rate': 2.0})
        self.assertTrue(expense._expense_scan_missing_rate())
        self.env['res.currency.rate'].create({'currency_id': self.xtz.id, 'company_id': self.company.id,
                                              'name': '2024-11-20', 'rate': 2.0})
        self.assertFalse(expense._expense_scan_missing_rate())

    def run_task_daily_only(self, xtz):
        daily = ECB_XML % {'xtz': xtz}
        Model = type(self.Currency)
        with patch.object(Model, '_expense_scan_ecb_download', autospec=True, return_value=daily):
            self.Currency._cron_expense_scan_ecb_rates()

    def daily_xtz(self):
        """XTZ worth half the company currency in the daily sample, whatever that currency is."""
        base = self.company.currency_id.name
        value = {'EUR': '2.0', 'USD': '2.2', 'SEK': '22.0'}.get(base)
        if not value:
            self.skipTest("company currency not in the sample")
        self.company.expense_scan_ecb_rates = True
        return value

    def test_an_outage_of_the_task_leaves_no_receipt_at_the_old_rate(self):
        """A receipt of the last ninety days converted before the outage is converted again at its day's rate."""
        xtz = self.daily_xtz()
        # The last rate known before the outage: XTZ worth a quarter of the company currency.
        self.env['res.currency.rate'].create({'currency_id': self.xtz.id, 'company_id': self.company.id,
                                              'name': '2026-08-20', 'rate': 4.0})
        expense = self.env['hr.expense'].create({
            'name': "Avbrott", 'employee_id': self.employee.id, 'product_id': self.product.id,
            'currency_id': self.xtz.id, 'total_amount_currency': 10.0, 'date': date(2026, 9, 3)})
        self.assertAlmostEqual(expense.total_amount, 2.5)
        expense.approval_state = 'submitted'
        self.run_task_daily_only(xtz)
        self.assertAlmostEqual(expense.total_amount, 5.0)

    def test_an_amount_typed_by_hand_survives_an_outage_repair(self):
        xtz = self.daily_xtz()
        self.env['res.currency.rate'].create({'currency_id': self.xtz.id, 'company_id': self.company.id,
                                              'name': '2026-08-20', 'rate': 4.0})
        expense = self.env['hr.expense'].create({
            'name': "Manuell", 'employee_id': self.employee.id, 'product_id': self.product.id,
            'currency_id': self.xtz.id, 'total_amount_currency': 10.0, 'date': date(2026, 9, 3)})
        expense.total_amount = 4.2
        self.run_task_daily_only(xtz)
        self.assertAlmostEqual(expense.total_amount, 4.2)

    def test_a_branch_does_not_stop_the_task(self):
        """A company with a parent company reads the parent's rates: the task creates them there, no error."""
        xtz = self.daily_xtz()
        branch = self.env['res.company'].create({
            'name': "Filial", 'parent_id': self.company.id, 'currency_id': self.company.currency_id.id,
            'expense_scan_ecb_rates': True})
        self.run_task_daily_only(xtz)
        Rate = self.env['res.currency.rate']
        self.assertTrue(Rate.search([('currency_id', '=', self.xtz.id), ('company_id', '=', self.company.id)]))
        self.assertFalse(Rate.search([('currency_id', '=', self.xtz.id), ('company_id', '=', branch.id)]))
