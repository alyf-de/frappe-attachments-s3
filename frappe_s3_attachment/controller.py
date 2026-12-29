import datetime
import hashlib
import mimetypes
import os
import re
import secrets
import urllib.parse
from functools import cached_property, partial

import boto3
import filetype
import frappe
from boto3.s3.transfer import TransferConfig
from botocore import UNSIGNED
from botocore.client import Config
from botocore.exceptions import ClientError
from frappe import _
from frappe.core.api.file import get_max_file_size
from frappe.core.doctype.access_log.access_log import make_access_log
from frappe.core.doctype.file.file import (
	FILE_ENCODING_OPTIONS,
	OLE_FILE_SIGNATURE,
	File,
	MaxFileSizeReachedError,
)
from frappe.core.doctype.file.utils import generate_file_name
from frappe.handler import ALLOWED_MIMETYPES, check_write_permission
from frappe.utils import cint, get_files_path, get_link_to_form
from frappe.utils.background_jobs import create_job_id, enqueue
from frappe.utils.response import FORCE_DOWNLOAD_EXTENSIONS
from rq.timeouts import JobTimeoutException
from werkzeug.wrappers import Response
from werkzeug.wsgi import FileWrapper

MIGRATE_EXISTING_FILES_JOB_ID = "frappe_s3_attachment.migrate_existing_files"
PUBLIC_FILE_PATH = "/api/method/frappe_s3_attachment.controller.download_public_file"
# For example text/html and image/svg+xml
FORCE_DOWNLOAD_CONTENT_TYPES = {
	mimetypes.guess_type(f"file{ext}")[0] for ext in FORCE_DOWNLOAD_EXTENSIONS
} - {None}
DIRECT_UPLOAD_CACHE_PREFIX = "frappe_s3_attachment:direct_upload:"
# shortcut: fixed one-hour limit to upload a file directly; make it a setting if that fails
DIRECT_UPLOAD_EXPIRY = 3600
DIRECT_UPLOAD_KEY_PREFIX = "direct-upload/"


