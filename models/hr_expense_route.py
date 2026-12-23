# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Mileage expenses entered by route: from one place to another, one way or return.

The distance comes from the road route between the two places, and the
picture of the route becomes the receipt of the expense. The kilometres
stay editable: a detour made for the job is the employee's to declare.
"""
import json
import logging
import time

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.modules import module as odoo_module
from odoo.tools import file_path, format_date

from ..route import geo

_logger = logging.getLogger(__name__)

#: Timeout of a request to the map services, in seconds.
FETCH_TIMEOUT = 10
FONTS = ('web/static/fonts/google/Roboto/Roboto-Regular.ttf',
         'web/static/fonts/google/Roboto/Roboto-Bold.ttf')
#: Country of the areas already asked of the geocoder, kept by the worker.
_COUNTRIES = {}
#: Fields that change the route, hence its picture; the places change its distance.
PLACE_FIELDS = {'expense_scan_route_from_id', 'expense_scan_route_to_id'}
ROUTE_FIELDS = PLACE_FIELDS | {'expense_scan_round_trip'}
#: Fields after which a distance declared by hand is checked for its reason.
REASON_FIELDS = ROUTE_FIELDS | {'quantity', 'expense_scan_route_km', 'expense_scan_route_reason'}


class HrExpense(models.Model):
    _inherit = 'hr.expense'

    expense_scan_mileage = fields.Boolean(
        string="Mileage", compute='_compute_expense_scan_mileage',
        help="The category is counted in kilometres or miles.")
    expense_scan_route_from_id = fields.Many2one(
        'expense.scan.place', string="From", copy=False, ondelete='restrict',
        help="Start of the route: type a place, a customer or an address, or pick one in the list.")
    expense_scan_route_to_id = fields.Many2one(
        'expense.scan.place', string="To", copy=False, ondelete='restrict')
    expense_scan_round_trip = fields.Boolean(
        string="Return trip", help="The distance counts twice: there and back.")
    expense_scan_route_km = fields.Float(
        string="One way (km)", digits=(16, 1), readonly=True, copy=False)
    expense_scan_route_minutes = fields.Float(readonly=True, copy=False)
    expense_scan_route_source = fields.Selection(
        [('ign', "IGN Géoplateforme"), ('osrm', "OSRM")], string="Route measured by",
        readonly=True, copy=False,
        help="The service that gave the distance; empty when it was estimated or typed.")
    expense_scan_route_estimated = fields.Boolean(
        string="Estimated distance", readonly=True, copy=False,
        help="No route service answered: the distance is the straight line lengthened "
             "by a quarter. Check it.")
    expense_scan_route_fallback = fields.Boolean(
        string="Fastest route instead of shortest", readonly=True, copy=False)
    expense_scan_route_to_check = fields.Boolean(
        string="Route to check", compute='_compute_expense_scan_route_to_check')
    #: Path of the route, as JSON [[latitude, longitude], ...]: the picture is
    #: drawn again (return trip switched) without asking the route again.
    expense_scan_route_path = fields.Text(string="Route path", readonly=True, copy=False)
    #: Numbered roads of the route, as JSON [[number, latitude, longitude], ...]: named on a picture
    #: drawn without a map.
    expense_scan_route_roads = fields.Text(string="Route roads", readonly=True, copy=False)
    expense_scan_route_attachment_id = fields.Many2one(
        'ir.attachment', string="Route picture", readonly=True, copy=False,
        ondelete='set null')
    #: Last description written from the route: the module may rewrite it,
    #: not one the employee typed.
    expense_scan_route_name = fields.Char(copy=False)
    expense_scan_route_corrected = fields.Boolean(
        string="Distance changed", compute='_compute_expense_scan_route_corrected',
        help="The distance declared is not the one of the route measured.")
    expense_scan_route_reason = fields.Char(
        string="Reason of the distance", copy=False,
        help="Why the distance declared differs from the route measured: a detour for the job, a road "
             "closed, a stop on the way. Asked when the kilometres are changed by hand.")
    expense_scan_route_summary = fields.Char(
        string="Route", compute='_compute_expense_scan_route_summary')

    @api.depends('product_id', 'product_uom_id')
    def _compute_expense_scan_mileage(self):
        for expense in self:
            expense.expense_scan_mileage = bool(expense.product_id) \
                and expense._expense_scan_is_distance()

    @api.depends('expense_scan_mileage', 'expense_scan_route_km', 'expense_scan_route_estimated',
                 'expense_scan_route_fallback')
    def _compute_expense_scan_route_to_check(self):
        for expense in self:
            expense.expense_scan_route_to_check = bool(
                expense.expense_scan_mileage and expense.expense_scan_route_km
                and (expense.expense_scan_route_estimated or expense.expense_scan_route_fallback))

    @api.depends('expense_scan_mileage', 'expense_scan_route_km', 'expense_scan_round_trip', 'quantity')
    def _compute_expense_scan_route_corrected(self):
        for expense in self:
            expense.expense_scan_route_corrected = bool(
                expense.expense_scan_mileage and expense.expense_scan_route_km
                and abs(expense.quantity - expense._expense_scan_route_distance()) >= 0.05)

    def _expense_scan_route_distance(self):
        """The distance of the route measured, return trip counted."""
        self.ensure_one()
        return round(self.expense_scan_route_km, 1) * (2 if self.expense_scan_round_trip else 1)

    def _check_expense_scan_route_reason(self):
        """A distance declared other than the route's needs its reason.

        Checked once the route has set the distance again (a return trip switched doubles it), not by a
        constraint, which would see the distance before.
        """
        for expense in self:
            if expense.expense_scan_route_corrected and not (expense.expense_scan_route_reason or '').strip():
                raise ValidationError(_(
                    "%(name)s: the route measures %(km)s km, %(declared)s km are declared. Give the reason "
                    "of the difference (a detour for the job, a road closed...).",
                    name=expense.name, km=self._expense_scan_number(expense._expense_scan_route_distance(), 1),
                    declared=self._expense_scan_number(expense.quantity, 1)))

    @api.depends('expense_scan_route_km', 'expense_scan_route_minutes', 'expense_scan_round_trip',
                 'expense_scan_route_estimated', 'expense_scan_route_source')
    @api.depends_context('lang')
    def _compute_expense_scan_route_summary(self):
        for expense in self:
            km = expense.expense_scan_route_km
            if not km:
                expense.expense_scan_route_summary = False
                continue
            one_way, both_ways = self._expense_scan_number(km, 1), self._expense_scan_number(km * 2, 1)
            text = _("%(km)s km one way", km=one_way)
            if expense.expense_scan_round_trip:
                text = _("%(km)s km one way, %(total)s km there and back",
                         km=one_way, total=both_ways)
            if expense.expense_scan_route_minutes:
                text += " · " + geo.format_minutes(expense.expense_scan_route_minutes)
            if expense.expense_scan_route_estimated:
                text += " · " + _("estimated, no route found")
            elif expense.expense_scan_route_source == 'ign':
                text += " · IGN"
            expense.expense_scan_route_summary = text

    # ------------------------------------------------------------------
    # Network
    # ------------------------------------------------------------------

    @api.model
    def _expense_scan_fetch(self, url):
        """GET of a map service; the bytes of the answer.

        The services ask every caller to say who it is.
        """
        import requests
        response = requests.get(url, timeout=FETCH_TIMEOUT, headers={
            'User-Agent': 'Odoo expense_scan (https://github.com/TTC-Technologies/expense_scan)',
            'Accept-Language': (self.env.lang or 'en_US').replace('_', '-'),
        })
        response.raise_for_status()
        return response.content

    # ------------------------------------------------------------------
    # Route
    # ------------------------------------------------------------------

    @api.onchange('expense_scan_route_from_id', 'expense_scan_route_to_id', 'expense_scan_round_trip')
    def _onchange_expense_scan_route(self):
        for expense in self:
            if expense.expense_scan_route_from_id and expense.expense_scan_route_to_id:
                try:
                    route = expense._expense_scan_find_route()
                except UserError as error:
                    # Raised, the error would undo the choice of the place in the form. The distance of the
                    # former places goes: saving measures again, and says the same if it still cannot.
                    expense._expense_scan_forget_route()
                    return {'warning': {'title': _("Route not measured"), 'message': str(error)}}
                expense._expense_scan_apply_route(route)

    def _expense_scan_forget_route(self):
        self.ensure_one()
        self.expense_scan_route_km = 0.0
        self.expense_scan_route_minutes = 0.0
        self.expense_scan_route_estimated = False
        self.expense_scan_route_fallback = False
        self.expense_scan_route_source = False
        self.expense_scan_route_path = False
        self.expense_scan_route_roads = False

    def _expense_scan_places(self):
        """Both places, with elevated rights: an approver does not read an employee's home."""
        self.ensure_one()
        return self.expense_scan_route_from_id.sudo(), self.expense_scan_route_to_id.sudo()

    def _expense_scan_find_route(self):
        self.ensure_one()
        origin, destination = self._expense_scan_places()
        start, end = origin._expense_scan_point(), destination._expense_scan_point()
        if (start.lat, start.lon) == (end.lat, end.lon):
            raise UserError(_("The start and the end of the route are the same place."))
        company = self.company_id or self.env.company
        return geo.find_route(self._expense_scan_fetch, company.expense_scan_route_url, start, end,
                              ign=geo.IGN_ROUTE if company.expense_scan_route_ign else None,
                              optimization=company.expense_scan_route_optimization or 'fastest')

    def _expense_scan_apply_route(self, route):
        """Distance, quantity and description from the route found."""
        self.ensure_one()
        factor = 2 if self.expense_scan_round_trip else 1
        self.expense_scan_route_km = round(route.km, 1)
        self.expense_scan_route_minutes = route.minutes
        self.expense_scan_route_estimated = route.estimated
        self.expense_scan_route_fallback = route.fallback
        self.expense_scan_route_source = route.source or False
        self.expense_scan_route_path = self._expense_scan_path_json(route)
        self.expense_scan_route_roads = self._expense_scan_roads_json(route)
        if self.expense_scan_mileage:
            self.quantity = round(route.km, 1) * factor
            self.expense_scan_route_reason = False
        if self._expense_scan_route_may_rename():
            self.name = self.expense_scan_route_name = self._expense_scan_route_name()

    def _expense_scan_route_may_rename(self):
        """Whether the description is still one the module or Odoo wrote.

        Odoo names a new expense after its category, in the language of the
        one who entered it: "[KM] Kilométrage" counts as automatic too.
        """
        self.ensure_one()
        name = (self.name or '').strip()
        if not name or name == self.expense_scan_route_name or self._expense_scan_name_is_automatic():
            return True
        product = self.product_id
        if not product:
            return False
        labels = set()
        for code in self._expense_scan_name_languages():
            translated = product.with_context(lang=code)
            labels |= {translated.display_name, translated.name}
        return name in labels

    def _expense_scan_route_name(self):
        self.ensure_one()
        name = "%s – %s" % (self.expense_scan_route_from_id.name, self.expense_scan_route_to_id.name)
        if self.expense_scan_round_trip:
            name = _("%s, return trip", name)
        return name

    def action_expense_scan_same_route(self):
        """The same trip again, dated today: a new expense with the route of this one.

        The places, the return trip and the distance are carried over (a duplicate leaves them out), so
        nothing is measured again; the receipt is the picture of the route, drawn for the new date. What
        concerns the trip itself (category, project, re-invoicing, reason) is kept as written.
        """
        self.ensure_one()
        self.check_access('read')
        if not (self.expense_scan_route_from_id and self.expense_scan_route_to_id):
            raise UserError(_("This expense has no route: pick where the trip starts and ends first."))
        new = self.copy({
            'date': fields.Date.context_today(self),
            'expense_scan_route_from_id': self.expense_scan_route_from_id.id,
            'expense_scan_route_to_id': self.expense_scan_route_to_id.id,
            'expense_scan_round_trip': self.expense_scan_round_trip,
            'expense_scan_route_km': self.expense_scan_route_km,
            'expense_scan_route_minutes': self.expense_scan_route_minutes,
            'expense_scan_route_estimated': self.expense_scan_route_estimated,
            'expense_scan_route_fallback': self.expense_scan_route_fallback,
            'expense_scan_route_source': self.expense_scan_route_source,
            'expense_scan_route_path': self.expense_scan_route_path,
            'expense_scan_route_roads': self.expense_scan_route_roads,
            'expense_scan_route_name': self.expense_scan_route_name,
            'expense_scan_route_reason': self.expense_scan_route_reason,
        })
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'hr.expense',
            'res_id': new.id,
            'view_mode': 'form',
            'views': [(False, 'form')],
        }

    @api.model_create_multi
    def create(self, vals_list):
        expenses = super().create(vals_list)
        for expense, vals in zip(expenses, vals_list):
            if expense.expense_scan_route_from_id and expense.expense_scan_route_to_id:
                # The form sends the distance it found; another caller does not. A distance declared with
                # its reason is the employee's: kept.
                expense._expense_scan_draw_route(measure='expense_scan_route_km' not in vals,
                                                 keep_quantity=bool(vals.get('expense_scan_route_reason')))
        expenses._check_expense_scan_route_reason()
        return expenses

    def write(self, vals):
        result = super().write(vals)
        if ROUTE_FIELDS & set(vals) and not self.env.context.get('expense_scan_drawing_route'):
            # Other places measure again, unless the form sends the distance it
            # found; "Return trip" alone only doubles the known distance.
            self.filtered(lambda e: e.expense_scan_route_from_id and e.expense_scan_route_to_id) \
                ._expense_scan_draw_route(measure=bool(PLACE_FIELDS & set(vals))
                                          and 'expense_scan_route_km' not in vals)
        if REASON_FIELDS & set(vals):
            self._check_expense_scan_route_reason()
        return result

    def _expense_scan_draw_route(self, measure=False, keep_quantity=False):
        """Picture of the route, attached as the receipt; replaces the previous one.

        ``measure``: find the distance again (places changed without it).
        ``keep_quantity``: the distance declared stays, with its reason.
        """
        for expense in self.with_context(expense_scan_drawing_route=True):
            route = None
            values = {}
            if measure or not expense.expense_scan_route_km:
                route = expense._expense_scan_find_route()
                values = {
                    'expense_scan_route_km': round(route.km, 1),
                    'expense_scan_route_minutes': route.minutes,
                    'expense_scan_route_estimated': route.estimated,
                    'expense_scan_route_fallback': route.fallback,
                    'expense_scan_route_source': route.source or False,
                    'expense_scan_route_path': expense._expense_scan_path_json(route),
                    'expense_scan_route_roads': expense._expense_scan_roads_json(route),
                }
            if expense.expense_scan_mileage and not keep_quantity:
                factor = 2 if expense.expense_scan_round_trip else 1
                quantity = values.get('expense_scan_route_km', expense.expense_scan_route_km) * factor
                if abs(quantity - expense.quantity) > 0.001:
                    values.update(quantity=quantity, expense_scan_route_reason=False)
            # The form names the expense as it goes; an import or another caller does not.
            if expense._expense_scan_route_may_rename():
                name = expense._expense_scan_route_name()
                if name != expense.name:
                    values.update(name=name, expense_scan_route_name=name)
            if values:
                expense.write(values)
            try:
                content = expense._expense_scan_route_picture(route)
            except Exception:  # noqa: BLE001 - the expense is saved without its picture
                _logger.warning("Route picture of expense %s failed", expense.id, exc_info=True)
                continue
            old = expense.expense_scan_route_attachment_id
            attachment = self.env['ir.attachment'].create({
                'name': "%s.png" % expense._expense_scan_route_name().replace("/", "-"),
                'raw': content,
                'mimetype': 'image/png',
                'res_model': 'hr.expense',
                'res_id': expense.id,
            })
            expense.write({'expense_scan_route_attachment_id': attachment.id,
                           'message_main_attachment_id': attachment.id})
            # The places used last come first in the list.
            (expense.expense_scan_route_from_id | expense.expense_scan_route_to_id).sudo().write(
                {'last_used': fields.Datetime.now()})
            if old:
                old.unlink()

    @staticmethod
    def _expense_scan_path_json(route):
        return json.dumps([[round(lat, 5), round(lon, 5)] for lat, lon in route.path])

    @staticmethod
    def _expense_scan_roads_json(route):
        return json.dumps([[ref, round(lat, 5), round(lon, 5)] for ref, (lat, lon) in route.roads])

    def _expense_scan_known_route(self):
        """The route already measured, from the fields of the expense."""
        self.ensure_one()
        try:
            path = [tuple(point) for point in json.loads(self.expense_scan_route_path or "[]")]
        except ValueError:
            path = []
        try:
            roads = [(ref, (lat, lon)) for ref, lat, lon in json.loads(self.expense_scan_route_roads or "[]")]
        except ValueError:
            roads = []
        return geo.Route(km=self.expense_scan_route_km, minutes=self.expense_scan_route_minutes,
                         path=path, estimated=self.expense_scan_route_estimated, roads=roads,
                         source=self.expense_scan_route_source or "")

    def _expense_scan_route_picture(self, route=None):
        """PNG of the route: the path, the places, the distance and the date."""
        self.ensure_one()
        origin, destination = self._expense_scan_places()
        start, end = origin._expense_scan_point(), destination._expense_scan_point()
        company = self.company_id or self.env.company
        if route is None:
            route = self._expense_scan_known_route()
        lang = self.employee_id.user_id.lang or self.env.user.lang or self.env.lang
        expense = self.with_context(lang=lang)
        env = expense.env
        km = round(route.km, 1)
        distance = env._("%(km)s km", km=km)
        if self.expense_scan_round_trip:
            distance = env._("%(km)s km × 2 = %(total)s km", km=km, total=round(km * 2, 1))
        details = [distance]
        if route.minutes:
            details.append(env._("%s per trip", geo.format_minutes(route.minutes)))
        if self.date:
            details.append(format_date(env, self.date))
        if route.estimated:
            details.append(env._("estimated distance"))
        lines = [
            expense._expense_scan_route_name(),
            "A  %s" % origin._expense_scan_public_address(),
            "B  %s" % destination._expense_scan_public_address(),
            " · ".join(details),
        ]
        background, credit = geo.choose_background(
            route, start, end, company.expense_scan_map_tiles_url, self._expense_scan_fetch,
            country_of=self._expense_scan_country_of(company))
        towns = []
        ign = route.source == 'ign' and not route.estimated
        if background and credit:
            if ign:
                attribution = env._("Route: IGN Géoplateforme (BD TOPO) · map © %s", credit)
            else:
                attribution = env._("Route: OSRM · map © %s", credit) \
                    if not route.estimated else env._("Map © %s", credit)
        else:
            if ign:
                attribution = env._("Route: IGN Géoplateforme (BD TOPO) · map data © OpenStreetMap contributors")
            else:
                attribution = env._("Route: OSRM · map data © OpenStreetMap contributors") \
                    if not route.estimated else env._("Map data © OpenStreetMap contributors")
            if not background and not route.estimated:
                # Without a map, the towns and road numbers show the way taken.
                towns = geo.towns_along(self._expense_scan_fetch, company.expense_scan_geocoder_url, route.path,
                                        language=(lang or 'en_US').replace('_', '-'),
                                        pause=None if odoo_module.current_test else time.sleep)
        fonts = tuple(self._expense_scan_font(name) for name in FONTS)
        return geo.render_route(route, start, end, lines, attribution, background=background or None,
                                fonts=fonts, towns=towns)

    def _expense_scan_country_of(self, company):
        """``country_of(point)`` for the choice of the national map: the geocoder, asked once per area."""
        base = company.expense_scan_geocoder_url
        fetch = self._expense_scan_fetch

        def country_of(point):
            key = (base, round(point.lat, 1), round(point.lon, 1))
            if key not in _COUNTRIES:
                if _COUNTRIES and not odoo_module.current_test:
                    time.sleep(1.0)  # one question a second, as Nominatim asks
                _COUNTRIES[key] = geo.country_code(fetch, base, point)
                while len(_COUNTRIES) > 2000:
                    _COUNTRIES.pop(next(iter(_COUNTRIES)))
            return _COUNTRIES[key]
        return country_of

    @staticmethod
    def _expense_scan_font(name):
        try:
            return file_path(name)
        except (FileNotFoundError, ValueError):
            return None

    def action_expense_scan_remeasure(self):
        """Ask the route services again, for a distance estimated or measured by the other route."""
        self.check_access('write')
        if self.filtered(lambda e: e.state != 'draft'):
            raise UserError(_("Only a draft expense is measured again."))
        for expense in self:
            if expense.expense_scan_route_from_id and expense.expense_scan_route_to_id:
                expense._expense_scan_draw_route(measure=True)
        return True

    def action_expense_scan_route_map(self):
        """The route on openstreetmap.org, to look at it on a real map."""
        self.ensure_one()
        origin, destination = self._expense_scan_places()
        start, end = origin._expense_scan_point(), destination._expense_scan_point()
        return {'type': 'ir.actions.act_url', 'url': geo.osm_link(start, end), 'target': 'new'}
