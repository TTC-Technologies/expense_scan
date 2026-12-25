# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""Expense sheets: numbering, checks, Excel and receipts."""
import base64
import io
from datetime import date

from odoo.exceptions import UserError
from odoo.tests import common, tagged
from odoo.addons.expense_scan.models.odoo_compat import binary_bytes

from .tax_setup import ensure_fiscal_country


def png(color=(200, 30, 30)):
    from PIL import Image
    output = io.BytesIO()
    Image.new('RGB', (60, 90), color).save(output, format='PNG')
    return output.getvalue()


def two_page_pdf():
    from reportlab.pdfgen import canvas
    output = io.BytesIO()
    pdf = canvas.Canvas(output)
    for text in ("page 1", "page 2"):
        pdf.drawString(100, 700, text)
        pdf.showPage()
    pdf.save()
    return output.getvalue()


@tagged('post_install', '-at_install')
class TestExpenseSheet(common.TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # The sheet texts are checked in English, whatever the database language.
        cls.env['res.lang']._activate_lang('en_US')
        cls.env = cls.env(context=dict(cls.env.context, lang='en_US'))
        cls.Sheet = cls.env['expense.scan.sheet']
        cls.employee = cls.env['hr.employee'].create({'name': "Léon Fiche"})
        Product = cls.env['product.product']
        cls.meal = Product.create({'name': "Repas fiche", 'can_be_expensed': True})
        cls.flat = Product.create({'name': "Forfait fiche", 'can_be_expensed': True,
                                   'standard_price': 36.4})
        cls.project = cls.env['project.project'].create({'name': "Mission fiche"})

    def expense(self, name, day, product=None, total=10.0, **values):
        return self.env['hr.expense'].create(dict({
            'name': name, 'employee_id': self.employee.id,
            'product_id': (product or self.meal).id, 'date': date(2026, 8, day),
            'total_amount_currency': total,
        }, **values))

    def attach(self, expense, raw, name, mimetype):
        return self.env['ir.attachment'].create({
            'name': name, 'raw': raw, 'mimetype': mimetype,
            'res_model': 'hr.expense', 'res_id': expense.id,
        })

    def test_chronological_numbering_and_sub_numbers(self):
        late = self.expense("Tard", 20)
        early = self.expense("Tôt", 3)
        self.attach(early, png(), "a.png", 'image/png')
        self.attach(early, png(), "b.png", 'image/png')
        self.attach(late, png(), "c.png", 'image/png')
        flat = self.expense("Forfait", 10, product=self.flat, quantity=2)
        lines = self.Sheet._lines(late | early | flat)
        self.assertEqual([line['description'] for line in lines], ["Tôt", "Forfait", "Tard"])
        self.assertEqual(lines[0]['n'], "1.1 to 1.2")
        self.assertEqual([label for label, _a in lines[0]['receipts']], ["1.1", "1.2"])
        self.assertTrue(lines[1]['flat_rate'])
        self.assertFalse(lines[1]['receipts'])
        self.assertEqual(lines[1]['quantite'], 2)
        self.assertEqual(lines[2]['n'], "3")

    def test_vat_summary_groups_by_rate(self):
        ensure_fiscal_country(self.env)
        Tax = self.env['account.tax']

        def purchase_tax(rate):
            return Tax.search([
                ('company_id', '=', self.env.company.id), ('type_tax_use', '=', 'purchase'),
                ('amount_type', '=', 'percent'), ('amount', '=', rate)], limit=1) \
                or Tax.create({'name': "Achats %s %% essai" % rate, 'amount': rate,
                               'amount_type': 'percent', 'type_tax_use': 'purchase'})

        tax_10, tax_20 = purchase_tax(10.0), purchase_tax(20.0)
        a = self.expense("Dix", 1, total=11.0, tax_ids=[(6, 0, tax_10.ids)])
        a.scan_tax_amount = 1.0
        b = self.expense("Dix bis", 2, total=22.0, tax_ids=[(6, 0, tax_10.ids)])
        b.scan_tax_amount = 2.0
        c = self.expense("Mêlés", 3, total=12.0, tax_ids=[(6, 0, tax_20.ids)])
        c.write({'scan_tax_amount': 1.4,
                 'scan_detected_tax': "several rates, up to 20.0 % — 1.40",
                 'expense_scan_mixed_rates': True})
        d = self.expense("Sans", 4, total=5.0, tax_ids=[(5, 0, 0)])
        rows = {row['rate']: row for row in self.Sheet._vat_summary(
            self.Sheet._lines(a | b | c | d))}
        self.assertEqual(rows[0.1]['total_tva'], 3.0)
        self.assertEqual(rows[0.1]['count'], 2)
        self.assertAlmostEqual(rows[0.2]['total_tva'], 1.4)
        self.assertIn("mixed", rows[0.2]['label'])
        self.assertEqual(rows[0.0]['total_ttc'], 5.0)

    def test_reinvoice_only_template_refuses_other_expenses(self):
        template = self.env['expense.scan.export.template'].create({
            'name': "Refacturable", 'reinvoice_only': True})
        ok = self.expense("Oui", 1, reinvoice_mode='project', project_id=self.project.id)
        other = self.expense("Non", 2, reinvoice_mode='none')
        self.Sheet._check_template(template, ok)
        with self.assertRaises(UserError):
            self.Sheet._check_template(template, ok | other)

    def workbook(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl missing")
        book = openpyxl.Workbook()
        sheet = book.active
        sheet['A1'] = "SUIVI"
        sheet['C4'] = "previous service"
        for row in range(8, 11):
            sheet['A%s' % row] = row - 7
            sheet['E%s' % row] = None
            sheet['L%s' % row] = "=IF(OR($E%s=\"\",$E%s=0),0,$E%s*K%s)" % (row, row, row, row)
        sheet['L8'] = 99  # old data entered by hand
        sheet.row_dimensions[10].hidden = True  # as in the real template
        sheet.row_dimensions[11].height = 24.75
        sheet['A11'] = "TOTAL"
        sheet['L11'] = "=SUM(L8:L10)"
        sheet['K2'] = "=L11*2"  # a total used elsewhere in the sheet
        output = io.BytesIO()
        book.save(output)
        template = self.env['expense.scan.export.template'].create({
            'name': "Essai", 'file': base64.b64encode(output.getvalue()).decode(),
            'first_row': 8, 'last_row': 10,
            'column_ids': [
                (0, 0, {'cell': 'A', 'value': 'n'}),
                (0, 0, {'cell': 'B', 'value': 'date'}),
                (0, 0, {'cell': 'L', 'value': 'total_ttc'}),
                (0, 0, {'cell': 'C4', 'value': 'prestation'}),
            ],
        })
        return openpyxl, template

    def test_excel_fills_and_clears(self):
        openpyxl, template = self.workbook()
        expense = self.expense("Seul", 5, total=12.5, reinvoice_mode='project',
                               project_id=self.project.id)
        # The project is only cited if a project filter is applied.
        content = self.Sheet.with_context(
            expense_scan_sheet_project_ids=self.project.ids)._excel(template, expense)
        sheet = openpyxl.load_workbook(io.BytesIO(content)).active
        self.assertEqual(sheet['A8'].value, "1")
        self.assertEqual(sheet['L8'].value, 12.5)
        self.assertEqual(sheet['B8'].value.date(), date(2026, 8, 5))
        self.assertEqual(sheet['C4'].value, "Mission fiche")
        unfiltered = openpyxl.load_workbook(io.BytesIO(
            self.Sheet._excel(template, expense))).active
        self.assertEqual(unfiltered['C4'].value, "Statement of selected expenses")
        # The empty rows are gone: the total follows at once.
        self.assertEqual(sheet['A9'].value, "TOTAL")
        self.assertEqual(sheet['L9'].value, "=SUM(L8:L8)")
        self.assertEqual(sheet['K2'].value, "=L9*2")
        self.assertIsNone(sheet['A11'].value)

    def test_basic_template_is_delivered_and_usable(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl missing")
        template = self.env.ref('expense_scan.export_template_basic')
        template.action_expense_scan_generate_file()
        self.assertTrue(template.filename.endswith(".xlsx"))
        blank = openpyxl.load_workbook(io.BytesIO(binary_bytes(template.file))).active
        self.assertEqual(blank['K7'].value, "Subtotal incl. tax")
        self.assertEqual(blank['K10'].value, "=SUM(K8:K9)")
        self.assertEqual(blank['A3'].value, "Employee")

        expenses = self.expense("Un", 1, total=10.0) | self.expense("Deux", 2, total=5.0) \
            | self.expense("Trois", 3, total=2.5)
        sheet = openpyxl.load_workbook(io.BytesIO(self.Sheet._excel(template, expenses))).active
        self.assertEqual(sheet['K10'].value, 2.5)
        self.assertEqual(sheet['K11'].value, "=SUM(K8:K10)")
        self.assertEqual(sheet['B3'].value, self.employee.name)

    def test_excel_grows_beyond_its_rows(self):
        openpyxl, template = self.workbook()
        expenses = self.env['hr.expense']
        for day in range(1, 6):
            expenses |= self.expense("J%s" % day, day, total=float(day))
        content = self.Sheet._excel(template, expenses)
        sheet = openpyxl.load_workbook(io.BytesIO(content)).active
        self.assertEqual(sheet['L12'].value, 5.0)
        self.assertEqual(sheet['A13'].value, "TOTAL")
        self.assertEqual(sheet['L13'].value, "=SUM(L8:L12)")
        self.assertEqual(sheet['K2'].value, "=L13*2")
        # Added rows visible, height of the total row kept.
        self.assertFalse(any(sheet.row_dimensions[row].hidden for row in range(8, 13)))
        self.assertEqual(sheet.row_dimensions[13].height, 24.75)

    def test_receipts_pdf_has_one_page_per_receipt(self):
        from odoo.tools.pdf import PdfFileReader
        first = self.expense("Photo", 1)
        second = self.expense("Facture", 2)
        self.attach(first, png(), "photo.png", 'image/png')
        self.attach(second, two_page_pdf(), "facture.pdf", 'application/pdf')
        flat = self.expense("Forfait", 3, product=self.flat)
        self.attach(flat, png(), "inutile.png", 'image/png')
        content = self.Sheet._receipts_pdf(self.Sheet._lines(first | second | flat))
        self.assertEqual(len(PdfFileReader(io.BytesIO(content), strict=False).pages), 3)

    def test_summary_renders(self):
        expense = self.expense("Récap", 4, total=20.0)
        html, _kind = self.env['ir.actions.report']._render_qweb_html(
            'expense_scan.action_report_expense_sheet', expense.ids,
            data={'expense_ids': expense.ids})
        self.assertIn("Récap", html.decode())

    def test_wizard_filters_and_zips_per_employee(self):
        other = self.env['hr.employee'].create({'name': "Jules Fiche"})
        mine = self.expense("A moi", 1, reinvoice_mode="project",
                            project_id=self.project.id)
        theirs = self.expense("A lui", 2, employee_id=other.id,
                              reinvoice_mode="project", project_id=self.project.id)
        skipped = self.expense("Pas refacturable", 3, reinvoice_mode="none")
        for expense in mine | theirs | skipped:
            self.attach(expense, png(), "t.png", "image/png")
        wizard = self.env["expense.scan.sheet.wizard"].with_context(
            active_model="hr.expense", active_ids=(mine | theirs | skipped).ids).create({
                "scope": "reinvoice", "summary": False, "receipts": True})
        self.assertEqual(wizard.selected_count, 2)
        wizard.action_generate()
        self.assertTrue(wizard.result_name.endswith(".zip"))
        # Kept with its files, one per employee.
        archive = self.env["expense.scan.sheet.archive"].search(
            [("expense_ids", "in", mine.ids)], limit=1)
        self.assertEqual(archive.expense_ids, mine | theirs)
        self.assertEqual(len(archive.attachment_ids), 2)
        self.assertEqual(archive.employee_ids, mine.employee_id | other)
        # The files are in the archive: Odoo 20 drops "datas" at creation, which left them empty.
        self.assertTrue(all(attachment.raw for attachment in archive.attachment_ids))

    def test_the_archive_reads_as_a_month_only_when_a_month_was_asked(self):
        Archive = self.env["expense.scan.sheet.archive"]
        expense = self.expense("Periode", 1)
        month = Archive._expense_scan_keep(expense, [], "m", date_from=date(2026, 10, 1), date_to=date(2026, 10, 31),
                                           is_month=True)
        self.assertEqual(month.period_label, "10/2026")
        # A range typed by the user, even from the 1st to the last day: the dates, not a guess.
        custom = Archive._expense_scan_keep(expense, [], "c", date_from=date(2026, 10, 1), date_to=date(2026, 10, 31))
        self.assertNotEqual(custom.period_label, "10/2026")
        self.assertIn("2026", custom.period_label)
        # Newest period first, whatever the day of generation.
        older = Archive._expense_scan_keep(expense, [], "o", date_from=date(2026, 8, 1), date_to=date(2026, 8, 31),
                                           is_month=True)
        found = Archive.search([("id", "in", (month | custom | older).ids)])
        self.assertEqual(found[-1], older)

    def test_the_sheet_holds_every_expense_with_its_receipt_and_the_total_to_reimburse(self):
        Sheet = self.env["expense.scan.sheet"]
        own = self.expense("Paye par moi", 1, total=30.0)
        company = self.expense("Paye par la societe", 2, total=70.0, payment_mode="company_account",
                               reinvoice_mode="none")
        for expense in own | company:
            self.attach(expense, png(), "t.png", "image/png")
        both = own | company
        header = Sheet._header(both, Sheet._lines(both))
        self.assertAlmostEqual(header["total_ttc"], 100.0)
        self.assertAlmostEqual(header["a_rembourser"], 30.0)
        # The receipts of the two are in the sheet: two pages.
        from odoo.tools.pdf import PdfFileReader
        receipts = Sheet._receipts_pdf(Sheet._lines(both))
        self.assertEqual(len(PdfFileReader(io.BytesIO(receipts), strict=False).pages), 2)
        # By default the wizard keeps the expense paid by the company; unticked, the sheet is the former one.
        wizard = self.env["expense.scan.sheet.wizard"].with_context(
            active_model="hr.expense", active_ids=both.ids).create({"summary": False, "receipts": True})
        self.assertTrue(wizard.company_paid)
        archive, _files = wizard._expense_scan_generate()
        self.assertEqual(archive.expense_ids, both)
        self.assertTrue(archive.company_paid)

    def test_each_one_finds_their_sheets_and_the_approver_those_of_the_people_followed(self):
        Users = self.env["res.users"].with_context(no_reset_password=True)
        group = self.env.ref
        def user(login, *groups):
            return Users.create({"name": login, "login": login, "group_ids": [(6, 0, [group(g).id for g in (
                "base.group_user",) + groups])]})
        boss, mine, other = user("sheet_boss", "hr_expense.group_hr_expense_team_approver"), user("sheet_mine"), user("sheet_other")
        Employee = self.env["hr.employee"]
        boss_employee = Employee.create({"name": "Boss", "user_id": boss.id})
        mine_employee = Employee.create({"name": "Moi", "user_id": mine.id, "parent_id": boss_employee.id})
        other_employee = Employee.create({"name": "Autre", "user_id": other.id})
        Archive = self.env["expense.scan.sheet.archive"]
        sheets = {}
        for key, employee in (("mine", mine_employee), ("other", other_employee), ("boss", boss_employee)):
            expense = self.expense(key, 1, employee_id=employee.id)
            sheets[key] = Archive._expense_scan_keep(expense, [], key, date_from=date(2026, 8, 1),
                                                     date_to=date(2026, 8, 31), is_month=True)
        seen = lambda who: Archive.with_user(who).search([("id", "in", [s.id for s in sheets.values()])]).mapped("name")
        self.assertEqual(sorted(seen(mine)), ["mine"])
        self.assertEqual(sorted(seen(other)), ["other"])
        self.assertEqual(sorted(seen(boss)), ["boss", "mine"])

    def test_file_name_of_several_months_and_of_one_person_in_two_companies(self):
        first = self.expense("Juin", 1)
        first.date = date(2026, 6, 30)
        last = self.expense("Août", 2)
        company = self.env['res.company'].create({'name': "Seconde société (fiche)"})
        twin = self.env['hr.employee'].create({'name': "Léon Fiche", 'company_id': company.id})
        other = self.env['hr.expense'].with_company(company).create({
            'name': "Ailleurs", 'employee_id': twin.id, 'company_id': company.id,
            'date': date(2026, 8, 3), 'total_amount_currency': 5.0})
        stem = self.Sheet._file_stem(first | last | other, "Report")
        self.assertEqual(stem, "Report_Léon Fiche_06-2026_08-2026")
        self.assertEqual(self.Sheet._file_stem(last, "Report"), "Report_Léon Fiche_08-2026")

    def test_the_internal_and_the_client_sheets_are_told_apart(self):
        Archive = self.env["expense.scan.sheet.archive"]
        expense = self.expense("Les deux", 1, reinvoice_mode="project", project_id=self.project.id)
        self.attach(expense, png(), "t.png", "image/png")
        month = dict(date_from=date(2026, 8, 1), date_to=date(2026, 8, 31), is_month=True)
        internal = Archive._expense_scan_keep(expense, [("a.pdf", b"x", "summary")], "i", scope="all", **month)
        client = Archive._expense_scan_keep(expense, [("b.pdf", b"x", "summary")], "c", scope="reinvoice", **month)
        # The same expenses for the two uses: two lines, never one for the other.
        self.assertNotEqual(internal, client)
        self.assertEqual((internal.sheet_kind, client.sheet_kind), ("internal", "client"))
        # The kind is in the name of the files, whichever way they are built.
        Sheet = self.env["expense.scan.sheet"]
        self.assertIn("internal", Sheet.with_context(expense_scan_sheet_kind="internal")._file_stem(expense, "Report"))
        self.assertIn("client", Sheet.with_context(expense_scan_sheet_kind="client")._file_stem(expense, "Report"))
        self.assertNotIn("client", Sheet._file_stem(expense, "Report"))

    def test_a_sheet_asked_again_completes_its_record_with_the_other_formats(self):
        Archive = self.env["expense.scan.sheet.archive"]
        expense = self.expense("Formats", 1)
        self.attach(expense, png(), "t.png", "image/png")
        month = dict(date_from=date(2026, 10, 1), date_to=date(2026, 10, 31), is_month=True)
        first = Archive._expense_scan_keep(expense, [("a.pdf", b"summary", "summary")], "s", **month)
        self.assertEqual(first.formats, "PDF summary")
        # Same expenses, same period: the same record, with the new format beside the first.
        second = Archive._expense_scan_keep(expense, [("a.xlsx", b"excel", "excel")], "s", **month)
        self.assertEqual(second, first)
        self.assertEqual(first.formats, "PDF summary, Excel")
        self.assertEqual(len(first.attachment_ids), 2)
        # The same format again replaces the file instead of piling up.
        Archive._expense_scan_keep(expense, [("b.pdf", b"newer", "summary")], "s", **month)
        self.assertEqual(len(first.attachment_ids), 2)
        kept = first.attachment_ids.filtered(lambda a: a.expense_scan_kind == "summary").raw
        self.assertEqual(getattr(kept, "content", kept), b"newer")  # a BinaryValue in Odoo 20
        # The button builds what is missing: here the receipts.
        self.assertTrue(first.has_missing_formats)
        first.action_expense_scan_complete_formats()
        self.assertIn("receipts", first.attachment_ids.mapped("expense_scan_kind"))
        self.assertEqual(len(Archive.search([("expense_ids", "in", expense.ids)])), 1)

    def test_an_employee_generates_their_own_sheet(self):
        """Without the right to read employees: the archive of the sheet is still kept, and readable."""
        user = self.env['res.users'].create({
            'name': "Camille Fiche", 'login': 'camille_fiche_zz',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id])]})
        mine = self.env['hr.employee'].create({'name': "Camille Fiche", 'user_id': user.id})
        expense = self.expense("Mon repas", 4, employee_id=mine.id)
        self.attach(expense, png(), "t.png", "image/png")
        wizard = self.env["expense.scan.sheet.wizard"].with_user(user).with_context(
            active_model="hr.expense", active_ids=expense.ids).create({"summary": False, "receipts": True})
        wizard.action_generate()
        archive = self.env["expense.scan.sheet.archive"].with_user(user).search([("expense_ids", "in", expense.ids)])
        self.assertEqual(len(archive), 1)
        self.assertEqual(len(archive.attachment_ids), 1)
        # Odoo 20 hides the employees from a user who may not read them; the link is there all the same.
        self.assertEqual(archive.sudo().employee_ids.ids, mine.ids)

    def test_wizard_sends_the_sheet_by_email(self):
        expense = self.expense("A envoyer", 1)
        self.attach(expense, png(), "t.png", "image/png")
        wizard = self.env["expense.scan.sheet.wizard"].with_context(
            active_model="hr.expense", active_ids=expense.ids).create(
                {"summary": False, "receipts": True})
        action = wizard.action_send()
        self.assertEqual(action["res_model"], "mail.compose.message")
        archive = self.env["expense.scan.sheet.archive"].browse(
            action["context"]["default_res_ids"])
        self.assertEqual(action["context"]["default_attachment_ids"][0][2],
                         archive.attachment_ids.ids)
        composer = self.env["mail.compose.message"].with_context(action["context"]).create(
            {"partner_ids": [(6, 0, self.env.user.partner_id.ids)]})
        composer._action_send_mail()
        message = archive.message_ids.filtered(lambda m: m.message_type == "comment")
        self.assertEqual(message.attachment_ids, archive.attachment_ids)

    def test_wizard_counts_while_editing(self):
        """Choosing a project in the dialog counts its expenses at once."""
        from odoo.tests import Form
        on_mission = self.expense("Mission", 1, reinvoice_mode="project",
                                  project_id=self.project.id)
        elsewhere = self.expense("Ailleurs", 2, reinvoice_mode="project",
                                 project_id=self.env["project.project"].create(
                                     {"name": "Autre mission fiche"}).id)
        wizard = self.env["expense.scan.sheet.wizard"].with_context(
            active_model="hr.expense", active_ids=(on_mission | elsewhere).ids)
        with Form(wizard) as form:
            self.assertTrue(form.selected_summary.startswith("2 "))
            form.scope = 'reinvoice'
            self.assertIn("re-invoiced", form.selected_summary)
            self.assertNotIn("incl. tax", form.selected_summary)
            form.project_ids.add(self.project)
            self.assertTrue(form.selected_summary.startswith("1 "))

    def test_period_dates(self):
        Wizard = self.env["expense.scan.sheet.wizard"]
        self.assertEqual(Wizard._period_dates('current', date(2026, 9, 28)),
                         (date(2026, 9, 1), date(2026, 9, 30)))
        self.assertEqual(Wizard._period_dates('previous', date(2026, 3, 15)),
                         (date(2026, 2, 1), date(2026, 2, 28)))
        self.assertEqual(Wizard._period_dates('previous', date(2026, 1, 5)),
                         (date(2025, 12, 1), date(2025, 12, 31)))

    def test_wizard_opened_from_the_menu_picks_the_period(self):
        """'Expense sheets > Other period': the expenses of the chosen dates."""
        other = self.env['hr.employee'].create({'name': "Jules Période"})
        inside = self.expense("Dedans", 10)
        self.expense("Dehors", 25)
        self.expense("Autre salarié", 10, employee_id=other.id)
        self.expense("Refusée", 11).write({'approval_state': 'refused'})
        wizard = self.env["expense.scan.sheet.wizard"].with_context(
            default_period='custom').create({
                'employee_ids': [(6, 0, self.employee.ids)],
                'date_from': date(2026, 8, 5), 'date_to': date(2026, 8, 20),
                'scope': 'all', 'summary': False, 'receipts': True})
        wizard._onchange_period()
        self.assertEqual(wizard.expense_ids, inside)
        self.assertEqual(wizard.selected_count, 1)

    def test_reset_buttons_are_renamed(self):
        """Both "Reset" buttons of Odoo (accountant or not) are renamed."""
        arch = self.env.ref('hr_expense.hr_expense_view_form').sudo()._get_combined_arch()
        buttons = arch.xpath("//header/button[@name='action_reset']")
        self.assertEqual(len(buttons), 2)
        self.assertEqual({button.get('string') for button in buttons}, {"Back to draft"})

    def test_same_day_expenses_follow_the_ticket_time(self):
        from datetime import datetime
        evening = self.expense("Soir", 7, scan_datetime=datetime(2026, 8, 7, 19, 30))
        morning = self.expense("Matin", 7, scan_datetime=datetime(2026, 8, 7, 8, 15))
        noon = self.expense("Midi", 7, scan_datetime=datetime(2026, 8, 7, 12, 40))
        day_before = self.expense("Veille", 6)
        found = self.env['hr.expense'].search([('id', 'in', (
            evening | morning | noon | day_before).ids)])
        self.assertEqual(found.mapped('name'), ["Soir", "Midi", "Matin", "Veille"])

    def test_the_mission_filter_never_drops_part_of_the_selection(self):
        mission = self.env['project.project'].create({'name': "Mission fiche"})
        with_mission = self.expense("Avec", 1, reinvoice_mode="none", project_id=mission.id)
        without = self.expense("Sans", 2, reinvoice_mode="none")
        Sheet = self.env['expense.scan.sheet.wizard'].with_context(active_model='hr.expense', active_ids=(with_mission | without).ids)
        self.assertFalse(Sheet.default_get(['expense_ids', 'project_ids']).get('project_ids'))
        alone = Sheet.with_context(active_ids=with_mission.ids)
        self.assertEqual(alone.default_get(['expense_ids', 'project_ids'])['project_ids'], [(6, 0, mission.ids)])

    def test_not_reinvoiced_expense_keeps_its_mission(self):
        expense = self.expense("Suivi", 1, reinvoice_mode="none")
        values = expense._expense_scan_project_values(self.project, reinvoice=False)
        self.assertEqual(values["reinvoice_mode"], "none")
        self.assertEqual(values["project_id"], self.project.id)
        self.assertNotIn("sale_order_id", values)

    def test_mission_change_moves_the_automatic_analytic(self):
        """The automatic analytic follows the project; a manual distribution is kept."""
        first = self.env["project.project"].create({"name": "Mission A analytique"})
        second = self.env["project.project"].create({"name": "Mission B analytique"})
        expense = self.expense("Imputée", 3, reinvoice_mode="none", project_id=first.id)
        if "account_id" not in first._fields or not first.account_id:
            self.skipTest("no analytic plan for projects")
        self.assertEqual(expense.analytic_distribution, {str(first.account_id.id): 100.0})

        expense.project_id = second
        self.assertTrue(second.account_id)
        self.assertEqual(expense.analytic_distribution, {str(second.account_id.id): 100.0})

        expense.project_id = False
        self.assertFalse(expense.analytic_distribution)

        manual = {str(first.account_id.id): 50.0, str(second.account_id.id): 50.0}
        expense.write({"project_id": first.id, "analytic_distribution": manual})
        expense.project_id = second
        self.assertEqual(expense.analytic_distribution, manual)

    def test_task_proposed_in_user_order(self):
        Task = self.env["project.task"]
        later = Task.create({"name": "Seconde", "project_id": self.project.id, "sequence": 20})
        first = Task.create({"name": "Première", "project_id": self.project.id, "sequence": 5})
        expense = self.expense("Tâche", 4)
        values = expense._expense_scan_project_values(self.project)
        self.assertEqual(values["expense_scan_task_id"], first.id)
        first.state = "1_done"
        values = expense._expense_scan_project_values(self.project)
        self.assertEqual(values["expense_scan_task_id"], later.id)