class S3Operations:
	def __init__(self):
		"""
		Function to load the S3 File Attachment singleton.
		"""
		self.s3_settings_doc = frappe.get_doc(
			"S3 File Attachment",
			"S3 File Attachment",
		)
		self.BUCKET = self.s3_settings_doc.bucket_name
		self.PUBLIC_BUCKET = self.s3_settings_doc.public_bucket_name
		self.folder_name = (self.s3_settings_doc.folder_name or "").strip("/")

	# Created on first use, so files that stay local do not need credentials.
	@cached_property
	def S3_CLIENT(self):
		config_kwargs = {"signature_version": "s3v4"}
		client_kwargs = dict(
			region_name=self.s3_settings_doc.region_name,
		)
		endpoint_url = (self.s3_settings_doc.endpoint_url or "").strip().rstrip("/")
		# Custom S3 endpoints (for example Hetzner) are most reliable with path-style requests.
		if endpoint_url:
			client_kwargs["endpoint_url"] = endpoint_url
			config_kwargs["s3"] = {"addressing_style": "path"}

		# The boto3 default credential chain can resolve to the host's identity, which all sites
		# on the bench share. Use it only if the site config opts in.
		secret = self.s3_settings_doc.get_password("secret_key", raise_exception=False)
		if self.s3_settings_doc.access_key and secret:
			client_kwargs["aws_access_key_id"] = self.s3_settings_doc.access_key
			client_kwargs["aws_secret_access_key"] = secret
		elif not frappe.conf.get("s3_use_default_credentials"):
			frappe.throw(
				_("Set {0} and {1} in {2}.").format(
					frappe.bold(_("Access Key")),
					frappe.bold(_("Secret Key")),
					frappe.bold(_("S3 File Attachment")),
				)
			)

		client_kwargs["config"] = Config(**config_kwargs)
		return boto3.client("s3", **client_kwargs)

	def get_bucket(self, is_private):
		"""Return the bucket for new uploads: *Public Bucket Name* for public files, if set."""
		if not is_private and self.PUBLIC_BUCKET:
			return self.PUBLIC_BUCKET
		return self.BUCKET

	def get_bucket_of_file(self, file_url, key):
		"""Return the bucket of an uploaded file.

		Public file URLs are ``{endpoint}/{bucket}/{key}``, or ``PUBLIC_FILE_PATH?bucket=...&key=...``
		in proxy mode. The bucket comes from the URL, not from the settings, so it stays correct after
		*Public Bucket Name* changes. Private file URLs always use the main bucket.
		"""
		return self.get_bucket_of_public_url(file_url, key) or self.BUCKET

	def get_bucket_of_public_url(self, file_url, key):
		"""Return the bucket in a public file URL of this app, or ``None`` for other URLs."""
		if file_url.startswith(f"{PUBLIC_FILE_PATH}?"):
			query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(file_url).query))
			return query["bucket"] if query.get("key") == key else None

		prefix = f"{self.S3_CLIENT.meta.endpoint_url}/"
		suffix = f"/{key}"
		if file_url.startswith(prefix) and file_url.endswith(suffix):
			return file_url.removeprefix(prefix).removesuffix(suffix)
		return None

	def is_proxy_mode(self, bucket):
		"""Return whether Frappe streams the downloads of ``bucket``, instead of a redirect to S3."""
		if self.PUBLIC_BUCKET and bucket == self.PUBLIC_BUCKET:
			return self.s3_settings_doc.public_download_mode == "Proxy"
		return self.s3_settings_doc.download_mode == "Proxy"

	def set_object_acl(self, bucket, key, acl):
		"""Set the ACL of an object, and return whether it was set.

		Some providers (e.g. E2E) refuse object ACLs. That is harmless if Frappe serves the downloads
		and the object is not publicly readable.
		"""
		try:
			self.S3_CLIENT.put_object_acl(Bucket=bucket, Key=key, ACL=acl)
		except ClientError:
			if not self.is_proxy_mode(bucket) or self.is_publicly_readable(bucket, key):
				frappe.throw(
					_(
						"Your storage does not allow changing the permission of a file. Set a Public Bucket Name, or set Download Mode to Proxy."
					)
				)
			return False
		return True

	def is_publicly_readable(self, bucket, key):
		anonymous_client = boto3.client(
			"s3",
			region_name=self.s3_settings_doc.region_name,
			endpoint_url=self.S3_CLIENT.meta.endpoint_url,
			config=Config(signature_version=UNSIGNED, s3={"addressing_style": "path"}),
		)
		try:
			anonymous_client.head_object(Bucket=bucket, Key=key)
		except ClientError:
			return False
		return True

	def get_file_url(self, key, is_private):
		"""Return the ``file_url`` of an uploaded file in the bucket of ``get_bucket``."""
		if is_private:
			generate_method = "frappe_s3_attachment.controller.generate_file"
			query = encode_url_query({"key": key})
			return f"/api/method/{generate_method}?{query}"
		return self.get_public_file_url(self.get_bucket(is_private), key)

	def get_public_file_url(self, bucket, key):
		"""Return a Frappe URL in proxy mode, because browsers cannot reach the bucket. Else the S3 URL."""
		if self.is_proxy_mode(bucket):
			# Key last: Desk shows image previews of public files by the URL extension.
			query = encode_url_query({"bucket": bucket, "key": key})
			return f"{PUBLIC_FILE_PATH}?{query}"
		return f"{self.S3_CLIENT.meta.endpoint_url}/{bucket}/{key}"

	def is_ignored_doctype(self, parent_doctype: str) -> bool:
		"""Return whether *Attached To DocType* ``parent_doctype`` is listed on **S3 File Attachment**."""
		ignored = {
			row.doctype_name for row in (self.s3_settings_doc.ignored_doctypes or []) if row.doctype_name
		}
		return parent_doctype in ignored

	def strip_special_chars(self, file_name):
		"""
		Strip characters from *file_name* that do not match the allowed regex.
		"""
		regex = re.compile("[^0-9a-zA-Z._-]")
		file_name = regex.sub("", file_name)
		return file_name

	def key_generator(self, file_name, parent_doctype, parent_name):
		"""Build the S3 object key used for a new upload.

		Resolution order:

		1. **Hook** — If any app defines the ``s3_key_generator`` hook, the first dotted
		   path is loaded and called as ``callable(file_name=..., parent_doctype=...,
		   parent_name=...)``. The return value is coerced with ``frappe.cstr``
		   (so ``bytes`` are decoded as UTF-8 text, not Python's ``str(bytes)``
		   repr), leading and trailing ``/`` are stripped, and a non-empty string is
		   returned as the key. On exception, a log line is emitted with
		   ``exc_info`` and the built-in layout below is used. If the hook returns a
		   falsy value or only slashes, a **warning** is logged and the built-in layout
		   is used.
		2. **Default** — ``{folder}/{year}/{month}/{day}/{parent_doctype}/{token}{extension}``
		   with ``folder`` omitted when unset. ``token`` is 32 random hex characters.
		   ``extension`` is the lowercase extension of ``file_name``, reduced to
		   ``[0-9a-zA-Z._-]`` via ``strip_special_chars``. The key does not contain the
		   file name, because file names often contain personal data.

		Args:
			file_name: Original **File** *File Name* (hook receives this unchanged).
			parent_doctype: *Attached To DocType*, or ``"File"`` when the **File** is not linked to a row.
			parent_name: *Attached To Name* from the **File** row.

		Returns:
			Object key string (no leading ``/``).
		"""
		hook_cmd = frappe.get_hooks().get("s3_key_generator")
		if hook_cmd:
			hook_path = hook_cmd[0]
			try:
				hook_return = frappe.get_attr(hook_path)(
					file_name=file_name, parent_doctype=parent_doctype, parent_name=parent_name
				)
				# cstr (as_unicode) handles bytes; str(bytes) would render as b'...' literals.
				normalised = frappe.cstr(hook_return).strip("/")
				if normalised:
					return normalised
				else:
					frappe.logger("frappe_s3_attachment").warning(
						f"s3_key_generator hook {hook_path} returned no usable key after normalisation; using default key layout"
					)
			except Exception:
				frappe.logger("frappe_s3_attachment").error(
					f"s3_key_generator hook {hook_path} failed; using default key layout",
					exc_info=True,
				)

		# Keep the extension: Desk shows image previews of public files by the URL extension.
		extension = self.strip_special_chars(os.path.splitext(file_name)[1].lower())
		token = secrets.token_hex(16)

		today = datetime.datetime.now()
		year = today.strftime("%Y")
		month = today.strftime("%m")
		day = today.strftime("%d")

		if self.folder_name:
			key = f"{self.folder_name}/{year}/{month}/{day}/{parent_doctype}/{token}{extension}"
		else:
			key = f"{year}/{month}/{day}/{parent_doctype}/{token}{extension}"
		return key

	def upload_files_to_s3_with_key(
		self, file_path, file_name, is_private, parent_doctype, parent_name, callback=None
	):
		"""
		Uploads a new file to S3.
		Strips the file extension to set the content_type in metadata.
		"""
		key = self.key_generator(file_name, parent_doctype, parent_name)
		kind = filetype.guess(file_path)
		content_type = (kind.mime if kind else None) or mimetypes.guess_type(file_name)[0]
		content_type = content_type or "application/octet-stream"
		bucket = self.get_bucket(is_private)
		transfer_kwargs = {}
		if callback:
			# The callback runs Frappe code, which only works in the job's own thread.
			transfer_kwargs = {"Callback": callback, "Config": TransferConfig(use_threads=False)}
		try:
			if is_private:
				self.S3_CLIENT.upload_file(
					file_path,
					bucket,
					key,
					ExtraArgs={
						"ContentType": content_type,
						"Metadata": {
							"ContentType": content_type,
						},
					},
					**transfer_kwargs,
				)
			else:
				extra_args = {
					"ContentType": content_type,
					"Metadata": {
						"ContentType": content_type,
					},
				}
				# A public bucket is readable by its own policy. Some providers (e.g. Backblaze B2)
				# reject object ACLs, so the ACL is only set when public files share the main bucket.
				if not self.PUBLIC_BUCKET:
					extra_args["ACL"] = "public-read"

				self.S3_CLIENT.upload_file(file_path, bucket, key, ExtraArgs=extra_args, **transfer_kwargs)

		except boto3.exceptions.S3UploadFailedError:
			# Deferred, because the throw rolls the transaction back.
			frappe.log_error(title=_("S3 upload failed"), defer_insert=True)
			frappe.throw(_("File Upload Failed. Please try again."))
		return key

	def delete_from_s3(self, key, bucket):
		"""Delete file from s3"""
		if self.s3_settings_doc.delete_file_from_cloud:
			try:
				self.S3_CLIENT.delete_object(Bucket=bucket, Key=key)
			except ClientError:
				# This runs after commit, so the File is already deleted. The object left behind only uses storage.
				frappe.log_error(title=_("Could not delete S3 object {0}").format(key), defer_insert=True)

	def read_file_from_s3(self, key):
		"""
		Function to read file from a s3 file.
		"""
		return self.S3_CLIENT.get_object(Bucket=self.BUCKET, Key=key)

	def get_url(self, key, file_name=None, as_attachment=False):
		"""
		Return url.

		:param bucket: s3 bucket name
		:param key: s3 object key
		"""
		params = {
			"Bucket": self.BUCKET,
			"Key": key,
		}
		if file_name:
			params["ResponseContentDisposition"] = get_content_disposition(
				file_name, as_attachment=as_attachment
			)

		url = self.S3_CLIENT.generate_presigned_url(
			"get_object",
			Params=params,
			ExpiresIn=cint(self.s3_settings_doc.signed_url_expiry_time) or 120,
		)

		return url

	def stream_file(self, bucket, key, file_name, cache_control, as_attachment=False):
		"""Return a response that streams the object from S3 (proxy mode).

		Without ``cache_control``, Frappe forbids caching, and browsers would download each image on
		every page through a worker. Keys are random, so a key never gets other content.
		"""
		try:
			s3_object = self.S3_CLIENT.get_object(Bucket=bucket, Key=key)
		except self.S3_CLIENT.exceptions.NoSuchKey:
			# A 404 like S3 sends in redirect mode. A server error would log each request.
			raise frappe.DoesNotExistError from None
		# FileWrapper closes the S3 connection when the download ends or the browser cancels it.
		body = FileWrapper(s3_object["Body"], 1024 * 1024)
		content_type = s3_object["ContentType"]
		response = Response(body, content_type=content_type, direct_passthrough=True)
		response.headers["Content-Length"] = s3_object["ContentLength"]
		response.headers["Content-Disposition"] = get_content_disposition(
			file_name, content_type, as_attachment
		)
		response.headers["X-Content-Type-Options"] = "nosniff"
		response.headers["Cache-Control"] = cache_control
		return response


