# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Road distance by the Géoplateforme of the IGN, and the OSRM server when it has none.

The services are faked: the tests make no network request.
"""
from odoo.exceptions import UserError, ValidationError
from odoo.tests import common, tagged

from ..route import geo
from .test_mileage_route import FakeMap, TestMileageRoute


def ign_answer(distance=76280.3, duration=4024.9, start="1.454100,43.611500", end="2.148000,43.928900"):
    """Toulouse (station) to Albi, as the Géoplateforme answers it."""
    return {"resource": "bdtopo-osrm", "start": start, "end": end, "profile": "car", "optimization": "fastest",
            "geometry": "_p~iF~ps|U_ulLnnqC", "distance": distance, "duration": duration,
            "portions": [{"steps": [
                {"distance": 61416.2, "attributes": {"name": "Autoroute du Pastel"}, "geometry": "_p~iF~ps|U"},
                {"distance": 7332.1, "attributes": {"name": "N88"}, "geometry": "_p~iF~ps|U_ulLnnqC"},
            ]}]}


class TestGeoIgn(common.TransactionCase):
    """The Géoplateforme alone, without Odoo records."""

    start, end = geo.Point(43.6115, 1.4541), geo.Point(43.9289, 2.1480)

    def test_the_ign_route(self):
        fake = FakeMap(ign=ign_answer())
        route = geo.find_route(fake, "https://osrm.test", self.start, self.end, ign=geo.IGN_ROUTE)
        self.assertEqual((route.source, round(route.km, 1), round(route.minutes)), ("ign", 76.3, 67))
        self.assertEqual([ref for ref, _point in route.roads], ["N 88"], "the numbered roads only")
        self.assertEqual(len(fake.urls), 1, "OSRM is not asked")
        self.assertIn("optimization=fastest", fake.urls[0])
        self.assertIn("start=1.454100%2C43.611500", fake.urls[0])

    def test_the_shortest_route(self):
        fake = FakeMap(ign=ign_answer())
        geo.find_route(fake, "https://osrm.test", self.start, self.end, ign=geo.IGN_ROUTE, optimization="shortest")
        self.assertIn("optimization=shortest", fake.urls[0])

    def test_the_ign_down_then_osrm(self):
        fake = FakeMap(ign_down=True)
        route = geo.find_route(fake, "https://osrm.test", self.start, self.end, ign=geo.IGN_ROUTE)
        self.assertEqual((route.source, round(route.km, 1)), ("osrm", 75.4))

    def test_the_ign_without_a_route_then_osrm(self):
        """An error of the service (no route, too many requests) is not a distance."""
        for answer in ({"message": "no Route matched with those values"}, {"distance": 0}, [],
                       ign_answer(distance=4_000_000)):
            route = geo.find_route(FakeMap(ign=answer), "https://osrm.test", self.start, self.end, ign=geo.IGN_ROUTE)
            self.assertEqual(route.source, "osrm", answer)

    def test_a_trip_abroad_goes_to_osrm(self):
        """Toulouse to Barcelona: the Géoplateforme ends its route at the border, OSRM measures it."""
        barcelona = geo.Point(41.3851, 2.1734)
        fake = FakeMap(ign=ign_answer(distance=180000.0, end="2.021005,42.364682"))
        route = geo.find_route(fake, "https://osrm.test", self.start, barcelona, ign=geo.IGN_ROUTE)
        self.assertEqual(route.source, "osrm")
        # The start out of France too: London to Calais.
        fake = FakeMap(ign=ign_answer(start="1.586316,50.869725", end="1.586316,50.869725"))
        route = geo.find_route(fake, "https://osrm.test", geo.Point(51.5072, -0.1276), geo.Point(50.95, 1.85),
                               ign=geo.IGN_ROUTE)
        self.assertEqual(route.source, "osrm")

    def test_a_place_moved_to_its_road_stays_with_the_ign(self):
        """A farm 300 m from its road: the Géoplateforme starts at the road, and keeps the trip."""
        route = geo.find_route(FakeMap(ign=ign_answer(start="1.457000,43.612500")), "https://osrm.test",
                               self.start, self.end, ign=geo.IGN_ROUTE)
        self.assertEqual(route.source, "ign")

    def test_every_service_down(self):
        route = geo.find_route(FakeMap(down=True), "https://osrm.test", self.start, self.end, ign=geo.IGN_ROUTE)
        self.assertTrue(route.estimated)
        self.assertFalse(route.source)

    def test_road_numbers(self):
        self.assertEqual([geo.road_number(name) for name in ("N88", "A 61", "rd 820", "D820A", "Autoroute du Pastel",
                                                              "AV GAMBETTA", "", None)],
                         ["N 88", "A 61", "RD 820", "D 820A", "", "", "", ""])


@tagged('post_install', '-at_install')
class TestMileageIgn(TestMileageRoute):
    """The expense measured by the Géoplateforme first."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.company.write({'expense_scan_route_ign': True, 'expense_scan_route_optimization': 'shortest'})

    def measure(self, **fake):
        fake, patched = self.fake(**fake)
        with patched:
            form = self.form()
            form.expense_scan_route_from_id = self.station
            form.expense_scan_route_to_id = self.albi
            expense = form.save()
        return expense, fake

    def test_the_ign_measures_the_trip(self):
        expense, fake = self.measure(ign=ign_answer())
        self.assertEqual((expense.expense_scan_route_source, expense.quantity), ('ign', 76.3))
        self.assertIn("IGN", expense.expense_scan_route_summary)
        self.assertFalse(expense.expense_scan_route_to_check, "a route measured as asked has nothing to check")
        self.assertFalse([url for url in fake.urls if "/route/v1/" in url], "OSRM is not asked")
        self.assertEqual(expense.expense_scan_route_attachment_id.mimetype, 'image/png')

    def test_the_ign_down_osrm_measures(self):
        expense, _fake = self.measure(ign_down=True)
        self.assertEqual((expense.expense_scan_route_source, expense.quantity), ('osrm', 75.4))
        self.assertNotIn("IGN", expense.expense_scan_route_summary)
        # The settings ask for the shortest route and only the fastest one came: it is flagged.
        self.assertTrue(expense.expense_scan_route_fallback)
        self.assertTrue(expense.expense_scan_route_to_check)

    def test_every_service_down_the_distance_is_estimated(self):
        expense, _fake = self.measure(down=True)
        self.assertTrue(expense.expense_scan_route_estimated)
        self.assertTrue(expense.expense_scan_route_to_check)
        self.assertFalse(expense.expense_scan_route_source)

    def test_the_ign_switched_off(self):
        self.env.company.expense_scan_route_ign = False
        expense, fake = self.measure(ign=ign_answer())
        self.assertEqual(expense.expense_scan_route_source, 'osrm')
        self.assertFalse([url for url in fake.urls if "/navigation/itineraire" in url])

    def test_the_shortest_route_by_default(self):
        """A control accepts the shortest route without other reason: a new company measures it."""
        company = self.env['res.company'].create({'name': "Société Zz Itinéraire"})
        self.assertEqual((company.expense_scan_route_optimization, company.expense_scan_route_ign), ('shortest', True))
        _expense, fake = self.measure(ign=ign_answer(distance=74776.8))
        self.assertTrue(any("optimization=shortest" in url for url in fake.urls))

    def test_the_fastest_route_when_set(self):
        self.env.company.expense_scan_route_optimization = 'fastest'
        _expense, fake = self.measure(ign=ign_answer())
        self.assertTrue(any("optimization=fastest" in url for url in fake.urls))

    def test_a_distance_changed_by_hand_needs_its_reason(self):
        expense, _fake = self.measure(ign=ign_answer())
        self.assertFalse(expense.expense_scan_route_corrected)
        with self.assertRaises(ValidationError):
            expense.quantity = 82.0
        expense.write({'quantity': 82.0, 'expense_scan_route_reason': "Détour par le fournisseur de Gaillac"})
        self.assertTrue(expense.expense_scan_route_corrected)
        self.assertEqual((expense.expense_scan_route_km, expense.quantity), (76.3, 82.0), "the route stays as measured")
        # A reason that is only spaces is none.
        with self.assertRaises(ValidationError):
            expense.expense_scan_route_reason = "   "

    def test_a_distance_declared_in_the_form_is_kept(self):
        fake, patched = self.fake(ign=ign_answer())
        with patched:
            form = self.form()
            form.expense_scan_route_from_id = self.station
            form.expense_scan_route_to_id = self.albi
            self.assertEqual(form.quantity, 76.3)
            form.quantity = 90.0
            self.assertTrue(form.expense_scan_route_corrected)
            form.expense_scan_route_reason = "Route du Tarn fermée, déviation"
            expense = form.save()
        self.assertEqual((expense.quantity, expense.expense_scan_route_km), (90.0, 76.3))

    def test_other_places_measure_again_and_drop_the_reason(self):
        expense, fake = self.measure(ign=ign_answer())
        expense.write({'quantity': 82.0, 'expense_scan_route_reason': "Détour"})
        fake, patched = self.fake(ign=ign_answer(distance=12000.0, end="1.367800,43.635000"))
        blagnac = self.env['expense.scan.place'].create({'name': "Blagnac", 'latitude': 43.635, 'longitude': 1.3678})
        with patched:
            expense.expense_scan_route_to_id = blagnac
        self.assertEqual((expense.quantity, expense.expense_scan_route_reason), (12.0, False))

    def test_a_return_trip_doubles_the_rounded_distance(self):
        """One way rounded to 100 m, then doubled: 76.249 km gives 76.2 and 152.4, not 152.5."""
        fake, patched = self.fake(ign=ign_answer(distance=76249.0))
        with patched:
            form = self.form()
            form.expense_scan_route_from_id = self.station
            form.expense_scan_route_to_id = self.albi
            form.expense_scan_round_trip = True
            expense = form.save()
            self.assertEqual((expense.expense_scan_route_km, expense.quantity), (76.2, 152.4))
            # Measured again when saved without the form: the same figures.
            expense._expense_scan_draw_route(measure=True)
        self.assertEqual((expense.expense_scan_route_km, expense.quantity), (76.2, 152.4))

    def test_an_address_not_found(self):
        """A place without coordinates that the map does not find: said, nothing measured."""
        nowhere = self.env['expense.scan.place'].create({'name': "Lieu-dit Zzqx", 'address': "Zzqx, nulle part"})
        fake, patched = self.fake(ign=ign_answer())
        with patched, self.assertRaises(UserError):
            self.env['hr.expense'].create({
                'name': "Trajet", 'employee_id': self.employee.id, 'product_id': self.mileage.id,
                'expense_scan_route_from_id': self.station.id, 'expense_scan_route_to_id': nowhere.id})
        self.assertFalse([url for url in fake.urls if "/navigation/itineraire" in url])

    def test_the_same_route_keeps_its_source(self):
        expense, _fake = self.measure(ign=ign_answer())
        expense.write({'quantity': 80.0, 'expense_scan_route_reason': "Détour par le dépôt"})
        fake, patched = self.fake(down=True)
        with patched:
            action = expense.action_expense_scan_same_route()
        again = self.env['hr.expense'].browse(action['res_id'])
        self.assertEqual((again.expense_scan_route_source, again.quantity, again.expense_scan_route_reason),
                         ('ign', 80.0, "Détour par le dépôt"))
