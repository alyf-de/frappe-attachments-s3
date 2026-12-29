import os
import urllib.parse
from functools import partial
from unittest.mock import MagicMock, patch

import frappe
from botocore.exceptions import ClientError
from frappe.tests import IntegrationTestCase, UnitTestCase
from rq.timeouts import JobTimeoutException

from frappe_s3_attachment import controller

_REAL_FRAPPE_GET_DOC = frappe.get_doc
DEFAULT_MIGRATE_JOB_TIMEOUT = 1500


def _filetype_kind(mime):
	return MagicMock(mime=mime)


def _make_settings(**overrides):
	secret_password = overrides.pop("_secret_password", "test-secret-key")
	merged = {
		"access_key": "test-access-key",
		"endpoint_url": "",
		"region_name": "fsn1",
		"bucket_name": "test-bucket",
		"public_bucket_name": "",
		"folder_name": "",
		"ignored_doctypes": [],
		"signed_url_expiry_time": 300,
		"delete_file_from_cloud": 1,
		"download_mode": "Redirect",
		"public_download_mode": "Redirect",
	}
	merged.update({k: v for k, v in overrides.items() if k != "_secret_password"})
	settings = frappe._dict(merged)

	def get_password(fieldname, raise_exception=False):
		if fieldname == "secret_key":
			return secret_password
		return ""

	settings.get_password = get_password
	return settings