def encode_url_query(params):
	# Desk runs encodeURI() on file URLs, which turns "%2F" into "%252F". So leave "/" as it is.
	return urllib.parse.urlencode(params, safe="/")


def get_key_candidates(key):
	"""Return the keys to look up. URLs stored with "%2F" reach the server encoded once more."""
	return dict.fromkeys((key, urllib.parse.unquote(key)))


def get_content_disposition(file_name, content_type=None, as_attachment=False):
	"""Same as Frappe's send_private_file: inline so previews work, except for XSS-prone types.

	Check the content type too: a copy of a File can have another name than the object's type.
	"""
	quoted = urllib.parse.quote(file_name)
	extension = os.path.splitext(file_name)[1].lower()
	force_download = (
		as_attachment
		or extension in FORCE_DOWNLOAD_EXTENSIONS
		or content_type in FORCE_DOWNLOAD_CONTENT_TYPES
	)
	disposition = "attachment" if force_download else "inline"
	return f"{disposition}; filename*=UTF-8''{quoted}"


class S3File(File):
	def before_insert(self):
		"""Give a new copy of an S3 file the encoded URL of its original. For a private original, only
		if the user can read it.

		Core unquotes ``file_url`` here, so the copy no longer matches the original: core's access check
		finds no private file to check, and ``protect_s3_fields`` finds no key for the copy. Core also makes
		the copy public, because its URL does not start with ``/private``.
		"""
		encoded_file_url = self.file_url
		super().before_insert()

		if not encoded_file_url:
			return

		originals = {"file_url": encoded_file_url, "s3_object_key": ("is", "set")}
		if frappe.db.exists("File", {**originals, "is_private": 1}):
			self.file_url = encoded_file_url
			self.is_private = 1
			self.validate_private_file_access()
		elif frappe.db.exists("File", originals):
			# A public file in proxy mode
			self.file_url = encoded_file_url

	def get_content(self, encodings=None) -> bytes | str:
		"""Read the content of S3 files from S3. Core opens ``file_url`` as a local path, which fails for S3 URLs.

		Like core, keep binary files as bytes and decode text files with the first of *encodings* that works.
		Pass an empty list of *encodings* to get bytes.
		"""
		key = self.s3_object_key
		if not key:
			return super().get_content(encodings=encodings)

		s3 = S3Operations()
		bucket = s3.get_bucket_of_file(self.file_url, key)
		self._content = s3.S3_CLIENT.get_object(Bucket=bucket, Key=key)["Body"].read()
		is_binary = filetype.guess(self._content) or self._content.startswith(OLE_FILE_SIGNATURE)
		if is_binary:
			return self._content

		if encodings is None:
			encodings = FILE_ENCODING_OPTIONS
		for encoding in encodings:
			try:
				self._content = self._content.decode(encoding)
				break
			except UnicodeDecodeError:
				continue
		return self._content


