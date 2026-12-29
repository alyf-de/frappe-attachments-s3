app_name = "frappe_s3_attachment"
app_title = "Frappe S3 Attachment"
app_publisher = "ALYF GmbH"
app_description = "Frappe app to make file upload automatically upload and read from S3"
app_email = "hallo@alyf.de"
app_license = "MIT"

app_include_js = "frappe_s3_attachment.bundle.js"
web_include_js = "frappe_s3_attachment.bundle.js"

doctype_js = {"File": "public/js/file.js"}

after_install = "frappe_s3_attachment.install.after_install"
after_migrate = "frappe_s3_attachment.install.after_migrate"
before_uninstall = "frappe_s3_attachment.install.before_uninstall"

extend_doctype_class = {"File": "frappe_s3_attachment.controller.S3File"}

doc_events = {
	"File": {
		"validate": "frappe_s3_attachment.controller.protect_s3_fields",
		"after_insert": "frappe_s3_attachment.controller.file_upload_to_s3",
		"on_trash": "frappe_s3_attachment.controller.delete_from_cloud",
		"on_update": "frappe_s3_attachment.controller.update_privacy_in_cloud",
	}
}

export_python_type_annotations = True
require_type_annotated_api_methods = True