class TestControllerCharacterization(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.settings = _make_settings()
		self.mock_s3_client = MagicMock()
		self.mock_s3_client.meta.endpoint_url = "https://s3.local"
		self.patch_get_doc = patch(
			"frappe_s3_attachment.controller.frappe.get_doc",
			return_value=self.settings,
		)
		self.patch_boto3_client = patch(
			"frappe_s3_attachment.controller.boto3.client",
			return_value=self.mock_s3_client,
		)
		self.patch_hooks = patch(
			"frappe_s3_attachment.controller.frappe.get_hooks",
			return_value={},
		)

		self.patch_get_doc.start()
		self.patch_boto3_client.start()
		self.patch_hooks.start()
		self.addCleanup(self.patch_get_doc.stop)
		self.addCleanup(self.patch_boto3_client.stop)
		self.addCleanup(self.patch_hooks.stop)
		# Upload tests use docs that are not in the database, so drop their commit and rollback cleanup.
		self.addCleanup(frappe.db.after_commit.reset)
		self.addCleanup(frappe.db.after_rollback.reset)

	def test_strip_special_chars_keeps_alphanumeric_dot_dash_underscore(self):
		s3 = controller.S3Operations()
		self.assertEqual(
			s3.strip_special_chars("hello.world-file_v1!@#.pdf"),
			"hello.world-file_v1.pdf",
		)

	def test_key_generator_default_format_no_folder(self):
		s3 = controller.S3Operations()
		key = s3.key_generator("invoice.pdf", "Sales Invoice", "SINV-0001")
		self.assertRegex(
			key,
			r"^\d{4}/\d{2}/\d{2}/Sales Invoice/[0-9a-f]{32}\.pdf$",
		)

	def test_key_generator_with_folder_name_prefix(self):
		self.settings.folder_name = "shop1"
		s3 = controller.S3Operations()
		key = s3.key_generator("invoice.pdf", "Sales Invoice", "SINV-0001")
		self.assertRegex(
			key,
			r"^shop1/\d{4}/\d{2}/\d{2}/Sales Invoice/[0-9a-f]{32}\.pdf$",
		)

	def test_key_generator_keeps_only_clean_lowercase_extension(self):
		s3 = controller.S3Operations()
		key = s3.key_generator("my file.P#NG", "Quotation", "QTN-0001")
		self.assertRegex(
			key,
			r"^\d{4}/\d{2}/\d{2}/Quotation/[0-9a-f]{32}\.png$",
		)

	def test_key_generator_without_extension(self):
		s3 = controller.S3Operations()
		key = s3.key_generator("README", "Quotation", "QTN-0001")
		self.assertRegex(
			key,
			r"^\d{4}/\d{2}/\d{2}/Quotation/[0-9a-f]{32}$",
		)

	def test_upload_private_file_does_not_expose_file_name(self):
		doc = frappe._dict(
			{
				"name": "FILE-TEST-PRIVACY",
				"file_url": "/private/files/Invoice Jane Doe.pdf",
				"attached_to_doctype": "ToDo",
				"attached_to_name": "TODO-0001",
				"file_name": "Invoice Jane Doe.pdf",
				"is_private": 1,
			}
		)
		with (
			patch(
				"frappe_s3_attachment.controller.filetype.guess",
				return_value=_filetype_kind("application/pdf"),
			),
			patch("frappe_s3_attachment.controller.frappe.db.set_value"),
		):
			controller.file_upload_to_s3(doc, "after_insert")

		upload_call = self.mock_s3_client.upload_file.call_args
		key = upload_call.args[2]
		self.assertRegex(key, r"^\d{4}/\d{2}/\d{2}/ToDo/[0-9a-f]{32}\.pdf$")
		self.assertNotIn("Jane", key)
		self.assertNotIn("file_name", upload_call.kwargs["ExtraArgs"]["Metadata"])
		self.assertNotIn("file_name=", doc.file_url)

	def test_key_generator_uses_s3_key_generator_hook(self):
		with patch(
			"frappe_s3_attachment.controller.frappe.get_hooks", return_value={"s3_key_generator": ["x.y.z"]}
		):
			with patch("frappe_s3_attachment.controller.frappe.get_attr") as get_attr:
				get_attr.return_value = lambda **kwargs: "custom/path/foo/"
				s3 = controller.S3Operations()
				key = s3.key_generator("invoice.pdf", "Sales Invoice", "SINV-0001")
		self.assertEqual(key, "custom/path/foo")

	def test_key_generator_hook_bytes_return_decoded(self):
		with patch(
			"frappe_s3_attachment.controller.frappe.get_hooks", return_value={"s3_key_generator": ["x.y.z"]}
		):
			with patch("frappe_s3_attachment.controller.frappe.get_attr") as get_attr:
				get_attr.return_value = lambda **kwargs: b"custom/path/from-bytes/"
				s3 = controller.S3Operations()
				key = s3.key_generator("invoice.pdf", "Sales Invoice", "SINV-0001")
		self.assertEqual(key, "custom/path/from-bytes")

	def test_key_generator_hook_exception_logs_and_falls_back(self):
		with patch(
			"frappe_s3_attachment.controller.frappe.get_hooks", return_value={"s3_key_generator": ["x.y.z"]}
		):
			with patch("frappe_s3_attachment.controller.frappe.get_attr") as get_attr:

				def _boom(**kwargs):
					raise RuntimeError("hook failed")

				get_attr.return_value = _boom
				mock_log = MagicMock()
				with patch(
					"frappe_s3_attachment.controller.frappe.logger", return_value=MagicMock(error=mock_log)
				):
					s3 = controller.S3Operations()
					key = s3.key_generator("invoice.pdf", "Sales Invoice", "SINV-0001")
		self.assertRegex(
			key,
			r"^\d{4}/\d{2}/\d{2}/Sales Invoice/[0-9a-f]{32}\.pdf$",
		)
		mock_log.assert_called_once()
		call_kw = mock_log.call_args.kwargs
		self.assertTrue(call_kw.get("exc_info"))

	def test_key_generator_hook_only_slashes_falls_back(self):
		with patch(
			"frappe_s3_attachment.controller.frappe.get_hooks", return_value={"s3_key_generator": ["x.y.z"]}
		):
			with patch("frappe_s3_attachment.controller.frappe.get_attr") as get_attr:
				get_attr.return_value = lambda **kwargs: "///"
				mock_warn = MagicMock()
				with patch(
					"frappe_s3_attachment.controller.frappe.logger", return_value=MagicMock(warning=mock_warn)
				):
					s3 = controller.S3Operations()
					key = s3.key_generator("invoice.pdf", "Sales Invoice", "SINV-0001")
		self.assertRegex(
			key,
			r"^\d{4}/\d{2}/\d{2}/Sales Invoice/[0-9a-f]{32}\.pdf$",
		)
		mock_warn.assert_called_once()

	def test_key_generator_hook_empty_return_logs_warning_and_falls_back(self):
		with patch(
			"frappe_s3_attachment.controller.frappe.get_hooks", return_value={"s3_key_generator": ["x.y.z"]}
		):
			with patch("frappe_s3_attachment.controller.frappe.get_attr") as get_attr:
				get_attr.return_value = lambda **kwargs: ""
				mock_warn = MagicMock()
				with patch(
					"frappe_s3_attachment.controller.frappe.logger", return_value=MagicMock(warning=mock_warn)
				):
					s3 = controller.S3Operations()
					key = s3.key_generator("invoice.pdf", "Sales Invoice", "SINV-0001")
		self.assertRegex(
			key,
			r"^\d{4}/\d{2}/\d{2}/Sales Invoice/[0-9a-f]{32}\.pdf$",
		)
		mock_warn.assert_called_once()

	def test_is_ignored_doctype_true_for_configured_rows(self):
		self.settings.ignored_doctypes = [
			frappe._dict({"doctype_name": "Sales Invoice"}),
			frappe._dict({"doctype_name": "Data Import"}),
		]
		s3 = controller.S3Operations()
		self.assertTrue(s3.is_ignored_doctype("Sales Invoice"))
		self.assertTrue(s3.is_ignored_doctype("Data Import"))
		self.assertFalse(s3.is_ignored_doctype("Customer"))

	def test_is_ignored_doctype_false_when_child_table_empty(self):
		self.settings.ignored_doctypes = []
		s3 = controller.S3Operations()
		self.assertFalse(s3.is_ignored_doctype("Data Import"))

	def test_run_migrate_existing_files_no_rows_does_not_call_upload(self):
		with patch("frappe_s3_attachment.controller.frappe.get_all", return_value=[]):
			with patch("frappe_s3_attachment.controller.frappe.get_doc") as get_doc_fn:
				with patch("frappe_s3_attachment.controller.file_upload_to_s3") as upload_fn:
					controller.run_migrate_existing_files()
		get_doc_fn.assert_not_called()
		upload_fn.assert_not_called()

	def test_run_migrate_existing_files_skips_when_not_on_disk(self):
		rows = [{"name": "F-1", "file_url": "/files/x.txt"}]
		doc = MagicMock()
		doc.exists_on_disk.return_value = False
		with patch("frappe_s3_attachment.controller.frappe.get_all", return_value=rows):
			with patch("frappe_s3_attachment.controller.frappe.get_doc", return_value=doc) as get_doc_fn:
				with patch("frappe_s3_attachment.controller.file_upload_to_s3") as upload_fn:
					controller.run_migrate_existing_files()
		get_doc_fn.assert_called_once_with("File", "F-1")
		upload_fn.assert_not_called()
		doc.exists_on_disk.assert_called_once_with()

	def test_run_migrate_existing_files_continues_after_failed_upload(self):
		rows = [
			{"name": "F-FAIL", "file_url": "/files/logo.png"},
			{"name": "F-OK", "file_url": "/files/ok.txt"},
		]
		rows.insert(1, {"name": "F-FAIL-2", "file_url": "/files/other.png"})
		docs = {name: MagicMock(name=name) for name in ("F-FAIL", "F-FAIL-2", "F-OK")}
		for name, doc in docs.items():
			doc.name = name

		def upload(doc, _method):
			if doc.name.startswith("F-FAIL"):
				raise ConnectionError("upload rejected")

		with patch("frappe_s3_attachment.controller.frappe.get_all", return_value=rows):
			with patch(
				"frappe_s3_attachment.controller.frappe.get_doc",
				side_effect=lambda _doctype, name: docs[name],
			):
				with patch(
					"frappe_s3_attachment.controller.file_upload_to_s3", side_effect=upload
				) as upload_fn:
					db = MagicMock()
					with patch("frappe_s3_attachment.controller.frappe.db.rollback", db.rollback):
						with patch("frappe_s3_attachment.controller.frappe.db.commit", db.commit):
							with patch("frappe_s3_attachment.controller.frappe.log_error", db.log_error):
								controller.run_migrate_existing_files()

		self.assertEqual(upload_fn.call_count, 3)
		# Each log is committed before the next failure rolls back. Each upload is committed.
		self.assertEqual(
			[call[0] for call in db.method_calls],
			["rollback", "log_error", "commit", "rollback", "log_error", "commit", "commit"],
		)
		self.assertEqual(
			[call.kwargs["reference_name"] for call in db.log_error.call_args_list],
			["F-FAIL", "F-FAIL-2"],
		)

	def test_run_migrate_existing_files_stops_on_job_timeout(self):
		rows = [
			{"name": "F-SLOW", "file_url": "/files/slow.bin"},
			{"name": "F-NEXT", "file_url": "/files/next.txt"},
		]
		doc = MagicMock()
		with patch("frappe_s3_attachment.controller.frappe.get_all", return_value=rows):
			with patch("frappe_s3_attachment.controller.frappe.get_doc", return_value=doc):
				with patch(
					"frappe_s3_attachment.controller.file_upload_to_s3",
					side_effect=JobTimeoutException("timed out"),
				) as upload_fn:
					with self.assertRaises(JobTimeoutException):
						controller.run_migrate_existing_files()

		upload_fn.assert_called_once()

	def test_run_migrate_existing_files_skips_remote_http_urls(self):
		"""``http:`` / ``https:`` rows are skipped by regex before ``get_doc``; local rows upload when on disk."""
		rows = [
			{"name": "F-HTTPS", "file_url": "https://other.example/x.bin"},
			{"name": "F-HTTP", "file_url": "http://legacy.example/x.bin"},
			{"name": "F-LOCAL", "file_url": "/files/y.txt"},
		]
		local_doc = MagicMock()
		local_doc.exists_on_disk.return_value = True
		with patch("frappe_s3_attachment.controller.frappe.get_all", return_value=rows) as get_all_fn:
			with patch(
				"frappe_s3_attachment.controller.frappe.get_doc", return_value=local_doc
			) as get_doc_fn:
				with patch("frappe_s3_attachment.controller.file_upload_to_s3") as upload_fn:
					controller.run_migrate_existing_files()
		get_all_fn.assert_called_once_with(
			"File",
			fields=["name", "file_url"],
			filters=[
				["file_url", "is", "set"],
				["s3_object_key", "is", "not set"],
			],
		)
		get_doc_fn.assert_called_once_with("File", "F-LOCAL")
		upload_fn.assert_called_once_with(local_doc, "migrate_existing_files")

	def test_migrate_existing_files_enqueues_long_job(self):
		job = MagicMock(id="test.localhost::frappe_s3_attachment.migrate_existing_files")
		with patch("frappe_s3_attachment.controller.frappe.db.get_single_value", return_value=None):
			with patch("frappe_s3_attachment.controller.enqueue", return_value=job) as enqueue_fn:
				result = controller.migrate_existing_files()
		enqueue_fn.assert_called_once_with(
			"frappe_s3_attachment.controller.run_migrate_existing_files",
			queue="long",
			timeout=DEFAULT_MIGRATE_JOB_TIMEOUT,
			job_id=controller.MIGRATE_EXISTING_FILES_JOB_ID,
			deduplicate=True,
		)
		self.assertEqual(result, {"job_id": job.id, "queued": True})

	def test_migrate_existing_files_uses_settings_timeout(self):
		job = MagicMock(id="test.localhost::frappe_s3_attachment.migrate_existing_files")
		with patch("frappe_s3_attachment.controller.frappe.db.get_single_value", return_value=3600):
			with patch("frappe_s3_attachment.controller.enqueue", return_value=job) as enqueue_fn:
				controller.migrate_existing_files()
		self.assertEqual(enqueue_fn.call_args.kwargs["timeout"], 3600)

	def test_migrate_existing_files_timeout_defaults_when_falsy(self):
		job = MagicMock(id="test.localhost::frappe_s3_attachment.migrate_existing_files")
		for falsy in (0, None):
			with self.subTest(falsy=falsy):
				with patch("frappe_s3_attachment.controller.frappe.db.get_single_value", return_value=falsy):
					with patch("frappe_s3_attachment.controller.enqueue", return_value=job) as enqueue_fn:
						controller.migrate_existing_files()
				self.assertEqual(enqueue_fn.call_args.kwargs["timeout"], DEFAULT_MIGRATE_JOB_TIMEOUT)

	def test_migrate_existing_files_skips_when_job_already_enqueued(self):
		namespaced_job_id = "test.localhost::frappe_s3_attachment.migrate_existing_files"
		with patch("frappe_s3_attachment.controller.frappe.db.get_single_value", return_value=None):
			with patch("frappe_s3_attachment.controller.create_job_id", return_value=namespaced_job_id):
				with patch("frappe_s3_attachment.controller.enqueue", return_value=None) as enqueue_fn:
					result = controller.migrate_existing_files()
		enqueue_fn.assert_called_once()
		self.assertEqual(result, {"job_id": namespaced_job_id, "queued": False})

	def test_enqueue_move_file_rejects_second_job_for_same_file(self):
		with patch("frappe_s3_attachment.controller.enqueue", return_value=None) as enqueue_fn:
			with self.assertRaises(frappe.ValidationError):
				controller.enqueue_move_file("F-1", to_s3=True)
		enqueue_fn.assert_called_once()
		self.assertEqual(enqueue_fn.call_args.kwargs["job_id"], "frappe_s3_attachment.move_file::F-1")
		self.assertTrue(enqueue_fn.call_args.kwargs["deduplicate"])

	def test_upload_public_sets_acl_public_read(self):
		with patch(
			"frappe_s3_attachment.controller.filetype.guess",
			return_value=_filetype_kind("application/pdf"),
		):
			s3 = controller.S3Operations()
			s3.upload_files_to_s3_with_key(
				"/tmp/invoice.pdf",
				"invoice.pdf",
				0,
				"Sales Invoice",
				"SINV-0001",
			)

		call = self.mock_s3_client.upload_file.call_args
		self.assertEqual(call.args[1], "test-bucket")
		self.assertEqual(call.kwargs["ExtraArgs"]["ACL"], "public-read")

	def test_upload_public_uses_public_bucket_without_acl(self):
		self.settings.public_bucket_name = "public-bucket"
		with patch(
			"frappe_s3_attachment.controller.filetype.guess",
			return_value=_filetype_kind("image/png"),
		):
			s3 = controller.S3Operations()
			s3.upload_files_to_s3_with_key(
				"/tmp/logo.png", "logo.png", 0, "Navbar Settings", "Navbar Settings"
			)

		call = self.mock_s3_client.upload_file.call_args
		self.assertEqual(call.args[1], "public-bucket")
		self.assertNotIn("ACL", call.kwargs["ExtraArgs"])

	def test_upload_private_ignores_public_bucket(self):
		self.settings.public_bucket_name = "public-bucket"
		with patch(
			"frappe_s3_attachment.controller.filetype.guess",
			return_value=_filetype_kind("application/pdf"),
		):
			s3 = controller.S3Operations()
			s3.upload_files_to_s3_with_key("/tmp/private.pdf", "private.pdf", 1, "File", "FILE-0001")

		call = self.mock_s3_client.upload_file.call_args
		self.assertEqual(call.args[1], "test-bucket")

	def test_upload_private_no_acl_kwarg(self):
		with patch(
			"frappe_s3_attachment.controller.filetype.guess",
			return_value=_filetype_kind("application/pdf"),
		):
			s3 = controller.S3Operations()
			s3.upload_files_to_s3_with_key(
				"/tmp/private.pdf",
				"private.pdf",
				1,
				"File",
				"FILE-0001",
			)

		call = self.mock_s3_client.upload_file.call_args
		self.assertNotIn("ACL", call.kwargs["ExtraArgs"])

	def test_upload_uses_filetype_for_mime_type(self):
		with patch(
			"frappe_s3_attachment.controller.filetype.guess",
			return_value=_filetype_kind("application/json"),
		) as mock_filetype_guess:
			s3 = controller.S3Operations()
			s3.upload_files_to_s3_with_key(
				"/tmp/test.json",
				"test.json",
				1,
				"File",
				"FILE-0001",
			)

		mock_filetype_guess.assert_called_once_with("/tmp/test.json")
		call = self.mock_s3_client.upload_file.call_args
		self.assertEqual(call.kwargs["ExtraArgs"]["ContentType"], "application/json")

	def test_upload_falls_back_to_filename_mime_when_filetype_unknown(self):
		with patch("frappe_s3_attachment.controller.filetype.guess", return_value=None):
			s3 = controller.S3Operations()
			s3.upload_files_to_s3_with_key(
				"/tmp/test.csv",
				"test.csv",
				1,
				"File",
				"FILE-0001",
			)

		call = self.mock_s3_client.upload_file.call_args
		self.assertEqual(call.kwargs["ExtraArgs"]["ContentType"], "text/csv")

	def test_delete_file_from_cloud_defaults_to_enabled(self):
		meta = frappe.get_meta("S3 File Attachment")
		self.assertEqual(meta.get_field("delete_file_from_cloud").default, "1")

	def test_delete_from_s3_no_op_when_flag_disabled(self):
		self.settings.delete_file_from_cloud = 0
		s3 = controller.S3Operations()
		s3.delete_from_s3("key-1", "test-bucket")
		self.mock_s3_client.delete_object.assert_not_called()

	def test_delete_from_s3_calls_delete_object_when_flag_enabled(self):
		self.settings.delete_file_from_cloud = 1
		s3 = controller.S3Operations()
		s3.delete_from_s3("key-1", "test-bucket")
		self.mock_s3_client.delete_object.assert_called_once_with(Bucket="test-bucket", Key="key-1")

	def test_file_upload_to_s3_skips_upload_when_parent_doctype_is_ignored(self):
		for ignored_dt in ("Data Import", "Sales Invoice"):
			with self.subTest(ignored_doctype=ignored_dt):
				doc = frappe._dict(
					{
						"name": f"FILE-IGNORE-{ignored_dt}",
						"file_url": "/private/files/my.pdf",
						"attached_to_doctype": ignored_dt,
						"attached_to_name": "REF-1",
						"file_name": "my.pdf",
						"is_private": 1,
					}
				)
				mock_s3_ops = MagicMock()
				mock_s3_ops.is_ignored_doctype.side_effect = lambda dt: dt == ignored_dt
				mock_s3_class = MagicMock(return_value=mock_s3_ops)
				with patch("frappe_s3_attachment.controller.S3Operations", mock_s3_class):
					controller.file_upload_to_s3(doc, "after_insert")

				mock_s3_ops.upload_files_to_s3_with_key.assert_not_called()
				self.assertEqual(doc.file_url, "/private/files/my.pdf")

	def test_file_upload_to_s3_encodes_private_url(self):
		doc = frappe._dict(
			{
				"name": "FILE-TEST-ENCODE",
				"file_url": "/private/files/a&b #1?+.pdf",
				"attached_to_doctype": None,
				"attached_to_name": None,
				"file_name": "a&b #1?+.pdf",
				"is_private": 1,
			}
		)
		key = "2026/05/08/Sales Invoice/AAAAAAAA_ab_1.pdf"
		mock_s3_ops = MagicMock()
		mock_s3_ops.is_ignored_doctype.return_value = False
		mock_s3_ops.upload_files_to_s3_with_key.return_value = key
		# The real URL builder, because this test checks its encoding.
		mock_s3_ops.get_file_url = partial(controller.S3Operations.get_file_url, mock_s3_ops)
		with (
			patch("frappe_s3_attachment.controller.S3Operations", return_value=mock_s3_ops),
			patch("frappe_s3_attachment.controller.frappe.db.set_value"),
		):
			controller.file_upload_to_s3(doc, "after_insert")

		parsed_url = urllib.parse.urlparse(doc.file_url)
		self.assertEqual(parsed_url.path, "/api/method/frappe_s3_attachment.controller.generate_file")
		self.assertEqual(urllib.parse.parse_qs(parsed_url.query), {"key": [key]})

	def test_delete_from_cloud_uses_s3_object_key(self):
		self.settings.delete_file_from_cloud = 1
		doc = frappe._dict(
			{
				"s3_object_key": "shop/path/logo.png",
				"file_url": "https://s3.local/test-bucket/shop/path/logo.png",
				"content_hash": "real-sha-256",
			}
		)
		controller.delete_from_cloud(doc, "on_trash")
		frappe.db.after_commit.run()
		self.mock_s3_client.delete_object.assert_called_once_with(
			Bucket="test-bucket", Key="shop/path/logo.png"
		)

	def test_delete_from_cloud_uses_bucket_from_file_url(self):
		self.settings.delete_file_from_cloud = 1
		self.settings.public_bucket_name = "public-bucket"
		cases = (
			("https://s3.local/public-bucket/2026/logo.png", "public-bucket"),
			("https://s3.local/test-bucket/2026/logo.png", "test-bucket"),
			("/api/method/frappe_s3_attachment.controller.generate_file?key=2026/logo.png", "test-bucket"),
			(
				"/api/method/frappe_s3_attachment.controller.download_public_file?bucket=old-bucket&key=2026%2Flogo.png",
				"old-bucket",
			),
		)
		for file_url, bucket in cases:
			with self.subTest(file_url=file_url):
				self.mock_s3_client.reset_mock()
				doc = frappe._dict({"s3_object_key": "2026/logo.png", "file_url": file_url})
				controller.delete_from_cloud(doc, "on_trash")
				frappe.db.after_commit.run()
				self.mock_s3_client.delete_object.assert_called_once_with(Bucket=bucket, Key="2026/logo.png")

	def test_delete_from_cloud_keeps_bucket_after_public_bucket_setting_changes(self):
		self.settings.delete_file_from_cloud = 1
		file_url = "https://s3.local/old-public-bucket/2026/logo.png"
		for public_bucket_name in ("", "new-public-bucket"):
			with self.subTest(public_bucket_name=public_bucket_name):
				self.settings.public_bucket_name = public_bucket_name
				self.mock_s3_client.reset_mock()
				doc = frappe._dict({"s3_object_key": "2026/logo.png", "file_url": file_url})
				controller.delete_from_cloud(doc, "on_trash")
				frappe.db.after_commit.run()
				self.mock_s3_client.delete_object.assert_called_once_with(
					Bucket="old-public-bucket", Key="2026/logo.png"
				)

	def test_delete_from_cloud_uses_main_bucket_for_foreign_endpoint(self):
		self.settings.delete_file_from_cloud = 1
		doc = frappe._dict(
			{"s3_object_key": "2026/logo.png", "file_url": "https://other.example/other-bucket/2026/logo.png"}
		)
		controller.delete_from_cloud(doc, "on_trash")
		frappe.db.after_commit.run()
		self.mock_s3_client.delete_object.assert_called_once_with(Bucket="test-bucket", Key="2026/logo.png")

	def test_delete_from_cloud_skips_when_no_s3_object_key(self):
		doc = frappe._dict({"s3_object_key": None, "content_hash": "real-sha-256"})
		mock_s3_class = MagicMock()
		with patch("frappe_s3_attachment.controller.S3Operations", mock_s3_class):
			controller.delete_from_cloud(doc, "on_trash")
		mock_s3_class.assert_not_called()

	def test_generate_file_lookup_uses_s3_object_key(self):
		"""generate_file must resolve the File row by s3_object_key, not content_hash."""
		settings = _make_settings()

		def selective_get_doc(*args, **kwargs):
			if args and args[0] == "S3 File Attachment":
				return settings
			return MagicMock(check_permission=MagicMock(), file_name="x.pdf")

		with patch("frappe_s3_attachment.controller.frappe.get_all") as get_all:
			get_all.return_value = [
				frappe._dict(name="FILE-LOOKUP-1", file_name="x.pdf", s3_object_key="some/s3/key")
			]
			with (
				patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=selective_get_doc),
				patch("frappe_s3_attachment.controller.make_access_log"),
			):
				frappe.local.response = frappe._dict()
				self.mock_s3_client.generate_presigned_url.return_value = "https://signed.example/x"
				controller.generate_file(key="some/s3/key", file_name="x.pdf")

		filters = get_all.call_args.kwargs["filters"]
		self.assertEqual(filters, {"s3_object_key": "some/s3/key", "is_private": 1})

	def test_s3_file_regex_match_accepts_public_and_private_urls(self):
		self.assertTrue(controller._s3_file_regex_match("https://fsn1.your-objectstorage.com/bucket/key"))
		self.assertTrue(controller._s3_file_regex_match("http://127.0.0.1:9000/bucket/key"))
		self.assertTrue(
			controller._s3_file_regex_match(
				"/api/method/frappe_s3_attachment.controller.generate_file?key=abc&file_name=test.pdf"
			)
		)
		self.assertIsNone(controller._s3_file_regex_match("/files/plain-local-file.pdf"))

	def _s3_file(self, file_url):
		return controller.S3File(
			{"doctype": "File", "file_name": "a.txt", "file_url": file_url, "s3_object_key": "2026/a.txt"}
		)

	def test_get_content_of_private_file_reads_main_bucket(self):
		self.mock_s3_client.get_object.return_value = {
			"Body": MagicMock(read=MagicMock(return_value=b"hello"))
		}
		file_doc = self._s3_file(
			"/api/method/frappe_s3_attachment.controller.generate_file?key=2026%2Fa.txt&file_name=a.txt"
		)

		self.assertEqual(file_doc.get_content(), "hello")
		self.mock_s3_client.get_object.assert_called_once_with(Bucket="test-bucket", Key="2026/a.txt")

	def test_get_content_of_public_file_reads_bucket_from_url(self):
		self.settings.public_bucket_name = "public-bucket"
		self.mock_s3_client.get_object.return_value = {
			"Body": MagicMock(read=MagicMock(return_value=b"hello"))
		}
		file_doc = self._s3_file("https://s3.local/public-bucket/2026/a.txt")

		self.assertEqual(file_doc.get_content(), "hello")
		self.mock_s3_client.get_object.assert_called_once_with(Bucket="public-bucket", Key="2026/a.txt")

	def test_get_content_keeps_binary_content_as_bytes(self):
		self.mock_s3_client.get_object.return_value = {
			"Body": MagicMock(read=MagicMock(return_value=b"\x89PNG\r\n\x1a\n\x00\xff"))
		}
		file_doc = self._s3_file("https://s3.local/test-bucket/2026/a.txt")

		self.assertEqual(file_doc.get_content(), b"\x89PNG\r\n\x1a\n\x00\xff")

	def test_get_content_without_encodings_keeps_text_as_bytes(self):
		self.mock_s3_client.get_object.return_value = {
			"Body": MagicMock(read=MagicMock(return_value=b"hello"))
		}
		file_doc = self._s3_file("https://s3.local/test-bucket/2026/a.txt")

		self.assertEqual(file_doc.get_content(encodings=()), b"hello")

	def test_get_content_uses_given_encodings(self):
		self.mock_s3_client.get_object.return_value = {
			"Body": MagicMock(read=MagicMock(return_value=b"\xef\xbb\xbfhello"))
		}
		file_doc = self._s3_file("https://s3.local/test-bucket/2026/a.txt")

		self.assertEqual(file_doc.get_content(encodings=["utf-8-sig"]), "hello")

	def test_get_content_tries_next_encoding_after_failure(self):
		self.mock_s3_client.get_object.return_value = {
			"Body": MagicMock(read=MagicMock(return_value="café".encode("cp1252")))
		}
		file_doc = self._s3_file("https://s3.local/test-bucket/2026/a.txt")

		self.assertEqual(file_doc.get_content(encodings=["utf-8", "cp1252"]), "café")

	def test_get_content_removes_bom_by_default(self):
		self.mock_s3_client.get_object.return_value = {
			"Body": MagicMock(read=MagicMock(return_value=b"\xef\xbb\xbfhello"))
		}
		file_doc = self._s3_file("https://s3.local/test-bucket/2026/a.txt")

		self.assertEqual(file_doc.get_content(), "hello")

	def test_get_content_of_local_file_uses_core(self):
		file_doc = controller.S3File({"doctype": "File", "file_name": "a.txt", "content": "local"})

		self.assertEqual(file_doc.get_content(), "local")
		self.mock_s3_client.get_object.assert_not_called()

	def test_get_content_of_local_file_passes_encodings_to_core(self):
		file_name = f"get-content-{frappe.generate_hash(length=8)}.txt"
		file_path = frappe.get_site_path("private", "files", file_name)
		with open(file_path, "wb") as f:
			f.write(b"local")
		self.addCleanup(os.remove, file_path)
		file_doc = controller.S3File(
			{
				"doctype": "File",
				"file_name": file_name,
				"file_url": f"/private/files/{file_name}",
				"is_private": 1,
			}
		)

		self.assertEqual(file_doc.get_content(encodings=()), b"local")
		self.mock_s3_client.get_object.assert_not_called()