def file_upload_to_s3(doc, _method, callback=None):
	"""Upload a **File** row to S3 after insert.

	``doc_events`` handler: uploads the on-disk file, removes the local copy after commit unless another **File** uses it, updates
	``file_url`` and ``s3_object_key``, clears ``content_hash``, and may update the
	parent document's ``image_field`` when the parent **DocType** defines one in Meta.
	Skips upload when *Attached To DocType* is listed as ignored on **S3 File Attachment**.

	Args:
		doc: The inserted **File** document.
		_method (str): Doc event name from Frappe's hook runner (e.g. ``"after_insert"``).
			``"move_to_s3"`` updates the parent's image only if it pointed to this file.
		callback: Optional boto3 progress callback, called with the bytes sent in each chunk.
	"""
	if doc.is_folder or doc.is_remote_file:
		# No local file to upload, e.g. a remote URL or a copy of a file that is already in S3.
		return

	s3_upload = S3Operations()
	path = doc.file_url
	site_path = frappe.utils.get_site_path()
	parent_doctype = doc.attached_to_doctype or "File"
	parent_name = doc.attached_to_name
	if not s3_upload.is_ignored_doctype(parent_doctype):
		if not doc.is_private:
			file_path = site_path + "/public" + path
		else:
			file_path = site_path + path
		key = s3_upload.upload_files_to_s3_with_key(
			file_path, doc.file_name, doc.is_private, parent_doctype, parent_name, callback
		)

		bucket = s3_upload.get_bucket(doc.is_private)

		def remove_unused_local_file():
			# Frappe deduplicates uploads by content_hash, so another File can still use this disk file.
			# A File that used it and was deleted in the same transaction can have removed it already.
			if not frappe.db.exists("File", {"file_url": path}) and os.path.exists(file_path):
				os.remove(file_path)

		def undo_upload():
			# Copies of a file share its key, and so can files with a key from a custom s3_key_generator.
			other_file_urls = frappe.get_all("File", filters={"s3_object_key": key}, pluck="file_url")
			if bucket not in {s3_upload.get_bucket_of_file(url, key) for url in other_file_urls}:
				try:
					s3_upload.S3_CLIENT.delete_object(Bucket=bucket, Key=key)
				except Exception:
					# An error here stops the other rollback callbacks. The object left behind only uses storage.
					frappe.log_error(title=_("Could not delete S3 object {0}").format(key), defer_insert=True)
			# Core File.on_rollback cannot remove the local file: the doc has the S3 file_url now.
			# Do this last, so that an error here cannot keep the object.
			remove_unused_local_file()

		# Do not commit here: the caller owns the transaction. Remove the local file only after commit.
		# Register before the next steps, so that a failure in them also deletes the uploaded object.
		frappe.db.after_commit.add(remove_unused_local_file)
		frappe.db.after_rollback.add(undo_upload)

		file_url = s3_upload.get_file_url(key, doc.is_private)

		# Change file info without triggering any hooks
		frappe.db.set_value(
			"File",
			doc.name,
			{"file_url": file_url, "s3_object_key": key, "content_hash": None},
			update_modified=False,
		)

		doc.file_url = file_url
		doc.s3_object_key = key
		doc.content_hash = None

		update_parent_file_urls(doc, path, file_url)


@frappe.whitelist()
def generate_file(key: str | None = None, file_name: str | None = None, download: int = 0):
	"""
	Function to stream file from s3.

	``file_name`` is not used. Older private URLs contain it, so the argument stays.
	With ``download``, the browser saves the file instead of showing it.
	"""
	if not key:
		frappe.local.response["body"] = "Key not found."
		return

	# Only private rows: this serves the main bucket, and a public row can have the same key in the
	# public bucket (custom s3_key_generator).
	for candidate in get_key_candidates(key):
		files = frappe.get_all(
			"File",
			filters={"s3_object_key": candidate, "is_private": 1},
			fields=["name", "file_name", "s3_object_key"],
			order_by="creation asc",
		)
		# MariaDB matches keys case-insensitively, but S3 keys are case-sensitive.
		files = [file for file in files if file.s3_object_key == candidate]
		if files:
			key = candidate
			break
	# Copies of a file (e.g. Communication attachments) share its key. Like core does for private
	# files, read access on any of them is enough.
	for file in files:
		file_doc = frappe.get_doc("File", file.name)
		# No check_permission: its messages name the File, so callers could see that the key exists.
		if frappe.has_permission("File", "read", file_doc):
			break
	else:
		# Same error for an unknown key and a denied read, like core Frappe, so callers cannot probe which keys exist.
		raise frappe.PermissionError

	s3_upload = S3Operations()
	file_type = os.path.splitext(file_doc.file_name)[1][1:]
	make_access_log(doctype="File", document=file_doc.name, file_type=file_type)
	# Use the name of the oldest File, which uploaded the object. Not the request's or a copy's, so
	# callers cannot turn an SVG into an inline "PDF".
	if s3_upload.is_proxy_mode(s3_upload.BUCKET):
		# Same as core's private files
		return s3_upload.stream_file(
			s3_upload.BUCKET,
			key,
			files[0].file_name,
			cache_control="private, max-age=3600",
			as_attachment=bool(download),
		)

	signed_url = s3_upload.get_url(key, files[0].file_name, as_attachment=bool(download))
	frappe.local.response["type"] = "redirect"
	frappe.local.response["location"] = signed_url
	return


@frappe.whitelist(allow_guest=True, methods=["GET", "HEAD"])
def download_public_file(bucket: str, key: str):
	"""Stream a public file from S3. Public files get this URL in proxy mode."""
	s3 = S3Operations()
	for candidate in get_key_candidates(key):
		files = frappe.get_all(
			"File",
			filters={"s3_object_key": candidate, "is_private": 0},
			fields=["file_name", "file_url", "s3_object_key"],
			order_by="creation asc",
		)
		# Only objects of public Files in the bucket of their URL. Else guests could read private files.
		# MariaDB matches keys case-insensitively, but S3 keys are case-sensitive.
		files = [
			file
			for file in files
			if file.s3_object_key == candidate
			and s3.get_bucket_of_public_url(file.file_url, candidate) == bucket
		]
		if files:
			key = candidate
			break
	else:
		raise frappe.PermissionError

	# Only an hour: a deleted file or one made private stays in caches until then.
	return s3.stream_file(bucket, key, files[0].file_name, cache_control="public, max-age=3600")


