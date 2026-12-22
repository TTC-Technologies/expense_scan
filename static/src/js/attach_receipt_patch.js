// Copyright 2026 T.T.C. SAS
// License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
/**
 * "Add the receipt" at the top of an expense: it behaves as the paper clip of
 * the discussion thread (see chatter_patch.js). A new expense gets the
 * provisional values it needs to be saved, then the receipt is scanned.
 */
import { patch } from "@web/core/utils/patch";
import { AttachDocumentWidget } from "@web/views/widgets/attach_document/attach_document";

//: Fields edited on a new expense before its receipt, per record saved.
const pending = new Map();

patch(AttachDocumentWidget.prototype, {
    async beforeOpen() {
        const record = this.props.record;
        if (record.resModel !== "hr.expense" || record.resId) {
            return super.beforeOpen();
        }
        const changed = Object.keys(record._changes || {});
        const defaults = await this.env.services.orm.call(
            "hr.expense", "expense_scan_receipt_defaults", []);
        const values = {};
        if (!record.data.name) {
            values.name = defaults.name;
        }
        if (!record.data.product_id && defaults.product_id) {
            values.product_id = defaults.product_id;
        }
        if (Object.keys(values).length) {
            await record.update(values);
        }
        const saved = await super.beforeOpen();
        if (saved) {
            pending.set(record.resId, changed);
        }
        return saved;
    },

    async onFileUploaded(files) {
        await super.onFileUploaded(files);
        const { record } = this.props;
        if (record.resModel !== "hr.expense" || !record.resId) {
            return;
        }
        const changed = pending.get(record.resId);
        pending.delete(record.resId);
        const orm = this.env.services.orm;
        if (changed) {
            await orm.call("hr.expense", "expense_scan_analyze_new_receipt", [[record.resId], changed]);
        } else if (!(await orm.call("hr.expense", "expense_scan_receipt_attached", [[record.resId]]))) {
            return;
        }
        await record.load();
    },
});