class TestEndpointUrl(UnitTestCase):
	def setUp(self):
		super().setUp()
		self.settings = _make_settings()
		self.mock_s3_client = MagicMock()
		self.mock_s3_client.meta.endpoint_url = "https://s3.local"
		self.patch_get_doc = patch(
			"frappe_s3_attachment.controller.frappe.get_doc",
			return_value=self.settings,
		)
		self.patch_boto3_client = patch(
			"frappe_s3_attachment.controller.boto3.client",
			return_value=self.mock_s3_client,
		)
		self.patch_get_doc.start()
		self.patch_boto3_client.start()
		self.addCleanup(self.patch_get_doc.stop)
		self.addCleanup(self.patch_boto3_client.stop)

	def test_endpoint_url_threaded_when_set(self):
		self.settings.endpoint_url = "https://fsn1.your-objectstorage.com"

		controller.S3Operations().S3_CLIENT

		_, kwargs = controller.boto3.client.call_args
		self.assertEqual(kwargs.get("endpoint_url"), "https://fsn1.your-objectstorage.com")
		self.assertEqual(kwargs["config"].s3.get("addressing_style"), "path")

	def test_endpoint_url_omitted_when_blank(self):
		self.settings.endpoint_url = ""

		controller.S3Operations().S3_CLIENT

		_, kwargs = controller.boto3.client.call_args
		self.assertNotIn("endpoint_url", kwargs)
		self.assertEqual(kwargs["config"].s3, None)