def _s3_file_regex_match(file_url):
	"""
	Match the public file regex match.
	"""
	return re.match(r"^(https?:|/api/method/frappe_s3_attachment.controller.generate_file)", file_url)


def run_migrate_existing_files():
	"""Upload local **File** rows to S3 (background worker)."""
	files_list = frappe.get_all(
		"File",
		fields=["name", "file_url"],
		filters=[
			["file_url", "is", "set"],
			["s3_object_key", "is", "not set"],
		],
	)
	for file in files_list:
		if _s3_file_regex_match(file["file_url"]):
			# if file is already a remote file, skip
			continue
		doc = frappe.get_doc("File", file["name"])
		if not doc.exists_on_disk():
			continue

		try:
			file_upload_to_s3(doc, "migrate_existing_files")
			# Keep the progress of each file.
			frappe.db.commit()
		except JobTimeoutException:
			# The job's time limit must stop the whole migration, not only this file.
			raise
		except Exception:
			# Skip the file so one rejected upload does not stop the whole migration.
			# The rollback deletes the uploaded object and keeps the local file for a later retry.
			# A cleanup failure after the commit leaves the row migrated, so it is not retried.
			frappe.db.rollback()
			frappe.log_error(
				title=_("S3 migration failed for file {0}").format(doc.name),
				reference_doctype="File",
				reference_name=doc.name,
			)
			# Keep the log when a later file fails and rolls back.
			frappe.db.commit()


@frappe.whitelist(methods=["POST"])
def migrate_existing_files():
	"""Queue migration of local **File** records to S3 on the long worker queue."""
	frappe.only_for("System Manager")
	job_id = MIGRATE_EXISTING_FILES_JOB_ID
	namespaced_job_id = create_job_id(job_id)
	timeout = frappe.db.get_single_value("S3 File Attachment", "timeout_for_migration_job")
	timeout = cint(timeout) or 1500

	job = enqueue(
		"frappe_s3_attachment.controller.run_migrate_existing_files",
		queue="long",
		timeout=timeout,
		job_id=job_id,
		deduplicate=True,
	)
	if job:
		frappe.msgprint(
			_(
				"Migration of local files to S3 has been queued. This may take a while for large sites. "
				"Track progress in {0}."
			).format(get_link_to_form("RQ Job", job.id)),
			indicator="blue",
			title=_("S3 Migration"),
		)
		job_id = job.id
		queued = True

	else:
		# enqueue returns None, if job is already queued or running
		frappe.msgprint(
			_("S3 migration is already queued or running. Track progress in {0}.").format(
				get_link_to_form("RQ Job", namespaced_job_id)
			),
			indicator="orange",
			title=_("S3 Migration"),
		)
		job_id = namespaced_job_id
		queued = False

	return {"job_id": job_id, "queued": queued}


def rewrite_public_file_urls():
	"""Give public S3 files the URL of the download mode of their bucket (background job).

	Also changes the parent's ``image_field`` and the Attach field of the file. Other copies of the
	old URL, for example in Text Editor content, emails and print formats, stay.
	"""
	files = frappe.get_all(
		"File",
		filters={"is_private": 0, "s3_object_key": ("is", "set")},
		fields=["name"],
	)
	for file in files:
		# Read the settings for each file: the mode can change again while the job runs, and a
		# second job can run at the same time. Then the file gets the URL of the latest mode.
		s3 = S3Operations()
		rewrite_public_file_url(s3, file.name)
		# Keep the progress of each file, and do not lock all rows until the end.
		frappe.db.commit()


def rewrite_public_file_url(s3, file_name):
	# Lock and read the row again: a user can move the file or make it private while the job runs.
	file = frappe.db.get_value(
		"File",
		file_name,
		[
			"file_url",
			"is_private",
			"s3_object_key",
			"attached_to_doctype",
			"attached_to_name",
			"attached_to_field",
		],
		as_dict=True,
		for_update=True,
	)
	if not file or file.is_private or not file.s3_object_key:
		return

	bucket = s3.get_bucket_of_public_url(file.file_url, file.s3_object_key)
	if not bucket:
		# For example, the URL of an old endpoint. Its bucket is unknown.
		return

	new_file_url = s3.get_public_file_url(bucket, file.s3_object_key)
	if new_file_url == file.file_url:
		return

	# Change file info without triggering any hooks, like file_upload_to_s3
	frappe.db.set_value("File", file_name, "file_url", new_file_url, update_modified=False)
	update_parent_file_urls(file, file.file_url, new_file_url)


def update_parent_file_urls(file, old_url, new_url):
	"""Change the parent's image and Attach fields, also in child tables, that have ``old_url``."""
	doctype, name = file.attached_to_doctype, file.attached_to_name
	if not (doctype and name and frappe.db.exists("DocType", doctype)):
		return

	meta = frappe.get_meta(doctype)
	if meta.is_virtual:
		return

	fieldnames = get_attach_fieldnames(meta)
	if meta.image_field and meta.has_field(meta.image_field):
		fieldnames.add(meta.image_field)
	for fieldname in fieldnames:
		if frappe.db.get_value(doctype, name, fieldname) == old_url:
			frappe.db.set_value(doctype, name, fieldname, new_url)

	for table_field in meta.get_table_fields():
		child_meta = frappe.get_meta(table_field.options)
		if child_meta.is_virtual:
			continue
		for fieldname in get_attach_fieldnames(child_meta):
			filters = {"parent": name, "parenttype": doctype, fieldname: old_url}
			frappe.db.set_value(table_field.options, filters, fieldname, new_url)


