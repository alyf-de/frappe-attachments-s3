## Frappe S3 Attachment

Frappe app to make file upload automatically upload and read from S3.  
Maintained as a fork of [zerodha/frappe-attachments-s3](https://github.com/zerodha/frappe-attachments-s3) under [alyf-de/frappe-attachments-s3](https://github.com/alyf-de/frappe-attachments-s3).

The **v16** line supports Frappe v16 (Python 3.14+). It ships custom endpoint support (e.g. Hetzner), ASCII-safe filenames, permission-checked signed URLs, a dedicated **File** `s3_object_key` locator field with automatic install/migrate setup, and characterization and TDD tests.

#### Features

1. Upload both public and private files to S3.
2. Stream files from S3 when a file is viewed (private files use a time-limited signed URL).
3. Configure credentials and bucket settings from Desk (**S3 File Attachment** singleton): _Bucket Name_, _Access Key_, _Secret Key_ (stored as **Password**), _S3 Bucket Region Name_, optional _Endpoint URL_ for S3-compatible providers, _Folder Name_, and migration of existing files.
4. Delete objects in S3 when the **File** document is removed in Desk when _Delete file from cloud_ is enabled.
5. Files are stored under `{folder}/{year}/{month}/{day}/{doctype}/{random}{extension}` (see _Folder Name_).
6. Optional _Public Bucket Name_: public files go to this separate, publicly readable bucket without an object ACL, while the main bucket stays private. Use it for providers without object ACLs (e.g. Backblaze B2), where a single bucket is either fully public or fully private. If empty, public files go to _Bucket Name_ with a `public-read` ACL.
7. Exclude parent DocTypes from automatic S3 upload via the **S3 Ignored DocType Row** child table on **S3 File Attachment**; **Data Import** is listed there by default (patch **v0.2.1** backfills the row on migrate if missing; you may remove it to allow **Data Import** files on S3). **Bank Statement Import** is also listed by default if it exists, because it writes back to the file on disk. So are **Chart of Accounts Importer**, **Import Supplier Invoice**, **Package Import** and **Transaction Deletion Record**, which read their files from disk (install ERPNext before this app, or add the rows manually).
8. Optional proxy mode for buckets that browsers cannot reach, for example a bucket on a private network. See [Proxy mode](#proxy-mode).
9. When _Is Private_ changes on a **File** in S3, the object follows: with a _Public Bucket Name_, it moves to the other bucket; without one, its ACL changes between `private` and `public-read`. The _File URL_ changes accordingly.

#### Before you use it in production

- `bench backup --with-files` does not include files in S3. Turn on versioning or replication for the bucket.
- A restored copy of a site uses the same bucket. Change the credentials or the bucket, and turn off _Delete file from cloud_, before anyone deletes files there.
- _Migrate Existing Files_ updates image and Attach fields. It does not rewrite old URLs inside HTML, such as Text Editor content, Letter Heads and print formats.
- Private images in S3 are not embedded into PDFs or emails the way local private images are. Test your print formats.
- You cannot uninstall the app while files are in S3.
- **E2E Object Storage** ignores object ACLs. Set a _Public Bucket Name_ with public _Download_ access, or keep one private bucket and set _Download Mode_ to _Proxy_. With one bucket in _Redirect_ mode, visitors cannot open public files.

#### Direct upload from the browser

Files that are larger than the request size limit in front of Frappe cannot go through `upload_file`. With _Allow Direct Upload_ on **S3 File Attachment**, the browser can upload them directly to S3 with a presigned POST:

```js
const file_doc = await frappe_s3_attachment.upload(file, { doctype: "ToDo", docname: "abc123", is_private: 1 });
```

1. `upload_start` does the checks of `upload_file` (write permission on the document, guest uploads, _Allowed File Extensions_, _Max File Size_ in **System Settings**) and returns a presigned POST for one new, temporary object key. The POST is valid for one hour and accepts only the announced size and content type.
2. The browser uploads the file to S3.
3. `upload_complete` takes only the token from step 1, checks that the object exists, copies it to its permanent key, and creates the **File**. A replay of the POST writes only to the temporary key, so it cannot change the file.

The attach dialog in Desk does not use this. Call the helper from your own buttons or pages.

- The bucket needs a CORS rule that allows `POST` from the site's origin.
- Objects of uploads that do not complete stay in the bucket under `direct-upload/`. Add a lifecycle rule for this prefix if you need to remove them.
- Direct uploads are not optimized (for example image resizing).

#### Installation

1. `bench get-app https://github.com/alyf-de/frappe-attachments-s3 --branch version-16`
2. `bench install-app frappe_s3_attachment`

For Frappe v15, use the `version-15` branch. Release notes: [CHANGELOG.md](CHANGELOG.md).

#### Branches

- `develop`: default branch; upstream rebases and feature work land here first.
- `version-15`: stable branch for Frappe v15.
- `version-16`: stable branch for Frappe v16.

#### Changes vs upstream

Functional and maintenance differences from [zerodha/frappe-attachments-s3](https://github.com/zerodha/frappe-attachments-s3):

| Topic | Upstream behaviour | This fork |
| ----- | ------------------ | --------- |
| **S3-compatible endpoint** | Uses default AWS endpoints only. | **S3 File Attachment** includes an endpoint URL field; when set, it is passed to `boto3.client(..., endpoint_url=...)` with **path-style** addressing so providers such as **Hetzner Object Storage** work reliably. |
| **Non-ASCII filenames** | Raw names in S3 metadata / content-disposition can break uploads or downloads for some characters. | Object keys and metadata do not contain the file name; presigned `get_object` responses use RFC 5987 `filename*` for `ResponseContentDisposition` so original Unicode names round-trip in browsers. |
| **MIME / content type** | Uses **`python-magic`** (`magic.from_file`) to pick `ContentType` for the S3 upload. | Uses **`filetype`** (`filetype.guess`) with a `mimetypes.guess_type` fallback—no `libmagic` dependency and aligned with how newer Frappe versions sniff types. |
| **S3 object key storage** | Stored the S3 object key in the core **File** `content_hash` field, conflicting with Frappe's content-identity / dedupe semantics and risking column-length issues for long keys. | Stores the key in a dedicated **File** custom field `s3_object_key` (Data, length 255, read-only and visible in the Desk for audit, indexed with prefix 191 on MariaDB) ensured automatically on install/migrate; an idempotent backfill patch copies legacy values from `content_hash`. After upload, **File** `content_hash` is cleared so core duplicate detection does not apply to S3-backed rows (same practical outcome as for remote URLs; see [issue #12](https://github.com/alyf-de/frappe-attachments-s3/issues/12)). |
| **`generate_file` (signed URL)** | Any authenticated caller could request a presigned URL if they knew or guessed the object key (key stored in **File** `content_hash`). | Resolves the private **File** rows by `s3_object_key` and redirects if the user can read any of them (copies of a file, e.g. **Communication** attachments, share its key); an unknown key raises **Permission Error** (403), the same as a denied read. Users cannot set `s3_object_key`, or change the `file_url` of an S3 file, through the document API. |
| **Ignored DocTypes** | Effectively a fixed skip list (e.g. **Data Import**). | Child table **S3 Ignored DocType Row** on the singleton; **Data Import** is seeded by default and can be removed if you want those files on S3. |
| **Upload hook exposure** | `file_upload_to_s3` was whitelisted like other helpers. | Hook is **not** whitelisted; only intentional API entry points (e.g. `generate_file`, `migrate_existing_files`) remain exposed. |
| **Migrate existing files** | Runs synchronously in the HTTP request when the Desk button is clicked (page reload on success). | Queued on the **long** RQ worker with deduplication and an **RQ Job** link in Desk; configurable _Timeout for Migration Job_; candidate scan skips **File** rows that already have `s3_object_key`. Requires `bench worker --queue long`. Local disk files are removed only after a successful DB commit. |
| **File folder after S3 upload** | Post-upload SQL sets **File** `folder` and `old_parent` to `"Home/Attachments"`. | Post-upload SQL updates only `file_url`, `s3_object_key`, and clears `content_hash`, preserving the existing **File** folder tree (including migrated files). |
| **Credentials** | Typical upstream installs used plain **Data** for secrets. | _Secret Key_ uses **Password**; reads use `get_password`. |
| **Quality / CI** | Minimal upstream tooling. | Ruff, pre-commit, Semgrep (Frappe rules), commitlint, GitHub Actions server tests (`bench run-tests` with MariaDB/Redis), vulnerable-dependency check (`pip-audit`), CodeQL, Dependabot. |
| **Object key generation (`key_generator`)** | ``s3_key_generator`` hook wrapped in a bare ``except`` (silent failure); dead ``doc_path`` branch; hook return normalized with ``lstrip("/").rstrip("/")`` only. | Hook errors log via ``frappe.logger("frappe_s3_attachment").error(..., exc_info=True)`` then fall back to the default key; dead ``doc_path`` path removed; hook return normalized with ``frappe.cstr`` and ``strip("/")``; falsy or slash-only hook results log a **warning** and fall back; hook keys are **not** passed through ``strip_special_chars`` (the site hook owns key shape). |

**Git anchors** (rebases and whitespace-heavy diffs):

- ALYF CI baseline: `2274ea1` — `chore(ci): adopt ALYF baseline configuration`
- One-time format pass (compare semantics after this point): `b595155` — `chore: apply ruff format and lint to upstream baseline`

```bash
git diff b595155..HEAD -- path/to/file.py
```

**Current release**: [`v0.2.2`](https://github.com/alyf-de/frappe-attachments-s3/releases/tag/v0.2.2) — see [CHANGELOG.md](CHANGELOG.md).

#### Known limitations

These match upstream unless noted; further hardening is tracked as follow-up work, not regressions introduced only in this fork:

- **Duplicate uploads**: S3-managed **File** rows intentionally keep `content_hash` empty after upload so Frappe does not deduplicate against them (aligned with remote-file behaviour and [issue #12](https://github.com/alyf-de/frappe-attachments-s3/issues/12)). Handling duplication for remote resources would require adaptions to the core File DocType and is currently considered out of scope for this app. 
- **Privacy of shared objects** (this fork): if several **File** rows use the same S3 object (copies of a file, e.g. **Communication** attachments, or files with a key from a custom `s3_key_generator`), changing _Is Private_ on one of them is rejected.
- **Privacy change is not atomic** (this fork): S3 is changed during the save; a rollback reverts the S3 change. If removing the old public copy fails after the commit, the old public URL stays readable and an error is shown; make the file public and private again to retry. A rollback after a change to public can expose the contents briefly, to readers who already know the object key.

Optional automation backlog: v16 compatibility audit (test base classes, explicit **boto3** pin).

#### MinIO integration tests

The tests read their settings from environment variables, not from **S3 File Attachment**. To use the same MinIO from Desk, enter `http://127.0.0.1:9000` as _Endpoint URL_. **S3 File Attachment** accepts `http://` only for `localhost`, `127.0.0.1` and `::1`.

The integration suite in `frappe_s3_attachment/tests/test_minio_integration.py` is opt-in and runs only when `RUN_MINIO_INTEGRATION_TESTS=1`.

Start a local MinIO instance:

```bash
docker run --rm -d \
  --name frappe-s3-minio \
  -p 9000:9000 \
  -e MINIO_ROOT_USER=minioadmin \
  -e MINIO_ROOT_PASSWORD=minioadmin \
  chainguard/minio:latest \
  server /data --address ":9000"
```

Run tests with MinIO enabled:

```bash
export RUN_MINIO_INTEGRATION_TESTS=1
export FRAPPE_S3_ATTACHMENT_MINIO_ENDPOINT="http://127.0.0.1:9000"
export FRAPPE_S3_ATTACHMENT_MINIO_ACCESS_KEY="minioadmin"
export FRAPPE_S3_ATTACHMENT_MINIO_SECRET_KEY="minioadmin"
export FRAPPE_S3_ATTACHMENT_MINIO_BUCKET="frappe-s3-attachment-test"
export FRAPPE_S3_ATTACHMENT_MINIO_REGION="us-east-1"
bench --site <site> run-tests --app frappe_s3_attachment
```

When `RUN_MINIO_INTEGRATION_TESTS` is unset (or not `"1"`), these tests are skipped and the standard mocked suite still runs.

#### Hetzner Object Storage

1. Create a bucket and access keys in your Hetzner Cloud project.
2. In **S3 File Attachment**, set _Endpoint URL_ to `https://<location>.your-objectstorage.com` (for example `fsn1`, `nbg1`, or `hel1`).
3. Set _S3 Bucket Region Name_ to the corresponding region/location code you use with Hetzner.
4. **Public** attachments rely on per-object `ACL: public-read` (existing upstream behaviour). Ensure your project allows object ACLs for public reads if you need **Public** files; bucket policy alone may not be enough.

#### Desk configuration

1. Open the **S3 File Attachment** single.
2. Enter _Bucket Name_, _Access Key_, _Secret Key_, _S3 Bucket Region Name_, optional _Endpoint URL_ (must be `https://` if set, except `http://` on `localhost`, `127.0.0.1` or `::1` for local development, or if all buckets use [proxy mode](#proxy-mode)), and _Folder Name_ as needed. _Folder Name_ is the default prefix inside the bucket for generated keys.
3. Use _Migrate Existing Files_ to queue upload of local files still under `sites/<site>/public` and `private` into the bucket. Migration runs on the **long** RQ worker (`bench worker --queue long`); track progress via the linked **RQ Job**. Set _Timeout for Migration Job_ (seconds) on large sites; re-run if the job times out before all files are uploaded.
4. _Delete file from cloud_ is enabled by default: deleting a **File** also deletes its S3 object, unless another **File** still uses it. If you turn it off, deleted files stay in the bucket, so for an erasure request (for example GDPR) you must delete the object manually.
   - The credentials need `s3:DeleteObject`. Without it, the object stays in the bucket and the error is logged.
   - If bucket versioning is on, a delete only adds a delete marker. Add a lifecycle rule that removes old versions.

If _Access Key_ and _Secret Key_ are empty, the app shows an error. To use the boto3 default credentials instead (environment variables, `~/.aws`, instance profile), set `s3_use_default_credentials` in the site config:

```bash
bench --site <site> set-config -p s3_use_default_credentials 1
```

The default credentials belong to the host, so all sites on the bench share them. Enable this only for sites that may use them.

#### Proxy mode

By default, browsers download files directly from S3 ("Redirect"): public files have the S3 URL, and private files redirect to a presigned URL after the permission check. S3 also serves Range requests, so video seeking works.

If browsers cannot reach the bucket, set _Download Mode_ to "Proxy". Frappe then streams each download from S3:

- Private files keep their URL. `generate_file` checks the permissions, then streams the file.
- Public files get a Frappe URL, `/api/method/frappe_s3_attachment.controller.download_public_file?bucket=...&key=...`. Guests can open it.
- _Public Download Mode_ sets the mode of the _Public Bucket Name_. If _Public Bucket Name_ is empty, public and private files use _Download Mode_.
- If all buckets use proxy mode, _S3 Endpoint URL_ accepts `http://`, for example `http://minio:9000`.
- Browsers can cache a download for one hour. Shared caches, for example a CDN, can also cache public files. A file that you delete or make private can stay in these caches until the hour ends.

When you change a mode, a background job on the **long** queue changes the _File URL_ of the public S3 files. It also changes the parent's image field (for example _User Image_) and the Attach field that the file was uploaded to (for example _Banner Image_ in **Website Settings**). Other copies of the old URL stay, for example in Text Editor content, emails and print formats. The proxy URL also works in "Redirect" mode, so these copies keep working after a change back from "Proxy" to "Redirect". Wait for the job to complete before you change the mode again.

Limits of proxy mode:

- Each download holds a gunicorn worker for the full transfer.
- No Range requests. Video seeking does not work, Safari (macOS and iOS) does not play videos, and an interrupted download starts again from the beginning.
- All bytes go through the Frappe server. Users far from the server's region get slower downloads than from S3 or a CDN.
- Uploads go through Frappe in both modes, so the request size limit in front of Frappe applies.

#### Custom S3 object keys (`s3_key_generator`)

To replace the default `{folder}/{year}/{month}/{day}/{doctype}/{random}{extension}` layout, register Frappe’s **`s3_key_generator`** hook in your custom app’s `hooks.py` (only the **first** dotted path in the merged hook list is used):

```python
# hooks.py (your app)
s3_key_generator = ["my_app.s3_keys.build_object_key"]
```

```python
# my_app/s3_keys.py
def build_object_key(file_name, parent_doctype, parent_name):
	# Return a non-empty str (or str-like value); leading/trailing "/" are stripped for you.
	# Return None or "" to defer to the built-in layout from frappe_s3_attachment (warning logged).
	return f"my-prefix/{parent_doctype}/{parent_name}/{file_name}"
```

- **Contract:** Your callable is invoked with keyword arguments ``file_name``, ``parent_doctype``, and ``parent_name`` (same names the controller passes). Define matching parameter names (or ``**kwargs``). Return a **valid S3 key** (UTF-8 string; no leading slash). The implementation does **not** run the default path’s `strip_special_chars` on hook output—you own delimiter safety and character choices.
- **Privacy:** The default key does not contain the file name, because file names often contain personal data. If your key contains the file name, everyone who can list the bucket or read the storage logs sees it.
- **Uniqueness:** Return a unique key for each **File**. If several **File** rows share a key, read permission on any one of them gives access to the object, and a new upload with the same key overwrites the object of the other rows.
- **Fallback:** Uncaught exceptions are logged at **error** level with a traceback, then the built-in layout is used. A falsy return, or a value that is empty after stripping slashes, logs a **warning** and falls back to the built-in layout.

#### License

MIT
