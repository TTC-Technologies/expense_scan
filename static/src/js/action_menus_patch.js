/** @odoo-module **/
// Copyright 2026 T.T.C. SAS
// License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
/**
 * On the expense list, the "Expense Sheet" button replaces the "Print" menu
 * (Odoo's report, one page per expense). The action is removed from the
 * "Actions" menu so that it does not appear twice.
 */
import { ActionMenus } from "@web/search/action_menus/action_menus";
import { patch } from "@web/core/utils/patch";
import { session } from "@web/session";
import { noteSelection } from "@expense_scan/js/selection_memory";

patch(ActionMenus.prototype, {
    /** "Expense Sheet" action, if it is in this bar. */
    get expenseSheetAction() {
        const actionId = session.expense_scan_sheet_action_id;
        if (this.props.resModel !== "hr.expense" || !actionId) {
            return null;
        }
        return (this.props.items.action || []).find((action) => action.id === actionId) || null;
    },

    async getActionItems(props) {
        const items = await super.getActionItems(props);
        const actionId = session.expense_scan_sheet_action_id;
        // Only the bar that shows the button loses the action. On a phone the selection has a single
        // menu (the cog menu, which inherits this class): the action stays in it.
        if (props.resModel !== "hr.expense" || !actionId || this.constructor.template !== "web.ActionMenus") {
            return items;
        }
        return items.filter((item) => item.action?.id !== actionId);
    },

    /** The expenses selected stay selected once the action is done (the list is built again). */
    async executeAction(action) {
        if (this.props.resModel === "hr.expense" && !this.props.isDomainSelected) {
            noteSelection(this.props.getActiveIds());
        }
        return super.executeAction(action);
    },

    onExpenseSheet() {
        this.executeAction(this.expenseSheetAction);
    },
});
