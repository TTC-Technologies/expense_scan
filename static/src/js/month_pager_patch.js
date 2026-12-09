// Copyright 2026 T.T.C. SAS
// License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
/**
 * The arrows of the pager of the expense list go from month to month.
 *
 * When one month of the expense date is chosen in the search and the whole list fits on one page, the
 * arrows of the pager have nothing to turn: they show the previous and the next month instead (up to
 * the last twelve months, the ones the search offers). With several pages, or no month chosen, they page
 * as usual.
 */
import { patch } from "@web/core/utils/patch";
import { Pager } from "@web/core/pager/pager";

//: The oldest month the search offers, in months before the current one.
const OLDEST = -11;

function generatorId(unit, offset) {
    return offset ? `${unit}${offset > 0 ? "+" : "-"}${Math.abs(offset)}` : unit;
}

function monthOffset(id) {
    const match = /^month([+-]\d+)?$/.exec(id);
    return match ? parseInt(match[1] || "0", 10) : null;
}

patch(Pager.prototype, {
    /** The search model, the date filter and the offset of the month chosen; null when the arrows page. */
    get expenseScanMonth() {
        const model = this.env.searchModel;
        const props = this.props;
        if (!model || model.resModel !== "hr.expense" || props.limit <= 1 || props.offset !== 0 || props.total > props.limit) {
            return null;
        }
        const item = Object.values(model.searchItems || {}).find(
            (candidate) => candidate.type === "dateFilter" && candidate.fieldName === "date"
        );
        if (!item) {
            return null;
        }
        const months = model._getSelectedGeneratorIds(item.id).filter((id) => id.startsWith("month"));
        const offset = months.length === 1 ? monthOffset(months[0]) : null;
        return offset === null ? null : { model, item, offset };
    },

    get isSinglePage() {
        return this.expenseScanMonth ? false : super.isSinglePage;
    },

    async navigate(direction) {
        const month = this.expenseScanMonth;
        if (!month) {
            return super.navigate(direction);
        }
        const target = month.offset + direction;
        if (target > 0 || target < OLDEST) {
            return;
        }
        const today = new Date();
        const yearOffset = Math.floor((today.getFullYear() * 12 + today.getMonth() + target) / 12) - today.getFullYear();
        const { model, item } = month;
        model.query = model.query.filter((element) => element.searchItemId !== item.id);
        model.query.push({ searchItemId: item.id, generatorId: generatorId("month", target) });
        model.query.push({ searchItemId: item.id, generatorId: generatorId("year", yearOffset) });
        model._notify();
    },
});