class TestCredentials(UnitTestCase):
	def setUp(self):
		super().setUp()
		self.patch_boto3_client = patch("frappe_s3_attachment.controller.boto3.client")
		self.patch_boto3_client.start()
		self.addCleanup(self.patch_boto3_client.stop)

	def _make_client(self, settings):
		with patch("frappe_s3_attachment.controller.frappe.get_doc", return_value=settings):
			return controller.S3Operations().S3_CLIENT

	def test_keys_from_settings(self):
		self._make_client(_make_settings())

		_, kwargs = controller.boto3.client.call_args
		self.assertEqual(kwargs["aws_access_key_id"], "test-access-key")
		self.assertEqual(kwargs["aws_secret_access_key"], "test-secret-key")

	def test_missing_keys_do_not_use_default_credentials(self):
		settings = _make_settings(access_key="", _secret_password="")

		with patch.dict(frappe.local.conf, {"s3_use_default_credentials": 0}):
			with self.assertRaises(frappe.ValidationError):
				self._make_client(settings)
		controller.boto3.client.assert_not_called()

	def test_missing_keys_use_default_credentials_if_site_config_opts_in(self):
		settings = _make_settings(access_key="", _secret_password="")

		with patch.dict(frappe.local.conf, {"s3_use_default_credentials": 1}):
			self._make_client(settings)

		_, kwargs = controller.boto3.client.call_args
		self.assertNotIn("aws_access_key_id", kwargs)
		self.assertNotIn("aws_secret_access_key", kwargs)

	def test_missing_keys_keep_ignored_attachments_local(self):
		settings = _make_settings(
			access_key="",
			_secret_password="",
			ignored_doctypes=[frappe._dict({"doctype_name": "Data Import"})],
		)
		doc = frappe._dict(
			{
				"file_url": "/private/files/import.csv",
				"attached_to_doctype": "Data Import",
				"attached_to_name": "DI-1",
				"file_name": "import.csv",
				"is_private": 1,
			}
		)

		with (
			patch.dict(frappe.local.conf, {"s3_use_default_credentials": 0}),
			patch("frappe_s3_attachment.controller.frappe.get_doc", return_value=settings),
		):
			controller.file_upload_to_s3(doc, "after_insert")

		self.assertEqual(doc.file_url, "/private/files/import.csv")
		controller.boto3.client.assert_not_called()


class TestNonAsciiFilenames(UnitTestCase):
	def setUp(self):
		super().setUp()
		self.settings = _make_settings()
		self.mock_s3_client = MagicMock()
		self.mock_s3_client.meta.endpoint_url = "https://s3.local"
		self.patch_get_doc = patch(
			"frappe_s3_attachment.controller.frappe.get_doc",
			return_value=self.settings,
		)
		self.patch_boto3_client = patch(
			"frappe_s3_attachment.controller.boto3.client",
			return_value=self.mock_s3_client,
		)
		self.patch_hooks = patch(
			"frappe_s3_attachment.controller.frappe.get_hooks",
			return_value={},
		)
		self.patch_get_doc.start()
		self.patch_boto3_client.start()
		self.patch_hooks.start()
		self.addCleanup(self.patch_get_doc.stop)
		self.addCleanup(self.patch_boto3_client.stop)
		self.addCleanup(self.patch_hooks.stop)

	def test_non_ascii_file_name_gives_ascii_key(self):
		s3 = controller.S3Operations()
		key = s3.key_generator("Pflanzenrückgabe.pdf", "Sales Invoice", "SINV-0001")
		self.assertRegex(key, r"^\d{4}/\d{2}/\d{2}/Sales Invoice/[0-9a-f]{32}\.pdf$")

	def test_content_disposition_rfc5987(self):
		self.mock_s3_client.generate_presigned_url.return_value = "https://signed.example/presigned"
		s3 = controller.S3Operations()
		s3.get_url("2026/05/06/Sales Invoice/AB12CD34_Pflanzenrückgabe.pdf", "Pflanzenrückgabe.pdf")

		params = self.mock_s3_client.generate_presigned_url.call_args.kwargs["Params"]
		disposition = params["ResponseContentDisposition"]
		self.assertRegex(
			disposition,
			r"^inline; filename\*=UTF-8''.+$",
		)
		encoded = disposition.split("''", 1)[1]
		self.assertEqual(urllib.parse.unquote(encoded), "Pflanzenrückgabe.pdf")

	def test_content_disposition_forces_download_for_unsafe_extensions(self):
		self.mock_s3_client.generate_presigned_url.return_value = "https://signed.example/presigned"
		s3 = controller.S3Operations()
		s3.get_url("2026/05/06/File/AB12CD34_logo.SVG", "logo.SVG")

		params = self.mock_s3_client.generate_presigned_url.call_args.kwargs["Params"]
		self.assertTrue(params["ResponseContentDisposition"].startswith("attachment; "))


_PERM_TEST_USER = "s3_attach_perm_test@test.local"


