# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Mileage scales at the limits of the year: the brackets crossed with trips already approved, the turn of
the year, a vehicle whose power changes, the electric increase, the two-wheelers, the distances, a refused trip
put back, two companies."""
from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from ..models.hr_expense_scale import FRANCE_ELECTRIC, FRANCE_THERMAL
from .test_mileage_scale import ELECTRIC, THERMAL, MileageScaleCase, formula

#: The 2031 scale of the tests, raised in 2032.
ELECTRIC_2032 = [(0, 0.800, 0.0), (5000, 0.450, 1750.0), (20000, 0.540, 0.0)]
#: 5 CV, thermal.
THERMAL_5 = [(0, 0.636, 0.0), (5000, 0.357, 1395.0), (20000, 0.427, 0.0)]


@tagged('post_install', '-at_install')
class TestMileageScaleLimits(MileageScaleCase):

    def approve(self, *expenses):
        for expense in expenses:
            expense.sudo().write({'approval_state': 'approved'})
            self.assertEqual(expense.state, 'approved')

    def five_cv(self):
        """The 5 CV category the module picks for the company: a database that already has one (real data) keeps it,
        a bare test database gets one."""
        Vehicle = self.env['expense.mileage.vehicle']
        return Vehicle._category_for(self.company, 5, False) or Vehicle.create({
            'name': "Test 5 CV", 'company_id': self.company.id, 'power_from': 5, 'power_to': 5})

    def year_total(self, *expenses):
        return sum(expense.total_amount_currency for expense in expenses)

    # -- the brackets of the year, with trips already approved ----------------------------------

    def test_crossing_5000_and_20000_km_the_year_is_the_scale_of_its_distance(self):
        first = self.trip(3000, '2031-01-10')
        second = self.trip(3000, '2031-02-10')
        self.approve(first, second)
        third = self.trip(15000, '2031-03-10')
        fourth = self.trip(500, '2031-04-10')
        # The earlier trips keep their amount: the later ones carry the rates of the brackets they cross.
        self.assertAlmostEqual(first.total_amount_currency, 3000 * 0.727, places=2)
        self.assertAlmostEqual(self.year_total(first, second), formula(ELECTRIC, 6000), delta=0.02)
        self.assertAlmostEqual(self.year_total(first, second, third, fourth), formula(ELECTRIC, 21500), delta=0.03)

    def test_a_trip_entered_late_before_approved_ones_completes_the_year(self):
        march = self.trip(4000, '2031-03-01')
        april = self.trip(2000, '2031-04-01')
        self.approve(march, april)
        # A trip of February entered in May: the approved ones are not paid again, the new one makes the year
        # the scale of its distance.
        february = self.trip(1000, '2031-02-01')
        self.assertAlmostEqual(self.year_total(march, april, february), formula(ELECTRIC, 7000), delta=0.02)
        self.assertAlmostEqual(february.total_amount_currency, formula(ELECTRIC, 7000) - formula(ELECTRIC, 6000),
                               delta=0.02)

    def test_a_refused_trip_before_an_approved_one_is_settled_on_the_next_trip(self):
        first = self.trip(4000, '2031-02-01')
        second = self.trip(2000, '2031-03-01')
        first.sudo().write({'approval_state': 'submitted'})
        self.approve(second)
        first.sudo()._do_refuse("Not a business trip")
        # The approved trip was paid with the 4000 km before it; the next one gives back the difference.
        third = self.trip(100, '2031-04-01')
        self.assertAlmostEqual(self.year_total(second, third), formula(ELECTRIC, 2100), delta=0.02)

    def test_a_trip_is_never_negative_when_the_year_is_already_overpaid(self):
        first = self.trip(1000, '2031-02-01')
        self.approve(first)
        # The car was entered as electric by mistake: the thermal scale of 1001 km is less than what is paid.
        self.zoe.write({'electric': False, 'scale_vehicle_id': self.thermal.id})
        second = self.trip(1, '2031-03-01')
        self.assertEqual(second.total_amount_currency, 0.0)
        self.assertAlmostEqual(first.total_amount_currency, 727.0, places=2)

    def test_an_approved_trip_refused_reprices_the_drafts_dated_before_it(self):
        march = self.trip(6000, '2031-03-01')
        march.sudo().write({'approval_state': 'submitted'})
        february = self.trip(100, '2031-02-01')
        self.assertAlmostEqual(february.total_amount_currency, 100 * 0.408, places=2)
        march.sudo()._do_refuse("Not a business trip")
        self.assertAlmostEqual(february.total_amount_currency, 100 * 0.727, places=2)

    def test_the_starting_distance_counts_as_paid_by_its_scale(self):
        self.zoe.write({'start_km': 4000.0, 'start_year': 2031})
        trip = self.trip(2000, '2031-03-01')
        self.assertAlmostEqual(trip.total_amount_currency, formula(ELECTRIC, 6000) - formula(ELECTRIC, 4000),
                               delta=0.02)

    # -- the turn of the year ----------------------------------------------------------------------

    def test_31_december_and_1_january_take_the_scale_of_their_year(self):
        self.make_scale(self.electric, 2032, 'formula', ELECTRIC_2032)
        self.trip(6000, '2031-06-01')
        december = self.trip(100, '2031-12-31')
        january = self.trip(100, '2032-01-01')
        self.assertAlmostEqual(december.total_amount_currency, 100 * 0.408, places=2)
        self.assertAlmostEqual(january.total_amount_currency, 100 * 0.800, places=2)

    def test_a_trip_moved_to_january_takes_the_new_scale(self):
        self.make_scale(self.electric, 2032, 'formula', ELECTRIC_2032)
        trip = self.trip(100, '2031-12-30')
        self.assertAlmostEqual(trip.total_amount_currency, 100 * 0.727, places=2)
        trip.date = '2032-01-02'
        self.assertAlmostEqual(trip.total_amount_currency, 100 * 0.800, places=2)

    def test_the_trips_of_the_previous_year_do_not_move_with_the_new_scale(self):
        december = self.trip(100, '2031-12-30')
        self.approve(december)
        self.make_scale(self.electric, 2032, 'formula', ELECTRIC_2032)
        self.trip(100, '2032-01-02')
        self.assertAlmostEqual(december.total_amount_currency, 100 * 0.727, places=2)

    # -- the vehicle -------------------------------------------------------------------------------

    def test_a_new_fiscal_power_reprices_the_draft_trips_of_the_vehicle(self):
        five = self.five_cv()
        self.make_scale(five, 2031, 'formula', THERMAL_5)
        clio = self.make_vehicle(self.employee, "Clio", self.thermal, 4)
        trip = self.trip(1000, '2031-02-01', expense_vehicle_id=clio.id)
        self.assertAlmostEqual(trip.total_amount_currency, 1000 * 0.606, places=2)
        # The registration certificate says 5 CV: the category follows, and so do the trips not submitted yet.
        clio.fiscal_power = 5
        self.assertEqual(clio.scale_vehicle_id, five)
        self.assertAlmostEqual(trip.total_amount_currency, 1000 * 0.636, places=2)

    def test_a_category_corrected_by_hand_settles_the_approved_trips_on_the_next(self):
        five = self.five_cv()
        self.make_scale(five, 2031, 'formula', THERMAL_5)
        clio = self.make_vehicle(self.employee, "Clio", self.thermal, 4)
        first = self.trip(1000, '2031-02-01', expense_vehicle_id=clio.id)
        self.approve(first)
        clio.scale_vehicle_id = five
        second = self.trip(1000, '2031-03-01', expense_vehicle_id=clio.id)
        self.assertAlmostEqual(self.year_total(first, second), formula(THERMAL_5, 2000), delta=0.02)

    def test_a_vehicle_bought_during_the_year_starts_its_own_distance(self):
        self.trip(6000, '2031-02-01')
        clio = self.make_vehicle(self.employee, "Clio", self.thermal, 4)
        trip = self.trip(100, '2031-07-01', expense_vehicle_id=clio.id)
        self.assertAlmostEqual(trip.total_amount_currency, 100 * 0.606, places=2)
        # The first vehicle keeps its distance.
        self.assertAlmostEqual(self.trip(100, '2031-08-01', expense_vehicle_id=self.zoe.id).total_amount_currency,
                               100 * 0.408, places=2)

    # -- the electric increase ---------------------------------------------------------------------

    def test_the_french_electric_scale_is_the_thermal_one_plus_20_percent(self):
        for name, (_from, _to, brackets) in FRANCE_THERMAL.items():
            for (start, rate, fixed), (e_start, e_rate, e_fixed) in zip(brackets, FRANCE_ELECTRIC[name][2]):
                self.assertEqual(start, e_start)
                self.assertAlmostEqual(e_rate, rate * 1.2, delta=0.0006, msg=name)
                self.assertAlmostEqual(e_fixed, fixed * 1.2, delta=0.5, msg=name)

    def test_an_electric_car_of_a_new_french_company_takes_the_electric_scale(self):
        other = self.env['res.company'].create({'name': "Electric company", 'country_id': self.env.ref('base.fr').id})
        thermal = self.env['expense.mileage.vehicle']._category_for(other, 4, False)
        electric = self.env['expense.mileage.vehicle']._category_for(other, 4, True)
        year = fields.Date.today().year
        Scale = self.env['expense.mileage.scale']
        self.assertAlmostEqual(Scale._scale_for(electric, year).amount(1000),
                               Scale._scale_for(thermal, year).amount(1000) * 1.2, delta=1.0)

    # -- the two-wheelers --------------------------------------------------------------------------

    def test_a_new_french_company_has_the_motorcycle_and_moped_scales(self):
        other = self.env['res.company'].create({'name': "Two wheels", 'country_id': self.env.ref('base.fr').id})
        Vehicle = self.env['expense.mileage.vehicle']
        year = fields.Date.today().year
        Scale = self.env['expense.mileage.scale']
        small = Vehicle._category_for(other, 2, False, 'motorcycle')
        middle = Vehicle._category_for(other, 4, False, 'motorcycle')
        big = Vehicle._category_for(other, 8, False, 'motorcycle')
        moped = Vehicle._category_for(other, 0, False, 'moped')
        self.assertEqual(len(small | middle | big | moped), 4)
        self.assertEqual(set((small | middle | big).mapped('vehicle_type')), {'motorcycle'})
        self.assertAlmostEqual(Scale._scale_for(middle, year).amount(2000), 2000 * 0.468, places=2)
        self.assertAlmostEqual(Scale._scale_for(middle, year).amount(4000), 4000 * 0.082 + 1158, places=2)
        self.assertAlmostEqual(Scale._scale_for(big, year).amount(7000), 7000 * 0.343, places=2)
        self.assertAlmostEqual(Scale._scale_for(moped, year).amount(1000), 1000 * 0.315, places=2)
        # An electric two-wheeler is raised by 20 % too.
        electric = Vehicle._category_for(other, 4, True, 'motorcycle')
        self.assertTrue(electric.electric)
        self.assertAlmostEqual(Scale._scale_for(electric, year).amount(2000), 2000 * 0.468 * 1.2, delta=1.0)
        # A car of the same power keeps the car scale.
        self.assertEqual(Vehicle._category_for(other, 4, False).vehicle_type, 'car')

    def test_a_motorcycle_of_an_employee_takes_a_motorcycle_category(self):
        other = self.env['res.company'].create({'name': "Bikers", 'country_id': self.env.ref('base.fr').id})
        rider = self.env['hr.employee'].create({'name': "Sam Moto", 'company_id': other.id})
        bike = self.env['expense.employee.vehicle'].create({
            'name': "MT-07", 'employee_id': rider.id, 'fiscal_power': 4, 'vehicle_type': 'motorcycle'})
        self.assertEqual(bike.scale_vehicle_id.vehicle_type, 'motorcycle')
        car = self.env['expense.employee.vehicle'].create({'name': "Clio", 'employee_id': rider.id, 'fiscal_power': 4})
        self.assertEqual(car.scale_vehicle_id.vehicle_type, 'car')
        self.assertNotEqual(bike.scale_vehicle_id, car.scale_vehicle_id)

    def test_a_british_company_has_the_motorcycle_rate(self):
        other = self.env['res.company'].create({'name': "UK riders", 'country_id': self.env.ref('base.uk').id})
        bike = self.env['expense.mileage.vehicle']._category_for(other, 0, False, 'motorcycle')
        self.assertTrue(bike)
        scale = self.env['expense.mileage.scale']._scale_for(bike, fields.Date.today().year)
        self.assertAlmostEqual(scale.amount(12000), 12000 * 0.24, places=2)

    def test_a_french_company_installed_before_gets_the_two_wheelers_once(self):
        other = self.env['res.company'].create({'name': "Old install", 'country_id': self.env.ref('base.fr').id})
        Vehicle = self.env['expense.mileage.vehicle']
        Vehicle.search([('company_id', '=', other.id), ('vehicle_type', '!=', 'car')]).unlink()
        cars = len(other.expense_mileage_vehicle_ids)
        self.env['expense.mileage.scale']._expense_scan_scale_init_two_wheelers(other)
        added = len(other.expense_mileage_vehicle_ids) - cars
        self.assertEqual(added, 8)
        self.env['expense.mileage.scale']._expense_scan_scale_init_two_wheelers(other)
        self.assertEqual(len(other.expense_mileage_vehicle_ids) - cars, added)

    # -- the distances -----------------------------------------------------------------------------

    def test_a_negative_distance_is_refused(self):
        with self.assertRaises(ValidationError):
            self.trip(-50, '2031-02-01')
        trip = self.trip(50, '2031-02-01')
        with self.assertRaises(ValidationError):
            trip.quantity = -10

    def test_a_round_trip_counts_twice_in_the_distance_of_the_year(self):
        self.trip(4900, '2031-02-01')
        # The route of a round trip gives twice the distance: the second bracket starts on the way back.
        back_and_forth = self.trip(200, '2031-03-01', expense_scan_round_trip=True)
        self.assertAlmostEqual(back_and_forth.total_amount_currency,
                               formula(ELECTRIC, 5100) - formula(ELECTRIC, 4900), delta=0.02)
        self.assertAlmostEqual(self.trip(100, '2031-04-01').total_amount_currency, 100 * 0.408, places=2)

    def test_an_empty_trip_before_an_approved_one_adds_nothing(self):
        approved = self.trip(1000, '2031-03-01')
        self.approve(approved)
        empty = self.trip(0, '2031-02-01')
        self.assertFalse(empty.total_amount_currency)

    # -- a refused trip put back -------------------------------------------------------------------

    def test_a_refused_trip_set_back_to_draft_counts_again(self):
        first = self.trip(6000, '2031-02-01')
        second = self.trip(100, '2031-03-01')
        first.sudo().write({'approval_state': 'submitted'})
        first.sudo()._do_refuse("Wrong date")
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.727, places=2)
        first.sudo().action_reset()
        self.assertEqual(first.state, 'draft')
        self.assertAlmostEqual(first.total_amount_currency, formula(ELECTRIC, 6000), delta=0.02)
        self.assertAlmostEqual(second.total_amount_currency, 100 * 0.408, places=2)

    # -- two companies -----------------------------------------------------------------------------

    def test_the_same_person_in_two_companies_has_a_distance_in_each(self):
        other = self.env['res.company'].create({'name': "Second firm", 'country_id': self.env.ref('base.fr').id})
        self.env.user.company_ids |= other
        twin = self.env['hr.employee'].create({'name': "Camille Barème", 'company_id': other.id,
                                               'user_id': False})
        car = self.env['expense.employee.vehicle'].create({
            'name': "Zoe", 'employee_id': twin.id, 'fiscal_power': 4, 'electric': True})
        self.assertEqual(car.scale_vehicle_id.company_id, other)
        self.trip(6000, '2031-02-01')
        there = self.env['hr.expense'].with_company(other).create({
            'name': "Déplacement", 'employee_id': twin.id, 'product_id': self.mileage.id,
            'quantity': 100, 'date': '2031-03-01'})
        self.assertEqual(there.company_id, other)
        self.assertAlmostEqual(there.total_amount_currency, 100 * 0.727, places=2)
        # And the first company does not count the trips of the second.
        self.assertAlmostEqual(self.trip(100, '2031-04-01').total_amount_currency, 100 * 0.408, places=2)
