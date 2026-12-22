# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Defects left over from the reviews of the 3.x series, without network access."""
import io
import zipfile
from datetime import date
from unittest.mock import patch

from odoo.tests import common, new_test_user, tagged

from ..ocr import preprocess
from .test_currency_rates import ECB_XML
from .test_mileage_route import FakeMap, OSRM


@tagged('post_install', '-at_install')
class TestAnomalies(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, lang='en_US', no_reset_password=True))
        cls.company = cls.env.company
        cls.employee = cls.env['hr.employee'].create({'name': "Ada Anomalie"})
        cls.product = cls.env['product.product'].create({
            'name': "Anomalie", 'can_be_expensed': True, 'supplier_taxes_id': [(5, 0, 0)]})

    def expense(self, **values):
        return self.env['hr.expense'].create(dict(
            {'name': "Anomalie", 'employee_id': self.employee.id, 'product_id': self.product.id}, **values))

    # -- exchange rates ----------------------------------------------------------------------------

    def currency(self, code):
        currency = self.env['res.currency'].with_context(active_test=False).search([('name', '=', code)])
        if currency:
            currency.active = True
            return currency
        return self.env['res.currency'].create({'name': code, 'symbol': code})

    def run_task(self, history=None):
        """The daily task; returns how many times the history was asked for."""
        base = self.company.currency_id.name
        value = {'EUR': '2.0', 'USD': '2.2', 'SEK': '22.0'}.get(base)
        if not value:
            self.skipTest("company currency not in the sample")
        self.company.expense_scan_ecb_rates = True
        Model = type(self.env['res.currency'])
        with patch.object(Model, '_expense_scan_ecb_download', autospec=True,
                          return_value=ECB_XML % {'xtz': value}), \
                patch.object(Model, '_expense_scan_ecb_history_download', autospec=True,
                             side_effect=OSError("no network") if history is None else None,
                             return_value=history) as asked:
            self.env['res.currency']._cron_expense_scan_ecb_rates()
        return asked.call_count

    def test_a_submitted_expense_converted_again_says_so(self):
        xtz = self.currency('XTZ')
        self.env['res.currency.rate'].create({'currency_id': xtz.id, 'company_id': self.company.id,
                                              'name': '2026-08-20', 'rate': 4.0})
        expense = self.expense(currency_id=xtz.id, total_amount_currency=10.0, date=date(2026, 9, 3))
        expense.approval_state = 'submitted'
        before = expense.message_ids
        # The message is written in the language of the employee: pinned, whatever the database is in.
        with patch.object(type(expense), '_expense_scan_policy_lang', lambda model: 'en_US'):
            self.run_task()
        self.assertAlmostEqual(expense.total_amount, 5.0)
        said = (expense.message_ids - before).mapped('body')
        self.assertTrue(any("converted again" in body for body in said), said)

    def test_a_currency_never_published_does_not_ask_for_the_history(self):
        never = self.currency('XQZ')
        self.expense(currency_id=never.id, total_amount_currency=10.0, date=date(2024, 11, 28))
        self.assertEqual(self.run_task(), 0)

    def test_a_discontinued_currency_still_asks_for_the_history(self):
        kuna = self.currency('HRK')
        self.env['res.currency.rate'].search([('currency_id', '=', kuna.id)]).unlink()
        self.expense(currency_id=kuna.id, total_amount_currency=10.0, date=date(2022, 11, 28))
        history = io.BytesIO()
        with zipfile.ZipFile(history, 'w') as archive:
            archive.writestr('eurofxref-hist.csv', "Date,USD,SEK,HRK,\n2022-11-28,1.05,10.9,7.55,\n")
        self.assertEqual(self.run_task(history.getvalue()), 1)

    # -- mileage scales ----------------------------------------------------------------------------

    def company_of(self, country, name):
        return self.env['res.company'].create({'name': name, 'country_id': self.env.ref(country).id})

    def test_the_electric_increase_keeps_its_decimals(self):
        company = self.company_of('base.fr', "Societe electrique")
        vehicle = self.env['expense.mileage.vehicle'].search([
            ('company_id', '=', company.id), ('vehicle_type', '=', 'motorcycle'), ('electric', '=', True),
            ('power_from', '=', 0)])
        lines = vehicle.scale_ids.line_ids.sorted('distance_from')
        self.assertAlmostEqual(lines[1].rate, 0.1188, places=4)
        self.assertAlmostEqual(lines[1].fixed, 1069.2, places=2)

    def test_an_electric_vehicle_without_electric_scale_takes_the_general_one(self):
        company = self.company_of('base.uk', "Electric Ltd")
        Vehicle = self.env['expense.mileage.vehicle']
        for vehicle_type in ('car', 'motorcycle'):
            general = Vehicle._category_for(company, 0, False, vehicle_type)
            self.assertTrue(general)
            self.assertEqual(Vehicle._category_for(company, 0, True, vehicle_type), general)

    def test_a_category_entered_by_hand_does_not_break_the_two_wheelers(self):
        company = self.env['res.company'].create({'name': "Saisie main"})
        Vehicle = self.env['expense.mileage.vehicle']
        mine = Vehicle.create({'name': "Motorcycle over 5 CV", 'company_id': company.id})
        company.country_id = self.env.ref('base.fr')
        self.env['expense.mileage.scale'].with_context(lang='en_US')._expense_scan_scale_init_two_wheelers(company)
        same = Vehicle.search([('company_id', '=', company.id), ('name', '=', "Motorcycle over 5 CV")])
        self.assertEqual(same, mine)
        self.assertTrue(Vehicle.search_count([('company_id', '=', company.id), ('vehicle_type', '=', 'moped')]))

    # -- scan --------------------------------------------------------------------------------------

    def attach(self, expense, name, raw, mimetype):
        attachment = self.env['ir.attachment'].create(
            {'name': name, 'raw': raw, 'mimetype': mimetype, 'res_model': 'hr.expense', 'res_id': expense.id})
        expense.message_main_attachment_id = attachment
        return attachment

    def test_a_sheet_kept_with_an_expense_entered_by_hand_is_no_failed_scan(self):
        expense = self.expense(total_amount_currency=12.0)
        self.attach(expense, "detail.xlsx", b'PK\x03\x04 sheet',
                    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        expense._expense_scan_run()
        self.assertEqual(expense.scan_state, 'none')

    def test_a_missing_library_is_not_said_to_the_employee(self):
        expense = self.expense()
        self.attach(expense, "ticket.jpg", b'\xff\xd8\xff ticket', 'image/jpeg')
        with patch.object(preprocess, 'dependencies_status', return_value=(False, "Install the library")), \
                self.assertLogs('odoo.addons.expense_scan.models.hr_expense', 'ERROR'):
            expense._expense_scan_run(force=True)
        self.assertEqual(expense.scan_state, 'error')
        self.assertFalse(expense.expense_scan_error_for_user)
        self.assertFalse(expense.expense_scan_user_message)

    def test_the_duplicate_point_goes_with_the_other_expense(self):
        first = self.expense(total_amount_currency=33.0, date=date(2026, 9, 2))
        second = self.expense(total_amount_currency=33.0, date=date(2026, 9, 2))
        second.expense_scan_todo_codes = 'duplicate'
        self.assertTrue(second.expense_scan_todo_pending)
        first.unlink()
        self.assertFalse(second.expense_scan_todo_pending)
        third = self.expense(total_amount_currency=33.0, date=date(2026, 9, 2))
        second.expense_scan_todo_codes = False
        second.expense_scan_todo_codes = 'duplicate'
        self.assertTrue(second.expense_scan_todo_pending)
        third.approval_state = 'refused'
        self.assertFalse(second.expense_scan_todo_pending)

    # -- routes ------------------------------------------------------------------------------------

    def test_an_estimated_distance_is_measured_again(self):
        self.company.write({'expense_scan_route_url': "https://osrm.test", 'expense_scan_route_ign': False,
                            'expense_scan_geocoder_url': False, 'expense_scan_map_tiles_url': False})
        Place = self.env['expense.scan.place']
        start = Place.create({'name': "Depart", 'latitude': 43.6115, 'longitude': 1.4541})
        end = Place.create({'name': "Arrivee", 'latitude': 43.9289, 'longitude': 2.1480})
        fake = FakeMap(down=True)
        with patch.object(type(self.env['hr.expense']), '_expense_scan_fetch', lambda model, url: fake(url)):
            expense = self.env['hr.expense'].create({
                'name': "Trajet", 'employee_id': self.employee.id,
                'product_id': self.env.ref('hr_expense.expense_product_mileage').id,
                'expense_scan_route_from_id': start.id, 'expense_scan_route_to_id': end.id})
            self.assertTrue(expense.expense_scan_route_estimated)
            fake.down = False
            expense.action_expense_scan_remeasure()
        self.assertFalse(expense.expense_scan_route_estimated)
        self.assertEqual(expense.quantity, round(OSRM['routes'][0]['distance'] / 1000.0, 1))

    # -- rights ------------------------------------------------------------------------------------

    def test_hr_changes_a_shared_place_entered_by_somebody_else(self):
        hr = new_test_user(self.env, login='anom_hr', groups='base.group_user,hr.group_hr_user')
        place = self.env['expense.scan.place'].create({'name': "Agence"})
        place.with_user(hr).write({'name': "Agence nord"})
        self.assertEqual(place.name, "Agence nord")