def get_attach_fieldnames(meta):
	return {df.fieldname for df in meta.get("fields", {"fieldtype": ["in", ["Attach", "Attach Image"]]})}


def protect_s3_fields(doc, method):
	"""Do not let users point a **File** at another S3 object (``validate`` doc event).

	Only this app sets ``s3_object_key`` and the S3 ``file_url``. It uses ``frappe.db.set_value``,
	which does not run this check.
	"""
	if doc.is_new():
		# The upload in after_insert sets the key. A copy of an S3 file (e.g. a Communication attachment)
		# gets the key of the File with the same file_url, never one the user sent. S3File.before_insert
		# has already checked that the user can read a private original.
		originals = frappe.get_all(
			"File",
			filters={"file_url": doc.file_url, "s3_object_key": ("is", "set")},
			fields=["file_url", "s3_object_key"],
		)
		# MariaDB matches file_url case-insensitively, but S3 keys are case-sensitive.
		doc.s3_object_key = next(
			(original.s3_object_key for original in originals if original.file_url == doc.file_url), None
		)
		return

	previous = doc.get_doc_before_save()
	key_changed = (doc.s3_object_key or None) != (previous.s3_object_key or None)
	url_changed = previous.s3_object_key and doc.file_url != previous.file_url
	if key_changed or url_changed:
		frappe.throw(_("You cannot change the S3 object of a file."), frappe.PermissionError)


def delete_from_cloud(doc, method):
	"""Delete the S3 object after commit, unless another **File** still uses it."""
	if not doc.get("s3_object_key"):
		return
	key = doc.s3_object_key
	file_url = doc.file_url

	def delete_unused_object():
		s3 = S3Operations()
		bucket = s3.get_bucket_of_file(file_url, key)
		# Copies of a file share its key, and so can files with a key from a custom s3_key_generator
		# (in one or both buckets).
		# Check the committed rows, because a replacement File can get the same key in the same request.
		other_file_urls = frappe.get_all("File", filters={"s3_object_key": key}, pluck="file_url")
		if bucket not in {s3.get_bucket_of_file(url, key) for url in other_file_urls}:
			s3.delete_from_s3(key, bucket)

	# Delete after commit, so a rollback cannot leave a File without its object.
	frappe.db.after_commit.add(delete_unused_object)


def update_privacy_in_cloud(doc, method):
	"""Make the S3 object of a **File** private or public when *Is Private* changes (``on_update``).

	Frappe moves only local files, so without this a public object stays readable at its old URL.
	"""
	if doc.flags.in_insert or not doc.s3_object_key or not doc.has_value_changed("is_private"):
		return

	key = doc.s3_object_key
	# Copies of a file share its object, and so can files with a key from a custom s3_key_generator.
	# Its ACL or bucket would then change for all of them.
	if frappe.db.exists("File", {"s3_object_key": key, "name": ["!=", doc.name]}):
		frappe.throw(_("This file shares its S3 object with other files, so you cannot change its privacy."))

	s3 = S3Operations()
	old_file_url = doc.file_url
	source_bucket = s3.get_bucket_of_file(old_file_url, key)
	target_bucket = s3.get_bucket(doc.is_private)

	# The callbacks below read the rows after commit or rollback, not the values of this save:
	# a second save in the same transaction can move the file back.
	def restore_acl():
		is_private = frappe.db.get_value("File", doc.name, "is_private")
		s3.S3_CLIENT.put_object_acl(
			Bucket=target_bucket, Key=key, ACL="private" if is_private else "public-read"
		)

	def delete_if_unused(bucket):
		file_urls = frappe.get_all("File", filters={"s3_object_key": key}, pluck="file_url")
		if bucket not in {s3.get_bucket_of_file(url, key) for url in file_urls}:
			s3.S3_CLIENT.delete_object(Bucket=bucket, Key=key)

	if source_bucket == target_bucket:
		new_acl = "private" if doc.is_private else "public-read"
		if s3.set_object_acl(target_bucket, key, new_acl):
			frappe.db.after_rollback.add(restore_acl)
	else:
		# The copy keeps content type and metadata, and gets the default (private) object ACL.
		s3.S3_CLIENT.copy({"Bucket": source_bucket, "Key": key}, target_bucket, key)
		frappe.db.after_rollback.add(partial(delete_if_unused, target_bucket))
		# Delete only after the commit, so a failed save cannot lose the file.
		frappe.db.after_commit.add(partial(delete_if_unused, source_bucket))

	file_url = s3.get_file_url(key, doc.is_private)
	doc.db_set("file_url", file_url, update_modified=False)
	update_parent_file_urls(doc, old_file_url, file_url)


@frappe.whitelist(methods=["POST"])
def move_to_s3(file_name: str):
	"""Queue the upload of a local **File** to S3 (button on the **File** form)."""
	doc = frappe.get_doc("File", file_name)
	doc.check_permission("write")
	if doc.s3_object_key or not doc.exists_on_disk():
		frappe.throw(_("This file is not stored locally."))
	if S3Operations().is_ignored_doctype(doc.attached_to_doctype or "File"):
		frappe.throw(_("Files attached to {0} are kept locally.").format(_(doc.attached_to_doctype)))

	enqueue_move_file(file_name, to_s3=True)


@frappe.whitelist(methods=["POST"])
def move_to_local(file_name: str):
	"""Queue the download of a **File** from S3 to local storage (button on the **File** form)."""
	doc = frappe.get_doc("File", file_name)
	doc.check_permission("write")
	if not doc.s3_object_key:
		frappe.throw(_("This file is not stored in S3."))

	enqueue_move_file(file_name, to_s3=False)


def enqueue_move_file(file_name, to_s3):
	job = enqueue(
		"frappe_s3_attachment.controller.run_move_file",
		queue="long",
		# shortcut: fixed one-hour limit, enough for ~1.5 GB at 0.5 MB/s; make it a setting if that fails
		timeout=3600,
		job_id=f"frappe_s3_attachment.move_file::{file_name}",
		deduplicate=True,
		file_name=file_name,
		to_s3=to_s3,
	)
	if not job:
		frappe.throw(_("This file is already being moved."))