class TestGenerateFilePermissions(IntegrationTestCase):
	"""Gate generate_file behind File read permission (s3_object_key → File row)."""

	def setUp(self):
		super().setUp()
		self.settings = _make_settings()
		self.mock_s3_client = MagicMock()
		self.mock_s3_client.meta.endpoint_url = "https://s3.local"
		self.mock_s3_client.generate_presigned_url.return_value = "https://signed.example/presigned"
		self.patch_boto3_client = patch(
			"frappe_s3_attachment.controller.boto3.client",
			return_value=self.mock_s3_client,
		)
		self.patch_boto3_client.start()
		self.addCleanup(self.patch_boto3_client.stop)
		# Inserting File runs after_insert hook → file_upload_to_s3 / real S3 settings; not under test here.
		self.patch_skip_upload_hook = patch("frappe_s3_attachment.controller.file_upload_to_s3")
		self.patch_skip_upload_hook.start()
		self.addCleanup(self.patch_skip_upload_hook.stop)

	def _selective_get_doc(self, *args, **kwargs):
		if args and args[0] == "S3 File Attachment":
			return self.settings
		return _REAL_FRAPPE_GET_DOC(*args, **kwargs)

	def _ensure_perm_test_user(self):
		if not frappe.db.exists("User", _PERM_TEST_USER):
			u = frappe.new_doc("User")
			u.email = _PERM_TEST_USER
			u.first_name = "S3 Perm"
			u.send_welcome_email = 0
			u.insert()
			u.add_roles("Desk User")

	def test_generate_file_denies_unauthorized_user(self):
		frappe.set_user("Administrator")
		f = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "secret.txt",
				"content": "x",
				"is_private": 1,
			}
		).insert()
		frappe.db.set_value("File", f.name, "s3_object_key", "deny-key-perm-test")
		self._ensure_perm_test_user()
		frappe.set_user(_PERM_TEST_USER)
		frappe.flags.error_message = None
		frappe.local.message_log = []
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			with self.assertRaises(frappe.PermissionError):
				controller.generate_file(key="deny-key-perm-test", file_name="secret.txt")

		# The response must not name the File, or it differs from the response for an unknown key.
		self.assertIsNone(frappe.flags.error_message)
		self.assertEqual(frappe.local.message_log, [])

	def test_generate_file_redirects_when_authorized(self):
		self._ensure_perm_test_user()
		frappe.set_user("Administrator")
		f = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "mine.txt",
				"content": "y",
				"is_private": 1,
			}
		).insert()
		frappe.db.set_value("File", f.name, {"s3_object_key": "ok-key-perm-test", "owner": _PERM_TEST_USER})

		frappe.set_user(_PERM_TEST_USER)
		frappe.local.response = frappe._dict()
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			controller.generate_file(key="ok-key-perm-test", file_name="mine.txt")

		self.assertEqual(frappe.local.response["type"], "redirect")
		self.assertEqual(frappe.local.response["location"], "https://signed.example/presigned")

	def test_generate_file_disposition_ignores_requested_file_name(self):
		frappe.set_user("Administrator")
		f = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "logo.svg",
				"content": "<svg/>",
				"is_private": 1,
			}
		).insert()
		frappe.db.set_value("File", f.name, "s3_object_key", "svg-key-perm-test")

		frappe.local.response = frappe._dict()
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			controller.generate_file(key="svg-key-perm-test", file_name="preview.pdf")

		params = self.mock_s3_client.generate_presigned_url.call_args.kwargs["Params"]
		self.assertEqual(params["ResponseContentDisposition"], "attachment; filename*=UTF-8''logo.svg")

	def test_generate_file_logs_access(self):
		frappe.set_user("Administrator")
		f = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "report.txt",
				"content": "z",
				"is_private": 1,
			}
		).insert()
		frappe.db.set_value("File", f.name, "s3_object_key", "log-key-perm-test")

		frappe.local.response = frappe._dict()
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			controller.generate_file(key="log-key-perm-test")

		self.assertTrue(
			frappe.db.exists(
				"Access Log",
				{
					"user": "Administrator",
					"export_from": "File",
					"reference_document": f.name,
					"file_type": "txt",
				},
			)
		)

	def test_generate_file_missing_key_raises_permission_error(self):
		"""An unknown key must look the same as a denied key, so callers cannot probe which keys exist."""
		frappe.set_user("Administrator")
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			with self.assertRaises(frappe.PermissionError):
				controller.generate_file(key="no-such-file-row-key-zzz")

	def test_generate_file_allows_user_who_can_read_a_copy(self):
		"""Read access on any private File with the key is enough, like core for private files."""
		self._ensure_perm_test_user()
		frappe.set_user("Administrator")
		file_url = _insert_private_s3_file("copy-key-perm-test", "original.txt")
		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "copy.txt", "file_url": file_url, "is_private": 1}
		).insert()
		frappe.db.set_value("File", copy.name, "owner", _PERM_TEST_USER)

		frappe.set_user(_PERM_TEST_USER)
		frappe.local.response = frappe._dict()
		with (
			patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc),
			patch("frappe_s3_attachment.controller.make_access_log") as make_access_log,
		):
			controller.generate_file(key="copy-key-perm-test")

		self.assertEqual(frappe.local.response["type"], "redirect")
		make_access_log.assert_called_once_with(doctype="File", document=copy.name, file_type="txt")

	def test_generate_file_disposition_ignores_file_name_of_copy(self):
		"""A user can name a copy of an SVG "preview.txt". The SVG must still not render inline."""
		self._ensure_perm_test_user()
		frappe.set_user("Administrator")
		file_url = _insert_private_s3_file("svg-copy-key-perm-test", "active.svg")
		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "preview.txt", "file_url": file_url, "is_private": 1}
		).insert()
		frappe.db.set_value("File", copy.name, "owner", _PERM_TEST_USER)

		frappe.set_user(_PERM_TEST_USER)
		frappe.local.response = frappe._dict()
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			controller.generate_file(key="svg-copy-key-perm-test")

		params = self.mock_s3_client.generate_presigned_url.call_args.kwargs["Params"]
		self.assertEqual(params["ResponseContentDisposition"], "attachment; filename*=UTF-8''active.svg")

	def test_generate_file_ignores_file_whose_key_differs_in_case(self):
		"""MariaDB compares case-insensitively, but S3 keys are case-sensitive."""
		self._ensure_perm_test_user()
		frappe.set_user("Administrator")
		_insert_private_s3_file("case-key-perm-test/SECRET.txt", "SECRET.txt")
		_insert_private_s3_file("case-key-perm-test/secret.txt", "secret.txt")
		# Not by key or name: those filters match both rows.
		readable_name = frappe.get_last_doc("File").name
		frappe.db.set_value("File", readable_name, "owner", _PERM_TEST_USER)

		frappe.set_user(_PERM_TEST_USER)
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			with self.assertRaises(frappe.PermissionError):
				controller.generate_file(key="case-key-perm-test/SECRET.txt")

	def test_generate_file_ignores_public_file_with_same_key(self):
		"""generate_file serves the main bucket. A public File can have the same key in the public bucket."""
		self._ensure_perm_test_user()
		frappe.set_user("Administrator")
		secret = frappe.get_doc(
			{"doctype": "File", "file_name": "victim.txt", "content": "victim-content", "is_private": 1}
		).insert()
		frappe.db.set_value("File", secret.name, "s3_object_key", "public-key-perm-test")
		public = frappe.get_doc(
			{"doctype": "File", "file_name": "public.txt", "content": "public-content", "is_private": 0}
		).insert()
		frappe.db.set_value(
			"File", public.name, {"s3_object_key": "public-key-perm-test", "owner": _PERM_TEST_USER}
		)

		frappe.set_user(_PERM_TEST_USER)
		with patch("frappe_s3_attachment.controller.frappe.get_doc", side_effect=self._selective_get_doc):
			with self.assertRaises(frappe.PermissionError):
				controller.generate_file(key="public-key-perm-test")


def _insert_private_s3_file(key, file_name):
	"""Insert a File the way the upload leaves it: with an encoded URL and the key, set without hooks."""
	file_url = "/api/method/frappe_s3_attachment.controller.generate_file?" + urllib.parse.urlencode(
		{"key": key, "file_name": file_name}
	)
	original = frappe.get_doc(
		{"doctype": "File", "file_name": file_name, "file_url": file_url, "is_private": 1}
	).insert()
	frappe.db.set_value("File", original.name, {"file_url": file_url, "s3_object_key": key, "is_private": 1})
	return file_url


def _ensure_perm_test_user():
	if not frappe.db.exists("User", _PERM_TEST_USER):
		user = frappe.get_doc(
			{"doctype": "User", "email": _PERM_TEST_USER, "first_name": "S3 Perm", "send_welcome_email": 0}
		).insert()
		user.add_roles("Desk User")


