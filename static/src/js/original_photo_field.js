// Copyright 2026 T.T.C. SAS
// License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0).
/**
 * "Original photo" of a scanned expense: a tap shows the image in Odoo's
 * viewer, instead of the technical form of the attachment.
 */
import { Component, useProps } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { FileModel } from "@web/core/file_viewer/file_model";
import { useFileViewer } from "@web/core/file_viewer/file_viewer_hook";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

export class ExpenseScanFileField extends Component {
    static template = "expense_scan.FileField";
    props = useProps({ ...standardFieldProps });

    setup() {
        this.orm = useService("orm");
        this.fileViewer = useFileViewer();
    }

    get attachmentId() {
        const value = this.props.record.data[this.props.name];
        return Array.isArray(value) ? value[0] : value?.id;
    }

    get label() {
        return _t("View the receipt");
    }

    async onOpen() {
        const [attachment] = await this.orm.read(
            "ir.attachment", [this.attachmentId], ["name", "mimetype", "checksum"]);
        const file = new FileModel();
        Object.assign(file, attachment, { type: "binary" });
        this.fileViewer.open(file);
    }
}

registry.category("fields").add("expense_scan_file", {
    component: ExpenseScanFileField,
    supportedTypes: ["many2one"],
});
