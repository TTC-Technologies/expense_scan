# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Who sees and changes what: the expenses, scans and vehicles of another employee, a manager and their
team, two companies, the receipts, the methods called from the web client, portal and public users, an
expense once posted."""
import base64
import unittest

from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import common, new_test_user, tagged

#: The smallest PNG: a receipt as far as the access rights go.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg==")


@tagged('post_install', '-at_install')
class TestSecurityRights(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, lang='en_US', no_reset_password=True))
        cls.company = cls.env.company
        cls.other_company = cls.env['res.company'].create({'name': "Other firm (rights test)"})
        cls.alice = new_test_user(cls.env, login='sec_alice', groups='base.group_user')
        cls.bob = new_test_user(cls.env, login='sec_bob', groups='base.group_user')
        cls.boss = new_test_user(cls.env, login='sec_boss',
                                 groups='base.group_user,hr_expense.group_hr_expense_team_approver')
        cls.chief = new_test_user(cls.env, login='sec_chief',
                                  groups='base.group_user,hr_expense.group_hr_expense_manager')
        cls.dora = new_test_user(cls.env, login='sec_dora', groups='base.group_user',
                                 company_id=cls.other_company.id, company_ids=[cls.other_company.id])
        cls.portal = new_test_user(cls.env, login='sec_portal', groups='base.group_portal')
        cls.public = cls.env.ref('base.public_user')
        Employee = cls.env['hr.employee']
        cls.boss_employee = Employee.create({'name': "Boss", 'user_id': cls.boss.id})
        cls.alice_employee = Employee.create({'name': "Alice", 'user_id': cls.alice.id,
                                              'parent_id': cls.boss_employee.id})
        cls.bob_employee = Employee.create({'name': "Bob", 'user_id': cls.bob.id})
        cls.dora_employee = Employee.create({'name': "Dora", 'user_id': cls.dora.id,
                                             'company_id': cls.other_company.id})
        cls.product = cls.env['product.product'].create({
            'name': "Taxi (rights test)", 'can_be_expensed': True, 'standard_price': 0.0})
        cls.alice_expense = cls.expense(cls.alice_employee)
        cls.bob_expense = cls.expense(cls.bob_employee)
        cls.receipt = cls.env['ir.attachment'].create({
            'name': "ticket.png", 'raw': PNG, 'res_model': 'hr.expense', 'res_id': cls.alice_expense.id})
        cls.alice_car = cls.env['expense.employee.vehicle'].create({
            'name': "Clio", 'employee_id': cls.alice_employee.id, 'fiscal_power': 4,
            'start_km': 1000.0, 'start_year': 2031})

    @classmethod
    def expense(cls, employee, **values):
        return cls.env['hr.expense'].with_company(employee.company_id).create(dict({
            'name': "Taxi", 'employee_id': employee.id, 'product_id': cls.product.id,
            'total_amount_currency': 25.0}, **values))

    # -- another employee --------------------------------------------------------------------------

    def test_an_employee_neither_reads_nor_changes_the_expense_of_another(self):
        Expense = self.env['hr.expense'].with_user(self.bob)
        self.assertFalse(Expense.search([('id', '=', self.alice_expense.id)]))
        with self.assertRaises(AccessError):
            self.alice_expense.with_user(self.bob).read(['total_amount_currency'])
        with self.assertRaises(AccessError):
            self.alice_expense.with_user(self.bob).write({'total_amount_currency': 1.0})
        with self.assertRaises(AccessError):
            self.alice_expense.with_user(self.bob).unlink()

    def test_the_methods_called_by_the_client_check_the_expense(self):
        foreign = self.alice_expense.with_user(self.bob)
        calls = {
            'expense_scan_retouch_data': (), 'expense_scan_pdf_preview': (),
            'expense_scan_auto_retouch_params': (), 'expense_scan_retouch_flatten': (),
            'action_expense_scan_retouch': (base64.b64encode(PNG).decode(),),
            'expense_scan_analyze_new_receipt': (), 'expense_scan_receipt_attached': (),
            'action_expense_scan_rescan': (), 'action_expense_scan_done': (), 'action_expense_scan_drop': (),
            'action_expense_scan_start': (), 'action_expense_scan_confirm_date': (),
            'action_expense_scan_spread_days': (), 'action_expense_scan_set_reinvoice': ('none',),
            'action_expense_scan_route_map': (), 'action_expense_scan_same_route': (),
            'action_expense_scan_open_vat_moves': (), 'action_expense_scan_unapprove': (),
            'action_expense_scan_reset_batch': (), 'action_expense_scan_pay': (),
            'action_expense_scan_correct_vat': (),
        }
        for name, args in calls.items():
            if not hasattr(foreign, name):
                continue
            with self.subTest(method=name):
                # A message about the expense itself would tell it exists and what it holds: only a refusal
                # of access is expected.
                try:
                    with self.env.cr.savepoint():
                        getattr(foreign, name)(*args)
                except AccessError:
                    continue
                except Exception as error:  # noqa: BLE001
                    self.fail("%s: %s: %s" % (name, type(error).__name__, error))
                self.fail("%s: no refusal" % name)

    def test_an_employee_neither_reads_nor_changes_the_vehicle_of_another(self):
        Vehicle = self.env['expense.employee.vehicle'].with_user(self.bob)
        self.assertFalse(Vehicle.search([('id', '=', self.alice_car.id)]))
        with self.assertRaises(AccessError):
            self.alice_car.with_user(self.bob).write({'start_km': 0.0})
        with self.assertRaises(AccessError):
            Vehicle.create({'name': "Not mine", 'employee_id': self.alice_employee.id})

    def test_the_mileage_of_another_is_not_read_through_an_expense(self):
        trip = self.expense(self.alice_employee, expense_vehicle_id=self.alice_car.id)
        with self.assertRaises(AccessError):
            trip.with_user(self.bob).read(['expense_vehicle_id', 'quantity'])

    # -- the manager and their team --------------------------------------------------------------

    def test_a_manager_sees_their_team_only(self):
        Expense = self.env['hr.expense'].with_user(self.boss)
        found = Expense.search([('id', 'in', (self.alice_expense | self.bob_expense).ids)])
        self.assertEqual(found, self.alice_expense)
        Vehicle = self.env['expense.employee.vehicle'].with_user(self.boss)
        self.assertEqual(Vehicle.search([('id', '=', self.alice_car.id)]), self.alice_car)

    def test_a_manager_reads_the_vehicle_of_the_team_but_does_not_change_its_distance(self):
        # The distance already driven and the fiscal power set what the employee is paid: theirs to enter,
        # or HR's and the expense managers'.
        with self.assertRaises(AccessError):
            self.alice_car.with_user(self.boss).write({'start_km': 9000.0})
        with self.assertRaises(AccessError):
            self.alice_car.with_user(self.boss).unlink()
        self.alice_car.with_user(self.alice).write({'start_km': 1200.0})
        self.alice_car.with_user(self.chief).write({'start_km': 1300.0})
        self.assertEqual(self.alice_car.start_km, 1300.0)

    # -- two companies -----------------------------------------------------------------------------

    def test_nothing_of_a_company_is_read_from_the_other(self):
        company = self.company
        self.env['expense.scan.place'].create({'name': "Office (rights test)", 'company_id': company.id})
        self.env['expense.scan.policy'].create({'name': "Policy (rights test)", 'company_id': company.id})
        self.env['expense.scan.export.template'].create({'name': "Sheet (rights test)", 'company_id': company.id})
        category = self.env['expense.mileage.vehicle'].create({'name': "Car (rights test)", 'company_id': company.id})
        self.env['expense.mileage.scale'].create({
            'vehicle_id': category.id, 'year': 2031, 'method': 'marginal',
            'line_ids': [Command.create({'distance_from': 0, 'rate': 0.5})]})
        self.env['expense.scan.sheet.archive'].create({
            'name': "Sheet of Alice", 'company_id': company.id, 'user_id': self.dora.id,
            'employee_ids': [Command.set(self.alice_employee.ids)],
            'expense_ids': [Command.set(self.alice_expense.ids)]})
        models = ['hr.expense', 'expense.employee.vehicle', 'expense.scan.place', 'expense.scan.policy',
                  'expense.scan.export.template', 'expense.mileage.vehicle', 'expense.mileage.scale',
                  'expense.mileage.scale.line', 'expense.scan.sheet.archive']
        for model in models:
            with self.subTest(model=model):
                Model = self.env[model].with_user(self.dora)
                leaked = Model.search([]).filtered(lambda record: 'company_id' in record._fields and record.sudo().company_id == company)
                if model == 'expense.mileage.scale.line':
                    leaked = Model.search([]).filtered(lambda line: line.sudo().scale_id.company_id == company)
                self.assertFalse(leaked, model)

    def test_an_expense_of_another_company_is_not_changed_from_this_one(self):
        theirs = self.expense(self.dora_employee)
        with self.assertRaises(AccessError):
            theirs.with_user(self.alice).read(['name'])
        with self.assertRaises(AccessError):
            self.alice_expense.with_user(self.dora).write({'name': "Mine now"})

    # -- the receipts ------------------------------------------------------------------------------

    def test_a_receipt_is_read_by_its_owner_and_the_managers_only(self):
        for user in (self.alice, self.boss, self.chief):
            with self.subTest(user=user.login):
                self.assertTrue(self.receipt.with_user(user).raw)
        for user in (self.bob, self.dora, self.portal):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.receipt.with_user(user).raw

    def test_the_files_of_a_sheet_are_read_by_those_who_read_the_sheet(self):
        archive = self.env['expense.scan.sheet.archive'].create({
            'name': "Sheet of Alice", 'company_id': self.company.id, 'user_id': self.alice.id,
            'employee_ids': [Command.set(self.alice_employee.ids)],
            'expense_ids': [Command.set(self.alice_expense.ids)]})
        archive._expense_scan_add_files([("sheet.pdf", b"%PDF-1.4 test", 'summary')])
        files = archive.attachment_ids
        self.assertTrue(files)
        self.assertTrue(files.with_user(self.alice).mapped('raw'))
        with self.assertRaises(AccessError):
            files.with_user(self.bob).mapped('raw')

    def test_a_sheet_cannot_be_made_of_the_expenses_of_another(self):
        Archive = self.env['expense.scan.sheet.archive'].with_user(self.bob)
        with self.assertRaises(AccessError):
            Archive.create({'name': "Forged", 'company_id': self.company.id,
                            'expense_ids': [Command.set(self.alice_expense.ids)]})
        mine = self.env['expense.scan.sheet.archive'].create({
            'name': "Sheet of Bob", 'company_id': self.company.id, 'user_id': self.bob.id,
            'employee_ids': [Command.set(self.bob_employee.ids)],
            'expense_ids': [Command.set(self.bob_expense.ids)]})
        with self.assertRaises((AccessError, UserError)):
            mine.with_user(self.bob).write({'expense_ids': [Command.link(self.alice_expense.id)]})
        mine.with_user(self.bob).write({'name': "Sheet of Bob, renamed"})
        # A sheet that holds an expense its user no longer reads does not give out its receipts.
        mine.expense_ids = [Command.link(self.alice_expense.id)]
        with self.assertRaises(AccessError):
            mine.with_user(self.bob).action_expense_scan_complete_formats()

    # -- portal and public -------------------------------------------------------------------------

    def test_portal_and_public_users_read_nothing(self):
        models = ['hr.expense', 'expense.employee.vehicle', 'expense.scan.place', 'expense.scan.policy',
                  'expense.scan.policy.rule', 'expense.scan.export.template', 'expense.scan.export.column',
                  'expense.mileage.vehicle', 'expense.mileage.scale', 'expense.mileage.scale.line',
                  'expense.scan.sheet.archive', 'expense.scan.correction', 'expense.scan.sheet.wizard',
                  'expense.scan.sirene']
        for user in (self.portal, self.public):
            for model in models:
                with self.subTest(user=user.login, model=model), self.assertRaises(AccessError):
                    self.env[model].with_user(user).search([])
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.receipt.with_user(user).raw

    # -- methods that work in sudo -----------------------------------------------------------------

    def test_a_scale_is_not_copied_by_an_employee(self):
        category = self.env['expense.mileage.vehicle'].create({'name': "Car (copy test)", 'company_id': self.company.id})
        scale = self.env['expense.mileage.scale'].create({'vehicle_id': category.id, 'year': 2031, 'method': 'marginal'})
        with self.assertRaises(AccessError):
            scale.with_user(self.bob).action_copy_next_year()

    # -- an expense once approved or posted ---------------------------------------------------------

    def test_an_approved_expense_is_not_changed_by_its_employee(self):
        expense = self.expense(self.alice_employee)
        expense.sudo().write({'approval_state': 'approved'})
        with self.assertRaises(AccessError):
            expense.with_user(self.alice).write({'total_amount_currency': 999.0})

    def test_a_posted_expense_is_not_changed_through_the_api(self):
        if not self.company.chart_template:
            raise unittest.SkipTest("no chart of accounts")
        expense = self.expense(self.alice_employee)
        expense.action_submit()
        expense._do_approve()
        expense.action_post()
        self.assertTrue(expense.account_move_id)
        for user in (self.boss, self.chief):
            for values in ({'total_amount_currency': 999.0}, {'quantity': 3}, {'date': '2020-01-01'},
                           {'employee_id': self.bob_employee.id}, {'product_id': self.product.id}):
                with self.subTest(user=user.login, values=values), \
                        self.assertRaises((AccessError, UserError, ValidationError)):
                    expense.with_user(user).write(values)
        self.assertEqual(expense.total_amount_currency, 25.0)
