from frappe_s3_attachment.install import DISK_READING_DOCTYPES, ensure_default_ignored_doctype


def execute():
	# Only the new rows, so a default that an admin removed stays removed.
	ensure_default_ignored_doctype(DISK_READING_DOCTYPES)