class TestProtectS3Fields(IntegrationTestCase):
	"""Users cannot point a File at another S3 object. Inserts without a local file do not upload."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")

	def test_insert_drops_s3_object_key(self):
		file_doc = frappe.get_doc(
			{"doctype": "File", "file_url": "https://example.com/remote.png", "s3_object_key": "other/key"}
		).insert()

		self.assertFalse(frappe.db.get_value("File", file_doc.name, "s3_object_key"))

	def test_insert_with_unknown_s3_url_drops_s3_object_key(self):
		file_url = "/api/method/frappe_s3_attachment.controller.generate_file?key=copy/a.txt&file_name=a.txt"
		file_doc = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "a.txt",
				"file_url": file_url,
				"is_private": 1,
				"s3_object_key": "copy/a.txt",
			}
		).insert()

		self.assertEqual(frappe.db.get_value("File", file_doc.name, "file_url"), file_url)
		self.assertFalse(frappe.db.get_value("File", file_doc.name, "s3_object_key"))

	def test_insert_copy_gets_key_of_original(self):
		# Core copies attachments with only file_url, e.g. for Communication emails, and unquotes it on insert.
		file_url = _insert_private_s3_file("R&D/2026/b+c.txt", "my b & c.txt")
		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "my b & c.txt", "file_url": file_url, "is_private": 1}
		).insert()
		copy = frappe.get_doc("File", copy.name)
		self.assertIsInstance(copy, controller.S3File)  # extend_doctype_class hook is active
		self.assertEqual(copy.file_url, file_url)
		self.assertEqual(copy.is_private, 1)
		self.assertEqual(copy.s3_object_key, "R&D/2026/b+c.txt")

		with patch("frappe_s3_attachment.controller.S3Operations") as s3_operations:
			s3 = s3_operations.return_value
			s3.get_bucket_of_file.return_value = "test-bucket"
			s3.S3_CLIENT.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=b"hello"))}
			self.assertEqual(copy.get_content(), "hello")

		s3.S3_CLIENT.get_object.assert_called_once_with(Bucket="test-bucket", Key="R&D/2026/b+c.txt")

	def test_insert_copy_of_proxied_public_file_gets_key_of_original(self):
		key = "R&D/2026/b+c.png"
		file_url = (
			"/api/method/frappe_s3_attachment.controller.download_public_file?"
			+ urllib.parse.urlencode({"bucket": "public-bucket", "key": key})
		)
		original = frappe.get_doc({"doctype": "File", "file_name": "b.png", "file_url": file_url}).insert()
		frappe.db.set_value("File", original.name, {"file_url": file_url, "s3_object_key": key})

		copy = frappe.get_doc({"doctype": "File", "file_name": "b.png", "file_url": file_url}).insert()

		copy.reload()
		self.assertEqual(copy.file_url, file_url)
		self.assertEqual(copy.is_private, 0)
		self.assertEqual(copy.s3_object_key, key)

	def test_insert_copy_ignores_file_whose_url_differs_in_case(self):
		"""MariaDB compares file_url case-insensitively, but S3 keys are case-sensitive."""
		file_url = _insert_private_s3_file("case-copy/secret.txt", "secret.txt")
		_insert_private_s3_file("case-copy/SECRET.txt", "secret.txt")

		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "secret.txt", "file_url": file_url, "is_private": 1}
		).insert()

		self.assertEqual(copy.s3_object_key, "case-copy/secret.txt")

	def test_insert_copy_of_private_s3_file_checks_access_to_original(self):
		file_url = _insert_private_s3_file("copy/2026/secret.txt", "secret.txt")
		_ensure_perm_test_user()

		frappe.set_user(_PERM_TEST_USER)
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc(
				{"doctype": "File", "file_name": "secret.txt", "file_url": file_url, "is_private": 1}
			).insert()

	def test_insert_folder(self):
		folder = frappe.get_doc(
			{"doctype": "File", "file_name": "S3 Test Folder", "is_folder": 1, "folder": "Home"}
		).insert()

		self.assertTrue(frappe.db.exists("File", folder.name))

	def test_save_rejects_changed_s3_object_key(self):
		file_doc = frappe.get_doc({"doctype": "File", "file_url": "https://example.com/key.png"}).insert()
		file_doc.s3_object_key = "other/key"

		with self.assertRaises(frappe.PermissionError):
			file_doc.save()

	def test_save_rejects_changed_file_url_of_s3_file(self):
		file_doc = frappe.get_doc(
			{"doctype": "File", "file_url": "https://s3.example/bucket/key.png"}
		).insert()
		frappe.db.set_value("File", file_doc.name, "s3_object_key", "key.png")
		file_doc.reload()
		file_doc.save()  # unchanged S3 fields are fine

		file_doc.file_url = "https://s3.example/other-bucket/key.png"
		with self.assertRaises(frappe.PermissionError):
			file_doc.save()


class TestS3Copies(IntegrationTestCase):
	"""Copies of an S3 file (same file_url) share its key and its object."""

	def setUp(self):
		super().setUp()
		frappe.set_user("Administrator")

	def test_object_is_deleted_with_last_file_that_uses_it(self):
		self.addCleanup(frappe.db.after_commit.reset)
		file_url = _insert_private_s3_file("copy/2026/shared.txt", "shared.txt")
		original = frappe.get_doc("File", {"file_url": file_url})
		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "shared.txt", "file_url": file_url, "is_private": 1}
		).insert()

		with patch("frappe_s3_attachment.controller.S3Operations") as s3_operations:
			s3 = s3_operations.return_value
			s3.get_bucket_of_file.return_value = "test-bucket"
			s3.S3_CLIENT.get_object.return_value = {"Body": MagicMock(read=MagicMock(return_value=b"hello"))}

			original.delete()
			frappe.db.after_commit.run()
			s3.delete_from_s3.assert_not_called()
			self.assertEqual(frappe.get_doc("File", copy.name).get_content(), "hello")

			copy.delete()
			frappe.db.after_commit.run()
			s3.delete_from_s3.assert_called_once_with("copy/2026/shared.txt", "test-bucket")

	def test_privacy_change_of_copy_is_rejected(self):
		file_url = _insert_private_s3_file("copy/2026/private.txt", "private.txt")
		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "private.txt", "file_url": file_url, "is_private": 1}
		).insert()

		copy.is_private = 0
		with self.assertRaises(frappe.ValidationError):
			copy.save()

	def test_patch_gives_copies_the_key_of_original(self):
		from frappe_s3_attachment.patches.v0_2_3 import backfill_s3_object_key_on_copies

		file_url = _insert_private_s3_file("copy/2026/old.txt", "old.txt")
		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "old.txt", "file_url": file_url, "is_private": 1}
		).insert()
		# Copies inserted before this version have no key.
		frappe.db.set_value("File", copy.name, "s3_object_key", None)
		other = frappe.get_doc({"doctype": "File", "file_url": "https://example.com/other.png"}).insert()

		backfill_s3_object_key_on_copies.execute()

		self.assertEqual(frappe.db.get_value("File", copy.name, "s3_object_key"), "copy/2026/old.txt")
		self.assertFalse(frappe.db.get_value("File", other.name, "s3_object_key"))

	def test_patch_gives_legacy_copy_the_url_key_and_privacy_of_original(self):
		from frappe_s3_attachment.patches.v0_2_3 import backfill_s3_object_key_on_copies

		file_url = _insert_private_s3_file("copy/2026/legacy.txt", "legacy.txt")
		# Before S3File.before_insert, core unquoted the URL of a copy and made it public.
		legacy_copy = frappe.get_doc(
			{"doctype": "File", "file_name": "legacy.txt", "file_url": urllib.parse.unquote(file_url)}
		).insert()
		self.assertEqual(legacy_copy.is_private, 0)
		self.assertFalse(legacy_copy.s3_object_key)

		backfill_s3_object_key_on_copies.execute()

		legacy_copy.reload()
		self.assertEqual(legacy_copy.file_url, file_url)
		self.assertEqual(legacy_copy.s3_object_key, "copy/2026/legacy.txt")
		self.assertEqual(legacy_copy.is_private, 1)

	def test_patch_does_not_unquote_url_of_legacy_copy_again(self):
		from frappe_s3_attachment.patches.v0_2_3 import backfill_s3_object_key_on_copies

		file_url = _insert_private_s3_file("copy/2026/percent.txt", "report%20final.txt")
		legacy_copy = frappe.get_doc(
			{"doctype": "File", "file_url": "https://example.com/legacy.txt"}
		).insert()
		# Core unquoted the URL once: "report%2520final.txt" became "report%20final.txt".
		frappe.db.set_value("File", legacy_copy.name, "file_url", urllib.parse.unquote(file_url))

		backfill_s3_object_key_on_copies.execute()

		self.assertEqual(
			frappe.db.get_value("File", legacy_copy.name, ["file_url", "s3_object_key"]),
			(file_url, "copy/2026/percent.txt"),
		)

	def test_patch_skips_legacy_copy_that_matches_two_originals(self):
		from frappe_s3_attachment.patches.v0_2_3 import backfill_s3_object_key_on_copies

		# urlencode gives "a+b" for the key "a b" and "a%2Bb" for "a+b": both are "a+b" when unquoted.
		file_url = _insert_private_s3_file("copy/2026/a b.txt", "ab.txt")
		_insert_private_s3_file("copy/2026/a+b.txt", "ab.txt")
		legacy_copy = frappe.get_doc(
			{"doctype": "File", "file_url": "https://example.com/legacy.txt"}
		).insert()
		frappe.db.set_value("File", legacy_copy.name, "file_url", urllib.parse.unquote(file_url))

		backfill_s3_object_key_on_copies.execute()

		self.assertIsNone(frappe.db.get_value("File", legacy_copy.name, "s3_object_key"))

	def test_patch_skips_legacy_copy_whose_owner_cannot_read_original(self):
		"""Before core checked access on insert, users could insert a public row with the URL of any private file."""
		from frappe_s3_attachment.patches.v0_2_3 import backfill_s3_object_key_on_copies

		_ensure_perm_test_user()
		# With this key, the unquoted URL is the same as the URL of the original.
		file_url = _insert_private_s3_file("forged-copy-secret.txt", "secret.txt")
		forged = frappe.get_doc({"doctype": "File", "file_url": "https://example.com/forged.txt"}).insert()
		frappe.db.set_value("File", forged.name, {"file_url": file_url, "owner": _PERM_TEST_USER})

		backfill_s3_object_key_on_copies.execute()

		self.assertEqual(
			frappe.db.get_value("File", forged.name, ["file_url", "s3_object_key", "is_private"]),
			(file_url, None, 0),
		)


class TestPrivateDuplicateContentHashRegression(IntegrationTestCase):
	"""Regression for alyf-de/frappe-attachments-s3#12.

	Core ``save_file`` duplicate detection matches a prior S3-backed row by
	``content_hash`` and calls ``exists_on_disk`` on its ``/api/method/...`` URL.
	Frappe v15.108.0+ accepts that URL in ``is_safe_path``, so this must not raise.

	The upload hook clears ``content_hash``, but other code can leave it set on an
	S3-backed row. This test sets up such a row (hook patched) and asserts a
	second private upload with identical bytes succeeds and gets its own file.
	"""

	_PRIVATE_API_URL = (
		"/api/method/frappe_s3_attachment.controller.generate_file"
		"?key=fake/2026/05/08/File/AAAAAAAA_seed.txt&file_name=seed.txt"
	)

	def setUp(self):
		super().setUp()
		# Skip the after_insert S3 upload hook so the test does not need a bucket.
		self._patch_upload_hook = patch("frappe_s3_attachment.controller.file_upload_to_s3")
		self._patch_upload_hook.start()
		self.addCleanup(self._patch_upload_hook.stop)
		self._created: list[str] = []

	def tearDown(self):
		# Bypass on_trash to avoid contacting the live bucket configured on
		# the test site (delete_from_cloud is registered as a doc_event hook
		# and resolves through frappe.get_attr at delete time, so a
		# unittest.mock patch does not always apply). The on-disk private
		# files are small text bytes and stay under sites/<site>/private/files
		# until next bench cleanup, which is acceptable for a regression
		# marker test.
		for name in self._created:
			frappe.db.delete("File", {"name": name})
		if self._created:
			frappe.db.commit()
		super().tearDown()

	def test_two_private_uploads_with_same_content_do_not_crash(self):
		content = "duplicate-private-content-#12"

		first = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "first.txt",
				"content": content,
				"is_private": 1,
			}
		).insert()
		self._created.append(first.name)

		# An S3-backed row that still has its content_hash.
		frappe.db.set_value(
			"File",
			first.name,
			{
				"file_url": self._PRIVATE_API_URL,
				"s3_object_key": "fake/2026/05/08/File/AAAAAAAA_seed.txt",
			},
			update_modified=False,
		)
		frappe.db.commit()

		second = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": "second.txt",
				"content": content,
				"is_private": 1,
			}
		).insert()
		self._created.append(second.name)

		self.assertTrue(second.content_hash)
		self.assertEqual(frappe.db.get_value("File", first.name, "content_hash"), second.content_hash)
		self.assertTrue(second.file_url.startswith("/private/files/"))
		self.assertTrue(second.exists_on_disk())


class TestUploadTransaction(IntegrationTestCase):
	def test_upload_does_not_commit_callers_transaction(self):
		key = "2026/ToDo/ABCDEFGH_note.txt"
		s3 = MagicMock()
		s3.is_ignored_doctype.return_value = False
		s3.upload_files_to_s3_with_key.return_value = key
		s3.S3_CLIENT.meta.endpoint_url = "https://s3.local"
		s3.get_bucket.return_value = "test-bucket"
		s3.get_file_url = partial(controller.S3Operations.get_file_url, s3)

		with patch("frappe_s3_attachment.controller.S3Operations", return_value=s3):
			todo = frappe.get_doc({"doctype": "ToDo", "description": "parent"}).insert()
			file = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "note.txt",
					"content": frappe.generate_hash(),
					"is_private": 1,
					"attached_to_doctype": "ToDo",
					"attached_to_name": todo.name,
				}
			).insert()
			# Without hooks, so no S3 call. Removes the rows if the upload committed them.
			self.addCleanup(frappe.db.commit)
			self.addCleanup(frappe.db.delete, "File", {"name": file.name})
			self.addCleanup(frappe.db.delete, "ToDo", {"name": todo.name})
			local_path = s3.upload_files_to_s3_with_key.call_args.args[0]
			# The local file stays until the transaction commits.
			self.assertTrue(os.path.exists(local_path))
			frappe.db.rollback()

		self.assertFalse(frappe.db.exists("ToDo", todo.name))
		self.assertFalse(frappe.db.exists("File", file.name))
		self.assertFalse(os.path.exists(local_path))
		s3.S3_CLIENT.delete_object.assert_called_once_with(Bucket="test-bucket", Key=key)

	def test_rollback_logs_failed_s3_delete(self):
		s3 = MagicMock()
		s3.is_ignored_doctype.return_value = False
		s3.upload_files_to_s3_with_key.return_value = "2026/File/ABCDEFGH_denied.txt"
		s3.get_file_url = partial(controller.S3Operations.get_file_url, s3)
		s3.S3_CLIENT.delete_object.side_effect = ClientError(
			{"Error": {"Code": "AccessDenied"}}, "DeleteObject"
		)

		with (
			patch("frappe_s3_attachment.controller.S3Operations", return_value=s3),
			patch("frappe_s3_attachment.controller.frappe.log_error") as log_error,
		):
			frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "denied.txt",
					"content": frappe.generate_hash(),
					"is_private": 1,
				}
			).insert()
			local_path = s3.upload_files_to_s3_with_key.call_args.args[0]
			# The error must not stop the rollback.
			frappe.db.rollback()

		log_error.assert_called_once()
		self.assertFalse(os.path.exists(local_path))

	def test_rollback_deletes_object_when_local_file_removal_fails(self):
		key = "2026/File/ABCDEFGH_locked.txt"
		s3 = MagicMock()
		s3.is_ignored_doctype.return_value = False
		s3.upload_files_to_s3_with_key.return_value = key
		s3.get_bucket.return_value = "test-bucket"
		s3.get_file_url = partial(controller.S3Operations.get_file_url, s3)

		with patch("frappe_s3_attachment.controller.S3Operations", return_value=s3):
			frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "locked.txt",
					"content": frappe.generate_hash(),
					"is_private": 1,
				}
			).insert()
			local_path = s3.upload_files_to_s3_with_key.call_args.args[0]
			self.addCleanup(os.remove, local_path)
			with patch("frappe_s3_attachment.controller.os.remove", side_effect=PermissionError):
				frappe.db.rollback()

		s3.S3_CLIENT.delete_object.assert_called_once_with(Bucket="test-bucket", Key=key)

	def test_rollback_after_failed_upload_step_deletes_object(self):
		key = "2026/File/ABCDEFGH_orphan.txt"
		s3 = MagicMock()
		s3.upload_files_to_s3_with_key.return_value = key
		s3.get_bucket.return_value = "test-bucket"
		s3.get_file_url = partial(controller.S3Operations.get_file_url, s3)

		with patch("frappe_s3_attachment.controller.S3Operations", return_value=s3):
			# Keep the File local on insert, like a File from before the app was installed.
			s3.is_ignored_doctype.return_value = True
			file = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "orphan.txt",
					"content": frappe.generate_hash(),
					"is_private": 1,
				}
			).insert()
			frappe.db.commit()
			local_path = file.get_full_path()
			self.addCleanup(os.remove, local_path)
			self.addCleanup(frappe.db.commit)
			self.addCleanup(frappe.db.delete, "File", {"name": file.name})
			s3.is_ignored_doctype.return_value = False
			# A step after the upload fails, for example the update of the parent.
			with (
				patch(
					"frappe_s3_attachment.controller.update_parent_file_urls",
					side_effect=frappe.DoesNotExistError,
				),
				self.assertRaises(frappe.DoesNotExistError),
			):
				controller.file_upload_to_s3(file, "migrate_existing_files")
			frappe.db.rollback()

		s3.S3_CLIENT.delete_object.assert_called_once_with(Bucket="test-bucket", Key=key)
		# The committed row still points to the local file.
		self.assertTrue(os.path.exists(local_path))

	def test_rollback_keeps_object_used_by_other_file(self):
		key = "2026/File/ABCDEFGH_shared.txt"
		s3 = MagicMock()
		s3.is_ignored_doctype.return_value = False
		s3.upload_files_to_s3_with_key.return_value = key
		s3.get_bucket.return_value = "test-bucket"
		s3.get_bucket_of_file.return_value = "test-bucket"
		s3.get_file_url = partial(controller.S3Operations.get_file_url, s3)

		with patch("frappe_s3_attachment.controller.S3Operations", return_value=s3):
			# Like a custom s3_key_generator that gives both files the same key.
			committed = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "shared.txt",
					"content": frappe.generate_hash(),
					"is_private": 1,
				}
			).insert()
			frappe.db.commit()
			self.addCleanup(frappe.db.commit)
			self.addCleanup(frappe.db.delete, "File", {"name": committed.name})
			frappe.get_doc(
				{
					"doctype": "File",
					"file_name": "shared.txt",
					"content": frappe.generate_hash(),
					"is_private": 1,
				}
			).insert()
			frappe.db.rollback()

		s3.S3_CLIENT.delete_object.assert_not_called()


class TestDirectUpload(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		self.settings = _make_settings(allow_direct_upload=1)
		self.mock_s3_client = MagicMock()
		self.mock_s3_client.meta.endpoint_url = "https://s3.local"
		self.mock_s3_client.generate_presigned_post.return_value = {"url": "https://s3.local/b", "fields": {}}
		for target, kwargs in (
			("frappe_s3_attachment.controller.boto3.client", {"return_value": self.mock_s3_client}),
			("frappe_s3_attachment.controller.frappe.get_doc", {"side_effect": self._selective_get_doc}),
		):
			patcher = patch(target, **kwargs)
			patcher.start()
			self.addCleanup(patcher.stop)
		self.addCleanup(frappe.set_user, "Administrator")

	def _selective_get_doc(self, *args, **kwargs):
		if args and args[0] == "S3 File Attachment":
			return self.settings
		return _REAL_FRAPPE_GET_DOC(*args, **kwargs)

	def _patch_system_settings(self, **values):
		# change_settings would save System Settings, which fails on a site without the setup wizard.
		patcher = patch("frappe.get_system_settings", side_effect=values.get)
		patcher.start()
		self.addCleanup(patcher.stop)

	def _policy(self):
		return self.mock_s3_client.generate_presigned_post.call_args.kwargs

	def test_upload_start_rejects_when_not_allowed(self):
		self.settings.allow_direct_upload = 0
		with self.assertRaises(frappe.PermissionError):
			controller.upload_start(file_name="a.txt", file_size=1)

	def test_upload_start_checks_write_permission_on_target(self):
		_ensure_perm_test_user()
		frappe.set_user(_PERM_TEST_USER)
		with self.assertRaises(frappe.PermissionError):
			controller.upload_start(file_name="a.txt", file_size=1, doctype="Role", docname="System Manager")
		self.mock_s3_client.generate_presigned_post.assert_not_called()

	def test_upload_start_rejects_guest(self):
		self._patch_system_settings(allow_guests_to_upload_files=0)
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			controller.upload_start(file_name="a.txt", file_size=1)

	def test_upload_start_rejects_file_above_max_file_size(self):
		self._patch_system_settings(max_file_size=1)
		with self.assertRaises(controller.MaxFileSizeReachedError):
			controller.upload_start(file_name="a.txt", file_size=1024 * 1024 + 1)

	def test_upload_start_rejects_file_extension(self):
		self._patch_system_settings(allowed_file_extensions="PDF")
		# Core checks the extension only in requests.
		with patch.object(frappe.local, "request", MagicMock(), create=True):
			with self.assertRaises(frappe.ValidationError):
				controller.upload_start(file_name="a.txt", file_size=1)

	def test_upload_start_rejects_public_file_of_non_system_manager(self):
		self._patch_system_settings(only_allow_system_managers_to_upload_public_files=1)
		_ensure_perm_test_user()
		frappe.set_user(_PERM_TEST_USER)
		with self.assertRaises(frappe.PermissionError):
			controller.upload_start(file_name="a.png", file_size=1, is_private=0)
		self.mock_s3_client.generate_presigned_post.assert_not_called()

	def test_upload_start_policy_enforces_size_and_content_type(self):
		controller.upload_start(file_name="a.png", file_size=42, is_private=0)

		policy = self._policy()
		# The temporary object stays private, also for a public file.
		self.assertEqual(policy["Fields"], {"Content-Type": "image/png"})
		self.assertIn(["content-length-range", 42, 42], policy["Conditions"])
		self.assertIn({"Content-Type": "image/png"}, policy["Conditions"])

	def test_upload_complete_makes_public_file_public(self):
		token = controller.upload_start(file_name="a.png", file_size=3, is_private=0)["token"]
		self.mock_s3_client.head_object.return_value = {"ContentLength": 3}
		controller.upload_complete(token)
		self.assertEqual(self.mock_s3_client.copy.call_args.kwargs["ExtraArgs"], {"ACL": "public-read"})

	def test_upload_complete_rejects_token_of_other_user(self):
		token = controller.upload_start(file_name="a.txt", file_size=1)["token"]
		_ensure_perm_test_user()
		frappe.set_user(_PERM_TEST_USER)
		with self.assertRaises(frappe.PermissionError):
			controller.upload_complete(token)
		self.mock_s3_client.head_object.assert_not_called()

	def test_upload_complete_creates_file_with_key(self):
		todo = frappe.get_doc({"doctype": "ToDo", "description": "direct upload"}).insert()
		token = controller.upload_start(
			file_name="a.txt", file_size=3, doctype="ToDo", docname=todo.name, fieldname="description"
		)["token"]
		self.mock_s3_client.head_object.return_value = {"ContentLength": 3}

		file_doc = controller.upload_complete(token)

		upload_key = self.mock_s3_client.generate_presigned_post.call_args.args[1]
		key = file_doc.s3_object_key
		self.assertTrue(upload_key.startswith(controller.DIRECT_UPLOAD_KEY_PREFIX))
		self.assertNotIn(key, upload_key)
		self.mock_s3_client.head_object.assert_called_once_with(Bucket="test-bucket", Key=upload_key)
		self.mock_s3_client.copy.assert_called_once_with(
			{"Bucket": "test-bucket", "Key": upload_key}, "test-bucket", key, ExtraArgs={}
		)
		self.mock_s3_client.delete_object.assert_called_once_with(Bucket="test-bucket", Key=upload_key)
		row = frappe.db.get_value(
			"File",
			file_doc.name,
			["s3_object_key", "file_url", "attached_to_name", "is_private"],
			as_dict=True,
		)
		self.assertEqual(row.s3_object_key, key)
		self.assertEqual(row.file_url, controller.S3Operations().get_file_url(key, 1))
		self.assertEqual(row.attached_to_name, todo.name)
		self.assertEqual(row.is_private, 1)

	def test_upload_complete_logs_failed_delete_of_temporary_object(self):
		token = controller.upload_start(file_name="a.txt", file_size=3)["token"]
		self.mock_s3_client.head_object.return_value = {"ContentLength": 3}
		self.mock_s3_client.delete_object.side_effect = ClientError(
			{"Error": {"Code": "AccessDenied"}}, "DeleteObject"
		)

		with patch("frappe_s3_attachment.controller.frappe.log_error") as log_error:
			file_doc = controller.upload_complete(token)

		self.assertTrue(frappe.db.exists("File", file_doc.name))
		log_error.assert_called_once()


class TestEncodedKeys(UnitTestCase):
	def test_url_survives_desk_encode_uri(self):
		query = controller.encode_url_query({"key": "2026/05/Sales Invoice/a.pdf"})

		self.assertNotIn("%", query)
		self.assertEqual(urllib.parse.parse_qs(query), {"key": ["2026/05/Sales Invoice/a.pdf"]})

	def test_stored_url_encoded_twice_still_finds_the_key(self):
		candidates = list(controller.get_key_candidates("2026%2F05%2Fa.pdf"))

		self.assertEqual(candidates, ["2026%2F05%2Fa.pdf", "2026/05/a.pdf"])


class TestParentFileUrls(IntegrationTestCase):
	def test_attaching_a_file_keeps_the_record_image(self):
		contact = frappe.get_doc(
			{"doctype": "Contact", "first_name": frappe.generate_hash(), "image": "/files/photo.png"}
		).insert()
		doc = frappe._dict(
			{
				"name": "FILE-TEST-IMAGE",
				"file_url": "/private/files/contract.pdf",
				"attached_to_doctype": "Contact",
				"attached_to_name": contact.name,
				"file_name": "contract.pdf",
				"is_private": 1,
			}
		)
		s3 = MagicMock()
		s3.is_ignored_doctype.return_value = False
		s3.upload_files_to_s3_with_key.return_value = "key/contract.pdf"
		s3.get_file_url.return_value = "https://s3.local/test-bucket/key/contract.pdf"
		# The doc is not in the database, so drop the cleanup of its upload.
		self.addCleanup(frappe.db.after_commit.reset)
		self.addCleanup(frappe.db.after_rollback.reset)

		with patch("frappe_s3_attachment.controller.S3Operations", return_value=s3):
			controller.file_upload_to_s3(doc, "after_insert")

		self.assertEqual(frappe.db.get_value("Contact", contact.name, "image"), "/files/photo.png")

	def test_child_table_attach_field_follows_the_file(self):
		parent, child_row = frappe.generate_hash(), frappe.generate_hash()
		meta = MagicMock(is_virtual=False, image_field=None)
		meta.get.return_value = []
		meta.get_table_fields.return_value = [frappe._dict(options="Child")]
		child_meta = MagicMock(is_virtual=False)
		child_meta.get.return_value = [frappe._dict(fieldname="attachment")]
		file = frappe._dict(attached_to_doctype="ToDo", attached_to_name=parent)

		with (
			patch(
				"frappe_s3_attachment.controller.frappe.get_meta",
				side_effect=lambda doctype: child_meta if doctype == "Child" else meta,
			),
			patch("frappe_s3_attachment.controller.frappe.db.set_value") as set_value,
		):
			controller.update_parent_file_urls(file, "/files/a.pdf", child_row)

		set_value.assert_called_once_with(
			"Child",
			{"parent": parent, "parenttype": "ToDo", "attachment": "/files/a.pdf"},
			"attachment",
			child_row,
		)

	def test_only_fields_with_the_old_url_change(self):
		contact = frappe.get_doc(
			{"doctype": "Contact", "first_name": frappe.generate_hash(), "image": "/files/photo.png"}
		).insert()
		file = frappe._dict(attached_to_doctype="Contact", attached_to_name=contact.name)

		controller.update_parent_file_urls(file, "/files/contract.pdf", "https://s3.local/contract.pdf")
		self.assertEqual(frappe.db.get_value("Contact", contact.name, "image"), "/files/photo.png")

		controller.update_parent_file_urls(file, "/files/photo.png", "https://s3.local/photo.png")
		self.assertEqual(frappe.db.get_value("Contact", contact.name, "image"), "https://s3.local/photo.png")

	def test_file_of_missing_doctype_is_skipped(self):
		file = frappe._dict(attached_to_doctype="No Such DocType", attached_to_name="x")

		controller.update_parent_file_urls(file, "/files/a", "/files/b")


class TestObjectAclNotAllowed(UnitTestCase):
	def set_acl(self, proxy, public):
		s3 = MagicMock()
		s3.S3_CLIENT.put_object_acl.side_effect = ClientError(
			{"Error": {"Code": "AccessDenied"}}, "PutObjectAcl"
		)
		s3.is_proxy_mode.return_value = proxy
		s3.is_publicly_readable.return_value = public
		return controller.S3Operations.set_object_acl(s3, "bucket", "key", "private")

	def test_ignored_when_frappe_serves_a_private_object(self):
		self.assertFalse(self.set_acl(proxy=True, public=False))

	def test_refused_when_browsers_read_the_bucket(self):
		self.assertRaises(frappe.ValidationError, self.set_acl, proxy=False, public=False)

	def test_refused_when_the_object_is_publicly_readable(self):
		self.assertRaises(frappe.ValidationError, self.set_acl, proxy=True, public=True)


class TestDownloadAsAttachment(UnitTestCase):
	def test_shown_in_the_browser_by_default(self):
		self.assertTrue(controller.get_content_disposition("a.pdf").startswith("inline;"))

	def test_saved_when_asked_for(self):
		disposition = controller.get_content_disposition("a.pdf", as_attachment=True)

		self.assertTrue(disposition.startswith("attachment;"))