def run_move_file(file_name, to_s3):
	"""Move a **File** between S3 and local storage, and tell the user (background job)."""
	doc = frappe.get_doc("File", file_name)
	target = _("S3") if to_s3 else _("Local Storage")
	progress = TransferProgress(doc, _("Moving {0} to {1}").format(doc.file_name, target))
	try:
		if to_s3:
			file_upload_to_s3(doc, "move_to_s3", progress)
		else:
			move_file_to_local(doc, progress)
	except Exception:
		frappe.msgprint(
			_("Could not move {0} to {1}. See the Error Log for details.").format(doc.file_name, target),
			indicator="red",
			realtime=True,
		)
		raise

	# A new modified timestamp makes the open File form reload itself.
	doc.db_set("modified_by", frappe.session.user, notify=True)
	frappe.msgprint(
		_("Moved {0} to {1}.").format(doc.file_name, target), indicator="green", alert=True, realtime=True
	)


class TransferProgress:
	"""boto3 transfer callback that shows a progress bar on the open **File** form."""

	def __init__(self, doc, title):
		self.doc = doc
		self.title = title
		self.done = 0
		self.last_percent = 0

	def __call__(self, bytes_amount):
		if not self.doc.file_size:
			return
		self.done += bytes_amount
		percent = min(100, int(self.done * 100 / self.doc.file_size))
		# Send at most ~20 updates, not one for every chunk.
		if percent >= self.last_percent + 5 or percent == 100:
			self.last_percent = percent
			frappe.publish_progress(percent, title=self.title, doctype="File", docname=self.doc.name)


def move_file_to_local(doc, callback=None):
	"""Download a **File** from S3 to local storage, then delete the S3 object."""
	key = doc.s3_object_key
	s3 = S3Operations()
	bucket = s3.get_bucket_of_file(doc.file_url, key)

	safe_file_name = re.sub(r"[/\\%?#]", "_", doc.file_name)
	local_file_name = generate_file_name(safe_file_name, is_private=doc.is_private)
	file_path = get_files_path(local_file_name, is_private=doc.is_private)
	# Streams to a temporary file and renames it at the end, so memory use stays small.
	s3.S3_CLIENT.download_file(
		bucket, key, file_path, Callback=callback, Config=TransferConfig(use_threads=False)
	)

	md5 = hashlib.md5(usedforsecurity=False)
	with open(file_path, "rb") as f:
		for chunk in iter(lambda: f.read(1024 * 1024), b""):
			md5.update(chunk)

	old_file_url = doc.file_url
	file_url = f"/private/files/{local_file_name}" if doc.is_private else f"/files/{local_file_name}"
	# Change file info without triggering any hooks, like file_upload_to_s3
	frappe.db.set_value(
		"File",
		doc.name,
		{"file_url": file_url, "s3_object_key": None, "content_hash": md5.hexdigest()},
		update_modified=False,
	)

	update_parent_file_urls(doc, old_file_url, file_url)

	# Commit before deleting the S3 object, so a failed commit cannot lose the file.
	frappe.db.commit()
	# Ignore "Delete file from cloud", but keep an object that another File still uses: copies of a
	# file share its key, and so can files with a key from a custom s3_key_generator (in one or both buckets).
	other_file_urls = frappe.get_all("File", filters={"s3_object_key": key}, pluck="file_url")
	other_buckets = {s3.get_bucket_of_file(url, key) for url in other_file_urls}
	if bucket not in other_buckets:
		try:
			s3.S3_CLIENT.delete_object(Bucket=bucket, Key=key)
		except ClientError:
			# The move is complete. The object left behind only uses storage, so log it and go on.
			frappe.log_error(
				title=_("Could not delete S3 object after moving file {0}").format(doc.name),
				reference_doctype="File",
				reference_name=doc.name,
			)


@frappe.whitelist(allow_guest=True, methods=["POST"])
def upload_start(
	file_name: str,
	file_size: int,
	doctype: str | None = None,
	docname: str | None = None,
	fieldname: str | None = None,
	folder: str | None = None,
	is_private: int = 1,
):
	"""Let the browser upload a file directly to S3 (step 1 of 2, if *Allow Direct Upload* is set).

	Does the checks of Frappe's ``upload_file`` and returns a presigned POST for a new object key,
	and a token for ``upload_complete``.
	"""
	s3 = S3Operations()
	if not s3.s3_settings_doc.allow_direct_upload:
		frappe.throw(_("Direct upload to S3 is not allowed."), frappe.PermissionError)

	ignore_permissions = check_upload_permission(doctype, docname)
	parent_doctype = doctype or "File"
	if s3.is_ignored_doctype(parent_doctype):
		frappe.throw(_("Files attached to {0} are kept locally.").format(_(parent_doctype)))

	file_size = cint(file_size)
	max_file_size = get_max_file_size()
	if file_size > max_file_size:
		frappe.throw(
			_("File size exceeded the maximum allowed size of {0} MB").format(max_file_size / 1048576),
			exc=MaxFileSizeReachedError,
		)

	is_private = cint(is_private)
	# The core checks of a File insert that must pass before the upload: the object is public at once.
	draft_file = frappe.new_doc(
		"File",
		file_name=file_name,
		is_private=is_private,
		attached_to_doctype=doctype,
		attached_to_name=docname,
	)
	draft_file.validate_file_extension()
	draft_file.enforce_public_file_restrictions()
	draft_file.validate_attachment_limit()
	content_type = mimetypes.guess_type(file_name)[0]
	user = frappe.session.user
	if (user == "Guest" or not frappe.get_lazy_doc("User", user).has_desk_access()) and (
		content_type not in ALLOWED_MIMETYPES
	):
		frappe.throw(_("You can only upload JPG, PNG, GIF, PDF, TXT, CSV or Microsoft documents."))

	key = s3.key_generator(file_name, parent_doctype, docname)
	# The POST stays valid after completion. It writes to a temporary (private) object, so a replay
	# cannot change the object of the File, for example make it public again. The random key cannot
	# overlap a permanent key, also not one from a custom s3_key_generator.
	upload_key = f"{DIRECT_UPLOAD_KEY_PREFIX}{secrets.token_hex(16)}"
	fields = {"Content-Type": content_type or "application/octet-stream"}
	conditions = [{name: value} for name, value in fields.items()]
	conditions.append(["content-length-range", file_size, file_size])
	presigned_post = s3.S3_CLIENT.generate_presigned_post(
		s3.get_bucket(is_private),
		upload_key,
		Fields=fields,
		Conditions=conditions,
		ExpiresIn=DIRECT_UPLOAD_EXPIRY,
	)

	token = secrets.token_urlsafe(32)
	pending_upload = {
		"user": user,
		"ignore_permissions": ignore_permissions,
		"key": key,
		"upload_key": upload_key,
		"bucket": s3.get_bucket(is_private),
		"file_url": s3.get_file_url(key, is_private),
		"file_size": file_size,
		"file_name": file_name,
		"is_private": is_private,
		"attached_to_doctype": doctype,
		"attached_to_name": docname,
		"attached_to_field": fieldname,
		"folder": folder,
	}
	frappe.cache.set_value(
		DIRECT_UPLOAD_CACHE_PREFIX + token, pending_upload, expires_in_sec=DIRECT_UPLOAD_EXPIRY
	)
	return {"url": presigned_post["url"], "fields": presigned_post["fields"], "token": token}


