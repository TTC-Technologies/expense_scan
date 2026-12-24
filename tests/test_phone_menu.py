# -*- coding: utf-8 -*-
# Copyright 2026 T.T.C. SAS
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
"""The "Expense Sheet" action of the list on a phone, where the selection only has the cog menu."""
import json
import shutil
import subprocess

from odoo.tests import common, tagged
from odoo.tools import file_path

HARNESS = r"""
const source = require("fs").readFileSync(process.argv[1], "utf8").replace(/^import .*$/gm, "");
class ActionMenus {
    async getActionItems() { return [{ action: { id: 7 } }, { action: { id: 8 } }]; }
    async executeAction() {}
}
class CogMenu extends ActionMenus {}
ActionMenus.template = "web.ActionMenus";
CogMenu.template = "web.CogMenu";
const patch = (target, methods) => {
    const parent = Object.defineProperties({}, Object.getOwnPropertyDescriptors(target));
    Object.defineProperties(target, Object.getOwnPropertyDescriptors(methods));
    Object.setPrototypeOf(methods, parent);
};
new Function("ActionMenus", "patch", "session", "noteSelection", source)(
    ActionMenus, patch, { expense_scan_sheet_action_id: 7 }, () => {});
(async () => {
    const ids = async (menu) => (await new menu().getActionItems({ resModel: "hr.expense" })).map((i) => i.action.id);
    console.log(JSON.stringify([await ids(ActionMenus), await ids(CogMenu)]));
})();
"""


@tagged('post_install', '-at_install')
class TestPhoneMenu(common.BaseCase):

    def test_the_sheet_action_stays_in_the_cog_menu(self):
        node = shutil.which('node') or shutil.which('nodejs')
        if not node:
            self.skipTest("Node.js is not installed")
        patched = file_path('expense_scan/static/src/js/action_menus_patch.js')
        output = subprocess.run([node, '-e', HARNESS, patched], capture_output=True, text=True, check=True,
                                timeout=60).stdout
        # The bar with the button loses the action; the cog menu, the only one of a phone, keeps it.
        self.assertEqual(json.loads(output), [[8], [7, 8]])


@tagged('post_install', '-at_install')
class TestSelectionActionsOnCards(common.TransactionCase):

    def test_actions_are_bound_to_the_cards_too(self):
        """A phone shows cards: an action bound to the list alone is out of reach there."""
        bound = self.env['ir.actions.actions'].get_bindings('hr.expense')
        ours = [action for actions in bound.values() for action in actions
                if 'list' in action.get('binding_view_types', '')
                and self.env['ir.model.data'].search_count([
                    ('module', '=', 'expense_scan'), ('res_id', '=', action['id']),
                    ('model', 'like', 'ir.actions.')])]
        self.assertTrue(ours)
        for action in ours:
            self.assertIn('kanban', action['binding_view_types'], action['name'])

