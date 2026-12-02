import os
import urllib.parse
from functools import partial
from unittest import SkipTest
from unittest.mock import patch

import boto3
import frappe
import requests
from botocore.client import BaseClient, Config
from botocore.exceptions import ClientError
from frappe.handler import execute_cmd
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request

from frappe_s3_attachment import controller

_REAL_FRAPPE_GET_DOC = frappe.get_doc


class TestMinioIntegration(IntegrationTestCase):
	"""Integration tests against a real MinIO endpoint."""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		if os.environ.get("RUN_MINIO_INTEGRATION_TESTS") != "1":
			raise SkipTest("set RUN_MINIO_INTEGRATION_TESTS=1 to run MinIO integration tests")

		cls.endpoint_url = os.environ.get("FRAPPE_S3_ATTACHMENT_MINIO_ENDPOINT", "http://127.0.0.1:9000")
		cls.access_key = os.environ.get("FRAPPE_S3_ATTACHMENT_MINIO_ACCESS_KEY", "minioadmin")
		cls.secret_key = os.environ.get("FRAPPE_S3_ATTACHMENT_MINIO_SECRET_KEY", "minioadmin")
		cls.bucket_name = os.environ.get("FRAPPE_S3_ATTACHMENT_MINIO_BUCKET", "frappe-s3-attachment-test")
		cls.region_name = os.environ.get("FRAPPE_S3_ATTACHMENT_MINIO_REGION", "us-east-1")
		cls.minio_client = boto3.client(
			"s3",
			endpoint_url=cls.endpoint_url,
			aws_access_key_id=cls.access_key,
			aws_secret_access_key=cls.secret_key,
			region_name=cls.region_name,
			config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
		)
		try:
			cls.minio_client.list_buckets()
		except Exception as exc:  # noqa: BLE001
			raise RuntimeError(
				"minio endpoint not reachable at "
				f"{cls.endpoint_url}. Ensure MinIO is running and "
				"FRAPPE_S3_ATTACHMENT_MINIO_* env vars are correct."
			) from exc
		cls._ensure_bucket_exists()

	def setUp(self):
		super().setUp()
		self.uploaded_keys = set()
		self.created_file_names = set()
		self.settings = self._build_settings(delete_file_from_cloud=0)
		self.patch_get_doc = patch(
			"frappe_s3_attachment.controller.frappe.get_doc",
			side_effect=self._selective_get_doc,
		)
		self.patch_get_doc.start()
		self.addCleanup(self.patch_get_doc.stop)

	def tearDown(self):
		# Tests commit to run the after_commit cleanup, escaping IntegrationTestCase's
		# rollback. Clean up the File rows we created so subsequent runs don't
		# collide on content_hash duplicate detection in core File.save_file.
		for name in self.created_file_names:
			try:
				frappe.delete_doc("File", name, force=True, ignore_permissions=True)
			except frappe.DoesNotExistError:
				pass
		if self.created_file_names:
			frappe.db.commit()
		for key in self.uploaded_keys:
			try:
				self.minio_client.delete_object(Bucket=self.bucket_name, Key=key)
			except ClientError:
				pass
		super().tearDown()

	@classmethod
	def _ensure_bucket_exists(cls):
		existing_buckets = {bucket["Name"] for bucket in cls.minio_client.list_buckets().get("Buckets", [])}
		if cls.bucket_name not in existing_buckets:
			cls.minio_client.create_bucket(Bucket=cls.bucket_name)

	def _build_settings(self, delete_file_from_cloud=0):
		settings = frappe._dict(
			{
				"access_key": self.access_key,
				"endpoint_url": self.endpoint_url,
				"region_name": self.region_name,
				"bucket_name": self.bucket_name,
				"public_bucket_name": "",
				"folder_name": "",
				"ignored_doctypes": [],
				"signed_url_expiry_time": 300,
				"delete_file_from_cloud": delete_file_from_cloud,
				"download_mode": "Redirect",
				"public_download_mode": "Redirect",
			}
		)

		def get_password(fieldname, raise_exception=False):
			if fieldname == "secret_key":
				return self.secret_key
			return ""

		settings.get_password = get_password
		return settings

	def _selective_get_doc(self, *args, **kwargs):
		if args and args[0] == "S3 File Attachment":
			return self.settings
		return _REAL_FRAPPE_GET_DOC(*args, **kwargs)

	def _use_public_bucket(self):
		public_bucket = f"{self.bucket_name}-public"
		if public_bucket not in {b["Name"] for b in self.minio_client.list_buckets()["Buckets"]}:
			self.minio_client.create_bucket(Bucket=public_bucket)
		self.settings.public_bucket_name = public_bucket
		return public_bucket

	def _create_file_doc(self, *, file_name, content, is_private):
		with patch("frappe_s3_attachment.controller.file_upload_to_s3"):
			file_doc = frappe.get_doc(
				{
					"doctype": "File",
					"file_name": file_name,
					"content": content,
					"is_private": is_private,
				}
			).insert()
		self.created_file_names.add(file_doc.name)
		return file_doc

	def _assert_object_exists(self, key):
		self.minio_client.head_object(Bucket=self.bucket_name, Key=key)
		self.uploaded_keys.add(key)

	def test_minio_public_upload_stores_object_and_removes_local_file(self):
		file_doc = self._create_file_doc(file_name="minio-public.txt", content="public", is_private=0)
		local_path = frappe.utils.get_site_path("public", file_doc.file_url.lstrip("/"))
		self.assertTrue(os.path.exists(local_path))

		controller.file_upload_to_s3(file_doc, "after_insert")
		frappe.db.commit()
		file_doc.reload()
		self.assertFalse(file_doc.content_hash)
		uploaded_url = file_doc.file_url
		parsed_url = urllib.parse.urlparse(uploaded_url)
		bucket_and_key = parsed_url.path.lstrip("/")
		_, key = bucket_and_key.split("/", 1)

		self._assert_object_exists(key)
		self.assertFalse(os.path.exists(local_path))
		self.assertIn(f"/{self.bucket_name}/", uploaded_url)

	def test_minio_private_upload_generates_redirect_and_object_exists(self):
		file_doc = self._create_file_doc(file_name="minio-private.txt", content="private", is_private=1)
		local_path = frappe.utils.get_site_path(file_doc.file_url.lstrip("/"))
		self.assertTrue(os.path.exists(local_path))

		controller.file_upload_to_s3(file_doc, "after_insert")
		frappe.db.commit()
		file_doc.reload()
		self.assertFalse(file_doc.content_hash)
		uploaded_url = file_doc.file_url
		query = urllib.parse.parse_qs(urllib.parse.urlparse(uploaded_url).query)
		key = query["key"][0]

		self._assert_object_exists(key)
		self.assertFalse(os.path.exists(local_path))
		frappe.local.response = frappe._dict()
		controller.generate_file(key=key, file_name=file_doc.file_name)
		redirect_url = frappe.local.response["location"]
		self.assertEqual(frappe.local.response["type"], "redirect")
		self.assertIn("X-Amz-Expires=300", redirect_url)

	def test_minio_get_content_reads_object(self):
		for is_private in (1, 0):
			with self.subTest(is_private=is_private):
				file_doc = self._create_file_doc(
					file_name=f"minio-content-{is_private}.txt", content="from s3", is_private=is_private
				)
				controller.file_upload_to_s3(file_doc, "after_insert")
				file_doc = frappe.get_doc("File", file_doc.name)
				self._assert_object_exists(file_doc.s3_object_key)

				self.assertEqual(file_doc.get_content(), "from s3")

	def test_minio_rollback_after_upload_deletes_object(self):
		file_doc = self._create_file_doc(file_name="minio-rollback.txt", content="undo upload", is_private=1)
		local_path = frappe.utils.get_site_path(file_doc.file_url.lstrip("/"))
		controller.file_upload_to_s3(file_doc, "after_insert")
		key = file_doc.s3_object_key
		self._assert_object_exists(key)

		frappe.db.rollback()

		self.assertFalse(frappe.db.exists("File", file_doc.name))
		self.assertFalse(os.path.exists(local_path))
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)

	def test_minio_delete_from_cloud_removes_object(self):
		file_doc = self._create_file_doc(file_name="minio-delete.txt", content="delete", is_private=1)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		self.settings = self._build_settings(delete_file_from_cloud=1)
		key = file_doc.s3_object_key
		self._assert_object_exists(key)

		frappe.delete_doc("File", file_doc.name)
		# The object stays until the deletion is committed.
		self._assert_object_exists(key)
		frappe.db.commit()

		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)
		self.uploaded_keys.discard(key)

	def test_minio_delete_from_cloud_keeps_object_on_rollback(self):
		file_doc = self._create_file_doc(
			file_name="minio-delete-rollback.txt", content="rollback", is_private=1
		)
		controller.file_upload_to_s3(file_doc, "after_insert")
		frappe.db.commit()
		file_doc.reload()
		self.settings = self._build_settings(delete_file_from_cloud=1)
		key = file_doc.s3_object_key

		frappe.delete_doc("File", file_doc.name)
		frappe.db.rollback()
		frappe.db.commit()

		self.assertTrue(frappe.db.exists("File", file_doc.name))
		self._assert_object_exists(key)

	def test_minio_delete_from_cloud_keeps_object_used_by_other_file(self):
		file_doc = self._create_file_doc(file_name="minio-delete-shared.txt", content="shared", is_private=1)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		self.settings = self._build_settings(delete_file_from_cloud=1)
		key = file_doc.s3_object_key

		frappe.delete_doc("File", file_doc.name)
		# Like a replacement upload: another File gets the same key before the deletion is committed.
		other_doc = self._create_file_doc(
			file_name="minio-delete-shared-2.txt", content="other", is_private=1
		)
		other_doc.db_set("s3_object_key", key)
		frappe.db.commit()

		self._assert_object_exists(key)

	def test_minio_move_to_local_and_back_to_s3(self):
		file_doc = self._create_file_doc(file_name="minio-move.txt", content="move", is_private=1)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		self._assert_object_exists(key)

		with patch("frappe_s3_attachment.controller.frappe.publish_progress") as publish_progress:
			controller.run_move_file(file_doc.name, to_s3=False)
		self.assertEqual(publish_progress.call_args.args[0], 100)
		file_doc.reload()
		self.assertFalse(file_doc.s3_object_key)
		self.assertTrue(file_doc.file_url.startswith("/private/files/"))
		self.assertEqual(file_doc.get_content(), "move")
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)
		self.uploaded_keys.discard(key)

		with patch("frappe_s3_attachment.controller.frappe.publish_progress") as publish_progress:
			controller.run_move_file(file_doc.name, to_s3=True)
		self.assertEqual(publish_progress.call_args.args[0], 100)
		file_doc.reload()
		self._assert_object_exists(file_doc.s3_object_key)

	def test_minio_move_to_local_keeps_object_used_by_other_file(self):
		file_doc = self._create_file_doc(file_name="minio-shared.txt", content="shared", is_private=1)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		self._assert_object_exists(key)
		other_doc = self._create_file_doc(file_name="minio-shared-2.txt", content="other", is_private=1)
		other_doc.db_set("s3_object_key", key)

		controller.move_file_to_local(file_doc)

		self._assert_object_exists(key)

	def test_minio_move_to_local_deletes_object_when_same_key_is_in_other_bucket(self):
		file_doc = self._create_file_doc(file_name="minio-other-bucket.txt", content="mine", is_private=1)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		self._assert_object_exists(key)
		other_doc = self._create_file_doc(file_name="minio-other-bucket-2.txt", content="other", is_private=0)
		other_doc.db_set({"s3_object_key": key, "file_url": f"{self.endpoint_url}/some-public-bucket/{key}"})

		controller.move_file_to_local(file_doc)

		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)
		self.uploaded_keys.discard(key)

	def test_minio_move_to_local_succeeds_when_s3_delete_fails(self):
		file_doc = self._create_file_doc(file_name="minio-no-delete.txt", content="kept", is_private=1)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		self._assert_object_exists(key)
		make_api_call = BaseClient._make_api_call

		def deny_delete(client, operation_name, api_params):
			if operation_name == "DeleteObject":
				raise ClientError({"Error": {"Code": "AccessDenied"}}, operation_name)
			return make_api_call(client, operation_name, api_params)

		with patch.object(BaseClient, "_make_api_call", deny_delete):
			controller.move_file_to_local(file_doc)

		file_doc.reload()
		self.assertFalse(file_doc.s3_object_key)
		self.assertEqual(file_doc.get_content(), "kept")
		self.assertTrue(frappe.db.exists("Error Log", {"reference_name": file_doc.name}))

	def test_minio_upload_keeps_local_file_used_by_other_file(self):
		local_doc = self._create_file_doc(file_name="minio-dedup.txt", content="dedup", is_private=1)
		# Frappe reuses the disk file of a File with the same content_hash.
		file_doc = self._create_file_doc(file_name="minio-dedup-2.txt", content="dedup", is_private=1)
		self.assertEqual(file_doc.file_url, local_doc.file_url)

		controller.file_upload_to_s3(file_doc, "after_insert")
		frappe.db.commit()
		file_doc.reload()

		self._assert_object_exists(file_doc.s3_object_key)
		self.assertTrue(local_doc.exists_on_disk())
		self.assertEqual(local_doc.get_content(), "dedup")

	def test_minio_make_private_moves_object_out_of_public_bucket(self):
		public_bucket = self._use_public_bucket()
		file_doc = self._create_file_doc(file_name="minio-toggle.txt", content="toggle", is_private=0)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		self.addCleanup(self.minio_client.delete_object, Bucket=public_bucket, Key=key)
		self.uploaded_keys.add(key)
		self.minio_client.head_object(Bucket=public_bucket, Key=key)

		file_doc.is_private = 1
		file_doc.save()
		frappe.db.commit()

		file_doc.reload()
		self.assertIn("controller.generate_file?key=", file_doc.file_url)
		self._assert_object_exists(key)
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=public_bucket, Key=key)

		file_doc.is_private = 0
		file_doc.save()
		frappe.db.commit()

		file_doc.reload()
		self.assertEqual(file_doc.file_url, f"{self.endpoint_url}/{public_bucket}/{key}")
		self.minio_client.head_object(Bucket=public_bucket, Key=key)
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)

	def test_minio_toggle_private_in_main_bucket_sets_acl(self):
		file_doc = self._create_file_doc(file_name="minio-toggle-acl.txt", content="acl", is_private=0)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		acl_calls = []
		make_api_call = BaseClient._make_api_call

		def record_acl(client, operation_name, api_params):
			if operation_name == "PutObjectAcl":
				# MinIO does not support object ACLs, so only record the call.
				acl_calls.append(api_params)
				return {}
			return make_api_call(client, operation_name, api_params)

		with patch.object(BaseClient, "_make_api_call", record_acl):
			file_doc.is_private = 1
			file_doc.save()
			self.assertIn("controller.generate_file?key=", file_doc.file_url)
			file_doc.is_private = 0
			file_doc.save()

		self.assertEqual(
			acl_calls,
			[
				{"Bucket": self.bucket_name, "Key": key, "ACL": "private"},
				{"Bucket": self.bucket_name, "Key": key, "ACL": "public-read"},
			],
		)
		self._assert_object_exists(key)

	def test_minio_failed_make_public_removes_public_copy(self):
		public_bucket = self._use_public_bucket()
		file_doc = self._create_file_doc(file_name="minio-toggle-fail.txt", content="fail", is_private=1)
		controller.file_upload_to_s3(file_doc, "after_insert")
		frappe.db.commit()
		file_doc.reload()
		key = file_doc.s3_object_key

		file_doc.is_private = 0
		file_doc.save()
		frappe.db.rollback()

		self._assert_object_exists(key)
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=public_bucket, Key=key)

	def test_minio_privacy_change_of_shared_object_is_rejected(self):
		public_bucket = self._use_public_bucket()
		file_doc = self._create_file_doc(file_name="minio-shared-toggle.txt", content="shared", is_private=0)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		self.addCleanup(self.minio_client.delete_object, Bucket=public_bucket, Key=key)
		self.uploaded_keys.add(key)
		other_doc = self._create_file_doc(
			file_name="minio-shared-toggle-2.txt", content="other", is_private=0
		)
		other_doc.db_set({"s3_object_key": key, "file_url": file_doc.file_url})

		file_doc.is_private = 1
		with self.assertRaises(frappe.ValidationError):
			file_doc.save()

		self.minio_client.head_object(Bucket=public_bucket, Key=key)
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)

	def _toggle_twice_in_one_transaction(self):
		public_bucket = self._use_public_bucket()
		file_doc = self._create_file_doc(file_name="minio-toggle-twice.txt", content="twice", is_private=0)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		key = file_doc.s3_object_key
		self.addCleanup(self.minio_client.delete_object, Bucket=public_bucket, Key=key)
		self.uploaded_keys.add(key)
		frappe.db.commit()

		file_doc.is_private = 1
		file_doc.save()
		file_doc.is_private = 0
		file_doc.save()
		return public_bucket, key

	def test_minio_toggle_twice_and_commit_keeps_final_object(self):
		public_bucket, key = self._toggle_twice_in_one_transaction()
		frappe.db.commit()

		self.minio_client.head_object(Bucket=public_bucket, Key=key)
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)

	def test_minio_toggle_twice_and_rollback_keeps_first_object(self):
		public_bucket, key = self._toggle_twice_in_one_transaction()
		frappe.db.rollback()

		self.minio_client.head_object(Bucket=public_bucket, Key=key)
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)

	def _upload(self, file_name, content, is_private):
		file_doc = self._create_file_doc(file_name=file_name, content=content, is_private=is_private)
		controller.file_upload_to_s3(file_doc, "after_insert")
		file_doc.reload()
		self.uploaded_keys.add(file_doc.s3_object_key)
		return file_doc

	def test_minio_proxy_mode_streams_private_file(self):
		self.settings.download_mode = "Proxy"
		file_doc = self._upload("minio-proxy-private.txt", "streamed", is_private=1)

		frappe.local.response = frappe._dict()
		response = controller.generate_file(key=file_doc.s3_object_key)

		self.assertEqual(b"".join(response.response), b"streamed")
		self.assertEqual(response.headers["Content-Length"], "8")
		self.assertEqual(response.content_type, "text/plain")
		self.assertEqual(
			response.headers["Content-Disposition"], "inline; filename*=UTF-8''minio-proxy-private.txt"
		)
		# Like core's private files: the browser may reuse the file for an hour.
		self.assertEqual(response.headers["Cache-Control"], "private, max-age=3600")
		self.assertNotEqual(frappe.local.response.get("type"), "redirect")

	def test_minio_proxy_mode_gives_public_file_a_frappe_url(self):
		public_bucket = self._use_public_bucket()
		self.settings.public_download_mode = "Proxy"
		self.settings.delete_file_from_cloud = 1
		file_doc = self._upload("minio-proxy-public.html", "<p>public</p>", is_private=0)
		key = file_doc.s3_object_key

		parsed_url = urllib.parse.urlparse(file_doc.file_url)
		self.assertEqual(parsed_url.path, "/api/method/frappe_s3_attachment.controller.download_public_file")
		query = dict(urllib.parse.parse_qsl(parsed_url.query))
		self.assertEqual(query, {"bucket": public_bucket, "key": key})

		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")
		response = controller.download_public_file(**query)
		self.assertEqual(b"".join(response.response), b"<p>public</p>")
		# Served from the site's origin, so HTML must not render inline.
		self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))
		self.assertEqual(response.headers["Cache-Control"], "public, max-age=3600")
		frappe.set_user("Administrator")

		# The bucket in the URL is still found, e.g. to delete the object.
		frappe.delete_doc("File", file_doc.name)
		frappe.db.commit()
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=public_bucket, Key=key)

	def test_minio_proxy_mode_answers_head_request(self):
		"""Link checkers and link previews send HEAD. S3 answers it in redirect mode."""
		self._use_public_bucket()
		self.settings.public_download_mode = "Proxy"
		file_doc = self._upload("minio-proxy-head.txt", "head", is_private=0)
		parsed_url = urllib.parse.urlparse(file_doc.file_url)

		with patch.object(frappe.local, "request", None, create=True):
			frappe.set_user("Guest")
			self.addCleanup(frappe.set_user, "Administrator")
			set_request(method="HEAD", path=parsed_url.path, query_string=parsed_url.query)
			frappe.local.form_dict = frappe._dict(urllib.parse.parse_qsl(parsed_url.query))
			response = execute_cmd("frappe_s3_attachment.controller.download_public_file")

		self.assertEqual(response.status_code, 200)
		self.assertEqual(response.headers["Content-Length"], "4")
		response.close()

	def test_minio_download_public_file_does_not_serve_private_files(self):
		self._use_public_bucket()
		self.settings.public_download_mode = "Proxy"
		private_doc = self._upload("minio-proxy-secret.txt", "secret", is_private=1)
		key = private_doc.s3_object_key

		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")
		with self.assertRaises(frappe.PermissionError):
			controller.download_public_file(bucket=self.bucket_name, key=key)

	def test_minio_mode_change_rewrites_public_file_urls(self):
		file_doc = self._upload("minio-mode-change.png", "image", is_private=0)
		direct_url = file_doc.file_url
		self.assertEqual(direct_url, f"{self.endpoint_url}/{self.bucket_name}/{file_doc.s3_object_key}")
		old_image = frappe.db.get_value("User", "Administrator", "user_image")
		frappe.db.set_value("User", "Administrator", "user_image", direct_url)
		file_doc.db_set({"attached_to_doctype": "User", "attached_to_name": "Administrator"})
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.set_value, "User", "Administrator", "user_image", old_image)

		# For example, a form that a user opened before the job ran.
		stale_user = frappe.get_doc("User", "Administrator")

		self.settings.download_mode = "Proxy"
		controller.rewrite_public_file_urls()

		file_doc.reload()
		self.assertIn("controller.download_public_file?", file_doc.file_url)
		self.assertEqual(frappe.db.get_value("User", "Administrator", "user_image"), file_doc.file_url)
		# Else the stale copy saves the old URL back, and a new run of the job cannot repair it.
		with self.assertRaises(frappe.TimestampMismatchError):
			stale_user.save()

		self.settings.download_mode = "Redirect"
		controller.rewrite_public_file_urls()

		file_doc.reload()
		self.assertEqual(file_doc.file_url, direct_url)
		self.assertEqual(frappe.db.get_value("User", "Administrator", "user_image"), direct_url)

	def test_minio_proxy_mode_downloads_html_copy_with_other_name(self):
		"""The content type of the object decides, not only the name of the oldest remaining File."""
		public_bucket = self._use_public_bucket()
		self.settings.public_download_mode = "Proxy"
		self.settings.delete_file_from_cloud = 1
		original = self._upload("minio-proxy-active.html", "<script>alert(1)</script>", is_private=0)
		copy = frappe.get_doc(
			{"doctype": "File", "file_name": "minio-proxy-preview.txt", "file_url": original.file_url}
		).insert()
		self.addCleanup(frappe.delete_doc, "File", copy.name, force=True)
		frappe.delete_doc("File", original.name)

		response = controller.download_public_file(bucket=public_bucket, key=original.s3_object_key)

		self.assertEqual(response.content_type, "text/html")
		self.assertTrue(response.headers["Content-Disposition"].startswith("attachment;"))

	def test_minio_mode_change_skips_file_moved_to_local_during_rewrite(self):
		file_doc = self._upload("minio-moved-during-rewrite.png", "image", is_private=0)
		listed_files = frappe.get_all(
			"File",
			filters={"name": file_doc.name},
			fields=["name", "file_url", "s3_object_key", "attached_to_doctype", "attached_to_name"],
		)
		with patch("frappe_s3_attachment.controller.frappe.publish_progress"):
			controller.run_move_file(file_doc.name, to_s3=False)
		self.uploaded_keys.discard(file_doc.s3_object_key)
		file_doc.reload()
		local_url = file_doc.file_url

		self.settings.download_mode = "Proxy"
		# The file moves to local storage after the job lists it.
		with patch("frappe_s3_attachment.controller.frappe.get_all", return_value=listed_files):
			controller.rewrite_public_file_urls()

		self.assertEqual(frappe.db.get_value("File", file_doc.name, "file_url"), local_url)

	def test_minio_mode_change_during_rewrite_uses_latest_mode(self):
		"""Two jobs can run at the same time. Each file must get the URL of the latest mode."""
		file_doc = self._upload("minio-mode-change-during-rewrite.png", "image", is_private=0)
		direct_url = file_doc.file_url
		listed_files = frappe.get_all("File", filters={"name": file_doc.name}, fields=["name"])

		def change_back_to_redirect(*args, **kwargs):
			# A new settings object, like a new read of the saved settings.
			self.settings = self._build_settings()
			return listed_files

		self.settings.download_mode = "Proxy"
		# The mode changes back to "Redirect" after the job lists the files.
		with patch("frappe_s3_attachment.controller.frappe.get_all", side_effect=change_back_to_redirect):
			controller.rewrite_public_file_urls()

		self.assertEqual(frappe.db.get_value("File", file_doc.name, "file_url"), direct_url)

	def test_minio_proxy_mode_returns_not_found_for_missing_object(self):
		"""Not a server error: guests could fill the error log with requests for a deleted object."""
		self.settings.download_mode = "Proxy"
		file_doc = self._upload("minio-proxy-missing.txt", "gone", is_private=0)
		self.minio_client.delete_object(Bucket=self.bucket_name, Key=file_doc.s3_object_key)

		with self.assertRaises(frappe.DoesNotExistError):
			controller.download_public_file(bucket=self.bucket_name, key=file_doc.s3_object_key)

	def test_minio_mode_change_rewrites_attach_field_of_parent(self):
		"""For example a logo in an Attach Image field, which is not the parent's image_field."""
		file_doc = self._upload("minio-mode-change-banner.png", "banner", is_private=0)
		old_banner = frappe.db.get_single_value("Website Settings", "banner_image")
		frappe.db.set_single_value("Website Settings", "banner_image", file_doc.file_url)
		file_doc.db_set(
			{
				"attached_to_doctype": "Website Settings",
				"attached_to_name": "Website Settings",
				"attached_to_field": "banner_image",
			}
		)
		# A File of an Attach field in a child table has the field of the child, not of the parent.
		child_doc = self._upload("minio-mode-change-child.png", "child", is_private=0)
		child_doc.db_set(
			{
				"attached_to_doctype": "Website Settings",
				"attached_to_name": "Website Settings",
				"attached_to_field": "field_of_child_table",
			}
		)
		self.addCleanup(frappe.db.commit)
		self.addCleanup(frappe.db.set_single_value, "Website Settings", "banner_image", old_banner)

		self.settings.download_mode = "Proxy"
		controller.rewrite_public_file_urls()

		file_doc.reload()
		self.assertIn("controller.download_public_file?", file_doc.file_url)
		self.assertEqual(frappe.db.get_single_value("Website Settings", "banner_image"), file_doc.file_url)
		child_doc.reload()
		self.assertIn("controller.download_public_file?", child_doc.file_url)

	def _direct_upload(self, content, *, file_name="direct.txt", is_private=1, file_size=None, folder=None):
		"""Do the browser's part of a direct upload: start it and POST the file to S3."""
		self.settings.allow_direct_upload = 1
		todo = frappe.get_doc({"doctype": "ToDo", "description": "direct upload"}).insert()
		upload = controller.upload_start(
			file_name=file_name,
			file_size=len(content) if file_size is None else file_size,
			doctype="ToDo",
			docname=todo.name,
			folder=folder,
			is_private=is_private,
		)
		response = requests.post(upload["url"], data=upload["fields"], files={"file": content}, timeout=10)
		self.uploaded_keys.add(upload["fields"]["key"])
		self.replay_upload = partial(requests.post, upload["url"], data=upload["fields"], timeout=10)
		return todo, upload["token"], response

	def test_minio_direct_upload_creates_private_file(self):
		todo, token, response = self._direct_upload(b"direct private")
		self.assertEqual(response.status_code, 204, response.text)

		file_doc = controller.upload_complete(token)
		self.uploaded_keys.add(file_doc.s3_object_key)

		file_doc = frappe.get_doc("File", file_doc.name)
		self.assertEqual(file_doc.attached_to_doctype, "ToDo")
		self.assertEqual(file_doc.attached_to_name, todo.name)
		self.assertEqual(file_doc.is_private, 1)
		self.assertEqual(file_doc.file_size, len(b"direct private"))
		self.assertEqual(file_doc.file_url, controller.S3Operations().get_file_url(file_doc.s3_object_key, 1))
		self.assertEqual(file_doc.get_content(), "direct private")
		# Private objects must not be readable without a presigned URL.
		object_url = f"{self.endpoint_url}/{self.bucket_name}/{file_doc.s3_object_key}"
		self.assertEqual(requests.get(object_url, timeout=10).status_code, 403)

		# The token works only once.
		with self.assertRaises(frappe.PermissionError):
			controller.upload_complete(token)

	def test_minio_direct_upload_creates_public_file(self):
		_, token, response = self._direct_upload(b"direct public", file_name="direct.png", is_private=0)
		self.assertEqual(response.status_code, 204, response.text)

		file_doc = controller.upload_complete(token)
		key = file_doc.s3_object_key
		self.uploaded_keys.add(key)

		# MinIO ignores object ACLs, so read the object with the client.
		self.assertEqual(file_doc.file_url, f"{self.endpoint_url}/{self.bucket_name}/{key}")
		uploaded_object = self.minio_client.get_object(Bucket=self.bucket_name, Key=key)
		self.assertEqual(uploaded_object["Body"].read(), b"direct public")
		self.assertEqual(uploaded_object["ContentType"], "image/png")

	def test_minio_direct_upload_replay_does_not_change_file(self):
		_, token, _ = self._direct_upload(b"original")
		file_doc = controller.upload_complete(token)
		self.uploaded_keys.add(file_doc.s3_object_key)

		# The POST is still valid, but writes only to the temporary object.
		response = self.replay_upload(files={"file": b"replaced"})
		self.assertEqual(response.status_code, 204, response.text)
		self.assertEqual(frappe.get_doc("File", file_doc.name).get_content(), "original")

	def test_minio_direct_upload_failed_insert_deletes_object(self):
		_, token, _ = self._direct_upload(b"no file", is_private=0, folder="Home/does-not-exist")
		key = frappe.cache.get_value(controller.DIRECT_UPLOAD_CACHE_PREFIX + token)["key"]
		self.uploaded_keys.add(key)

		with self.assertRaises(frappe.LinkValidationError):
			controller.upload_complete(token)
		frappe.db.rollback()

		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)

	def test_minio_direct_upload_rollback_deletes_object(self):
		_, token, _ = self._direct_upload(b"rolled back")
		file_doc = controller.upload_complete(token)
		key = file_doc.s3_object_key
		self._assert_object_exists(key)

		frappe.db.rollback()

		self.assertFalse(frappe.db.exists("File", file_doc.name))
		with self.assertRaises(ClientError):
			self.minio_client.head_object(Bucket=self.bucket_name, Key=key)

	def test_minio_direct_upload_rejects_other_size(self):
		_, token, response = self._direct_upload(b"more than announced", file_size=4)
		self.assertNotEqual(response.status_code, 204)

		with self.assertRaises(frappe.ValidationError):
			controller.upload_complete(token)

	def test_minio_direct_upload_complete_before_upload_keeps_token(self):
		self.settings.allow_direct_upload = 1
		content = b"late upload"
		upload = controller.upload_start(file_name="late.txt", file_size=len(content))
		with self.assertRaises(frappe.ValidationError):
			controller.upload_complete(upload["token"])

		requests.post(upload["url"], data=upload["fields"], files={"file": content}, timeout=10)
		file_doc = controller.upload_complete(upload["token"])
		self.uploaded_keys.add(file_doc.s3_object_key)
		self.assertEqual(file_doc.get_content(), "late upload")
