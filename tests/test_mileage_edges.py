# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Mileage scales at their limits: the turn of the year, a refused trip, a trip edited in the form,
a trip moved to another vehicle, an empty trip, another company."""
from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import Form, new_test_user, tagged

from .test_mileage_scale import ELECTRIC, THERMAL, MileageScaleCase, formula


@tagged('post_install', '-at_install')
class TestExpenseMileageEdges(MileageScaleCase):

    # -- the year ---------------------------------------------------------------------------

    def test_january_starts_again_from_zero(self):
        self.trip(6000, '2031-12-20')
        self.assertAlmostEqual(self.trip(100, '2032-01-05').total_amount_currency, 100 * 0.727, places=2)

    def test_the_scale_of_the_previous_year_applies_until_a_new_one(self):
        # No 2032 scale: the 2031 one applies.
        self.assertAlmostEqual(self.trip(6000, '2032-02-01').total_amount_currency, formula(ELECTRIC, 6000), places=2)

    def test_a_trip_before_the_first_scale_keeps_the_single_rate(self):
        self.assertAlmostEqual(self.trip(1000, '2030-06-01').price_unit, 0.5)

    def test_a_trip_moved_to_the_next_year_leaves_the_distance_of_the_first(self):
        first = self.trip(6000, '2031-02-01')
        second = self.trip(100, '2031-03-01')
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.408, places=2)
        first.date = '2032-01-15'
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.727, places=2)
        self.assertAlmostEqual(first.total_amount_currency, formula(ELECTRIC, 6000), places=2)

    def test_the_starting_distance_of_another_year_does_not_count(self):
        self.zoe.write({'start_km': 6000.0, 'start_year': 2030})
        self.assertAlmostEqual(self.trip(100).total_amount_currency, 100 * 0.727, places=2)

    # -- the brackets -----------------------------------------------------------------------

    def test_exactly_5000_km_is_still_the_first_bracket(self):
        self.assertAlmostEqual(self.trip(5000, '2031-02-01').total_amount_currency, 5000 * 0.727, places=2)
        self.assertAlmostEqual(self.trip(1, '2031-03-01').total_amount_currency,
                               formula(ELECTRIC, 5001) - formula(ELECTRIC, 5000), places=2)

    def test_the_trip_that_crosses_20000_km_carries_both_rates(self):
        self.trip(19000, '2031-02-01')
        second = self.trip(2000, '2031-03-01')
        self.assertAlmostEqual(second.total_amount_currency,
                               formula(ELECTRIC, 21000) - formula(ELECTRIC, 19000), delta=0.02)

    def test_two_trips_of_the_same_day_follow_their_order_of_entry(self):
        self.trip(4000, '2031-03-10')
        second = self.trip(2000, '2031-03-10')
        self.assertAlmostEqual(second.total_amount_currency,
                               formula(ELECTRIC, 6000) - formula(ELECTRIC, 4000), delta=0.02)

    def test_an_empty_trip_is_worth_nothing_and_moves_nothing(self):
        empty = self.trip(0, '2031-02-01')
        self.assertFalse(empty.total_amount_currency)
        self.assertAlmostEqual(self.trip(1000, '2031-03-01').total_amount_currency, 1000 * 0.727, places=2)

    # -- the state of the other trips -------------------------------------------------------

    def test_a_refused_trip_leaves_the_distance_of_the_later_ones(self):
        first = self.trip(6000, '2031-02-01')
        second = self.trip(100, '2031-03-01')
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.408, places=2)
        first.sudo().write({'approval_state': 'submitted'})
        first.sudo()._do_refuse("Not a business trip")
        self.assertEqual(first.state, 'refused')
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.727, places=2)

    def test_an_existing_trip_edited_in_the_form_is_not_counted_twice(self):
        first = self.trip(4000, '2031-03-10')
        with Form(first) as form:
            form.quantity = 3000
            # The trip itself is not one of the trips before it.
            self.assertAlmostEqual(form.total_amount_currency, 3000 * 0.727, places=2)
        self.assertAlmostEqual(first.total_amount_currency, 3000 * 0.727, places=2)

    # -- the vehicles -----------------------------------------------------------------------

    def test_a_trip_moved_to_another_vehicle_leaves_the_distance_of_the_first(self):
        clio = self.make_vehicle(self.employee, "Clio", self.thermal, 4)
        first = self.trip(6000, '2031-02-01', expense_vehicle_id=self.zoe.id)
        second = self.trip(100, '2031-03-01', expense_vehicle_id=self.zoe.id)
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.408, places=2)
        first.expense_vehicle_id = clio
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.727, places=2)
        self.assertAlmostEqual(first.total_amount_currency, formula(THERMAL, 6000), places=2)

    def test_an_archived_vehicle_still_pays_its_trips(self):
        first = self.trip(1000, '2031-02-01')
        self.zoe.active = False
        second = self.trip(100, '2031-03-01', expense_vehicle_id=self.zoe.id)
        self.assertAlmostEqual(second.price_unit, 0.727, places=3)
        self.assertEqual(first.expense_vehicle_id, self.zoe)

    # -- another company --------------------------------------------------------------------

    def test_a_new_company_starts_with_the_scales_of_its_country(self):
        other = self.env['res.company'].create({'name': "Second company", 'country_id': self.env.ref('base.fr').id})
        category = self.env['expense.mileage.vehicle']._category_for(other, 4, True)
        self.assertEqual(category.company_id, other)
        self.assertTrue(category.electric)
        self.assertTrue(self.env['expense.mileage.scale']._scale_for(category, fields.Date.today().year))
        # The first company keeps its own categories.
        self.assertEqual(self.env['expense.mileage.vehicle']._category_for(self.company, 4, True).company_id,
                         self.company)

    def test_the_country_entered_after_the_name_brings_the_scales(self):
        other = self.env['res.company'].create({'name': "Company without country", 'country_id': False})
        self.assertFalse(other.expense_mileage_vehicle_ids)
        worker = self.env['hr.employee'].create({'name': "Dominique Tiers", 'company_id': other.id})
        car = self.env['expense.employee.vehicle'].create({
            'name': "208", 'employee_id': worker.id, 'fiscal_power': 5})
        self.assertFalse(car.scale_vehicle_id)
        other.country_id = self.env.ref('base.uk')
        self.assertTrue(other.expense_mileage_vehicle_ids)
        # The vehicle entered before takes the category of the country now (a single one for cars in the
        # United Kingdom).
        self.assertEqual(car.scale_vehicle_id.company_id, other)
        # A company that has its categories keeps them when its country changes.
        categories = other.expense_mileage_vehicle_ids
        other.country_id = self.env.ref('base.fr')
        self.assertEqual(other.expense_mileage_vehicle_ids, categories)

    # -- decimals and rounding --------------------------------------------------------------

    def test_decimal_trips_add_up_to_the_scale_of_the_year_to_the_cent(self):
        trips = [self.trip(km, '2031-03-%02d' % (day + 1)) for day, km in enumerate([12.3, 45.75, 0.4, 333.3, 7.05])]
        total = sum(trip.total_amount_currency for trip in trips)
        self.assertAlmostEqual(total, formula(ELECTRIC, 12.3 + 45.75 + 0.4 + 333.3 + 7.05), delta=0.03)

    def test_a_tenth_of_a_kilometre_across_the_threshold(self):
        self.trip(4999.95, '2031-02-01')
        crossing = self.trip(0.1, '2031-03-01')
        self.assertAlmostEqual(crossing.total_amount_currency,
                               round(formula(ELECTRIC, 5000.05) - formula(ELECTRIC, 4999.95), 2), delta=0.01)

    def test_a_leap_day_belongs_to_its_year(self):
        self.trip(6000, '2032-02-29')
        self.assertAlmostEqual(self.trip(100, '2032-12-31').total_amount_currency, 100 * 0.408, places=2)
        self.assertAlmostEqual(self.trip(100, '2033-01-01').total_amount_currency, 100 * 0.727, places=2)

    # -- an employee without any expense role -----------------------------------------------

    def test_an_employee_enters_a_trip_paid_by_the_scale_of_their_own_vehicle(self):
        user = new_test_user(self.env, login='km_plain_zz', groups='base.group_user')
        self.employee.user_id = user
        with Form(self.env['hr.expense'].with_user(user)) as form:
            form.product_id = self.mileage
            form.date = '2031-03-10'
            form.quantity = 100
            self.assertAlmostEqual(form.total_amount_currency, 100 * 0.727, places=2)
        expense = form.record
        self.assertEqual(expense.sudo().expense_vehicle_id, self.zoe)
        # Their own vehicle is theirs to read; a colleague's is not.
        self.assertEqual(self.env['expense.employee.vehicle'].with_user(user).search([]), self.zoe)
        colleague = self.env['hr.employee'].create({'name': "Collègue"})
        with self.assertRaises(AccessError):
            self.env['expense.employee.vehicle'].with_user(user).create({'name': "Pas à moi", 'employee_id': colleague.id})


@tagged('post_install', '-at_install')
class TestSheetArchiveRights(MileageScaleCase):

    def test_a_sheet_of_several_people_is_not_read_by_each_of_them(self):
        anna = new_test_user(self.env, login='sheet_anna_zz', groups='base.group_user')
        bruno = new_test_user(self.env, login='sheet_bruno_zz', groups='base.group_user')
        employees = self.env['hr.employee'].create([
            {'name': "Anna Zz", 'user_id': anna.id}, {'name': "Bruno Zz", 'user_id': bruno.id}])
        Archive = self.env['expense.scan.sheet.archive']
        team = Archive.create({'name': "Équipe", 'company_id': self.company.id, 'employee_ids': [(6, 0, employees.ids)]})
        alone = Archive.create({'name': "Anna seule", 'company_id': self.company.id,
                                'employee_ids': [(6, 0, employees[0].ids)]})
        self.assertEqual(Archive.with_user(anna).search([('id', 'in', (team | alone).ids)]), alone)
        self.assertFalse(Archive.with_user(bruno).search([('id', 'in', (team | alone).ids)]))
        # The one who made it keeps it.
        team.user_id = anna
        self.assertEqual(Archive.with_user(anna).search([('id', '=', team.id)]), team)