@frappe.whitelist(allow_guest=True, methods=["POST"])
def upload_complete(token: str):
	"""Create the **File** of a direct upload, after the browser has uploaded it to S3 (step 2 of 2).

	Accepts only the token from ``upload_start``, never an object key: otherwise a user could link the
	private object of another user to their own **File**, and read it through ``generate_file``.
	"""
	cache_key = DIRECT_UPLOAD_CACHE_PREFIX + token
	upload = frappe.cache.get_value(cache_key)
	if not upload or upload["user"] != frappe.session.user:
		raise frappe.PermissionError

	s3 = S3Operations()
	try:
		uploaded_object = s3.S3_CLIENT.head_object(Bucket=upload["bucket"], Key=upload["upload_key"])
	except ClientError:
		frappe.throw(_("The file is not in S3 yet. Upload it first."))
	if uploaded_object["ContentLength"] != upload["file_size"]:
		frappe.throw(_("The file in S3 does not have the announced size."))

	# Delete the token only now, so the browser can try again if it was too early.
	frappe.cache.delete_value(cache_key)

	# The copy keeps content type and metadata. Same ACL as upload_files_to_s3_with_key.
	copy_args = {}
	if not upload["is_private"] and not s3.PUBLIC_BUCKET:
		copy_args["ACL"] = "public-read"
	upload_object = {"Bucket": upload["bucket"], "Key": upload["upload_key"]}
	s3.S3_CLIENT.copy(upload_object, upload["bucket"], upload["key"], ExtraArgs=copy_args)

	def undo_copy():
		# A custom s3_key_generator can give the same key to another File. Same as undo_upload.
		other_file_urls = frappe.get_all("File", filters={"s3_object_key": upload["key"]}, pluck="file_url")
		other_buckets = {s3.get_bucket_of_file(url, upload["key"]) for url in other_file_urls}
		if upload["bucket"] not in other_buckets:
			try:
				s3.S3_CLIENT.delete_object(Bucket=upload["bucket"], Key=upload["key"])
			except Exception:
				# An error here stops the other rollback callbacks. The object left behind only uses storage.
				frappe.log_error(
					title=_("Could not delete S3 object {0}").format(upload["key"]), defer_insert=True
				)

	# Register before the next steps, so that a failure in them also deletes the permanent object.
	frappe.db.after_rollback.add(undo_copy)
	try:
		s3.S3_CLIENT.delete_object(**upload_object)
	except ClientError:
		# The temporary object only uses storage; do not let it block the upload.
		frappe.log_error(title=_("Could not delete S3 object {0}").format(upload_object["Key"]))

	# The S3 file URL makes this a remote file, so core does not look for it on disk and the
	# after_insert upload skips it.
	file_doc = frappe.get_doc(
		{
			"doctype": "File",
			"file_name": upload["file_name"],
			"file_url": upload["file_url"],
			"file_size": upload["file_size"],
			"is_private": upload["is_private"],
			"attached_to_doctype": upload["attached_to_doctype"],
			"attached_to_name": upload["attached_to_name"],
			"attached_to_field": upload["attached_to_field"],
			"folder": upload["folder"],
		}
	).insert(ignore_permissions=upload["ignore_permissions"])

	# protect_s3_fields drops the key of a new File, and core unquotes the file_url.
	# Change file info without triggering any hooks, like file_upload_to_s3.
	frappe.db.set_value(
		"File",
		file_doc.name,
		{"file_url": upload["file_url"], "s3_object_key": upload["key"]},
		update_modified=False,
	)
	file_doc.file_url = upload["file_url"]
	file_doc.s3_object_key = upload["key"]
	return file_doc


def check_upload_permission(doctype, docname):
	"""Do the permission checks of Frappe's ``upload_file``. Return whether to ignore permissions."""
	if frappe.session.user != "Guest":
		check_write_permission(doctype, docname)
		return False

	if not frappe.get_system_settings("allow_guests_to_upload_files"):
		raise frappe.PermissionError

	guest_allowed_docs = frappe.get_system_settings("allowed_doctypes_for_guest_uploads") or ""
	allowed_docs = [doc.strip() for doc in guest_allowed_docs.splitlines() if doc.strip()]
	if allowed_docs and doctype not in allowed_docs:
		frappe.throw(
			_("Guests are not allowed to upload files for {0} Doctype").format(doctype),
			frappe.PermissionError,
		)
	return True
