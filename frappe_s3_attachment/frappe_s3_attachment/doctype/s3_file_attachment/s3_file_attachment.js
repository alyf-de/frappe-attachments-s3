// Copyright (c) 2018, Frappe and contributors
// For license information, please see license.txt

frappe.ui.form.on("S3 File Attachment", {
	migrate_existing_files() {
		frappe.confirm(
			__("This uploads local files to S3 and deletes them from this server. Take a backup first."),
			() =>
				frappe.call({
					method: "frappe_s3_attachment.controller.migrate_existing_files",
					freeze: true,
					freeze_message: __("Queuing S3 migration..."),
				})
		);
	},
});
