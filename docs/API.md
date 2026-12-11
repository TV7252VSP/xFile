# xFile Transfer API v3

**Status:** implemented in `source/app/app.py` + `source/app/web/index.html`,
verified by local test runs on 2026-11-27, all green: Flask suite 47 tests
(`source/app/tests/`: 31 date/device, 2 real-90-MiB end-to-end, 7
server fixes, 7 Task transfer, including a real 90 MiB end-to-end
test); Node DeviceID suite 104 checks (`test_device_id.js`); iOS v9
cloud mock 79 checks (`cloud-test/mock-v9.js`). A CI workflow exists
(`.github/workflows/xfile-source-checks.yml`); its run result on the
current commit has not been verified yet. No production deployment is
implied by this document.

**Supersedes:** the retired Transfer Batch protocol (8 MiB chunks, 10 units
per Batch, 100 MB Batch cap, 50-file limit). All legacy Batch endpoints
return **410 Gone**. The R7 TRANSFER-API-V2 / SHORTCUT-API documents
describe that retired protocol and must not be used for v3.

## 1. Protocol in one paragraph

One Task is one continuous byte stream: the client's selected files, in
selection order, concatenated and cut into fixed 90 MiB chunks. A chunk
may span a file boundary. The server stores each chunk once, keyed by
index, verifies its SHA-256 against the client's `X-Chunk-SHA256`, and on
`complete` reassembles every original file from the chunk stream, checks
each file's size and SHA-256, and publishes the whole Task atomically —
all files succeed, or none is published. There is no fixed file-count
limit. A Task larger than 2 GiB is refused at creation.

## 2. Constants and limit chain

| Constant | Value | Enforced by |
|---|---:|---|
| Chunk size (`CHUNK_SIZE_BYTES`) | 94,371,840 bytes (90 MiB) | server + clients, fixed |
| Task total (`TASK_MAX_BYTES`) | 2,147,483,648 bytes (exact 2 GiB) | server at creation (413) |
| Single HTTP request (`HTTP_MAX_REQUEST_BYTES`) | 100,000,000 bytes (decimal 100 MB) | Flask `MAX_CONTENT_LENGTH` |
| Task metadata request (`TASK_METADATA_MAX_BYTES`) | 4 MiB | server at creation (413) |
| Chunk payload headroom under the request cap | 5,628,160 bytes | raw PUT only; any envelope overhead eats into it |

Four-layer request ceiling (outermost first):

1. Cloudflare free plan: 100 MB request body, upload only (downloads have
   no 100 MB limit).
2. Nginx: `client_max_body_size 120m` (see `nginx/xfile.conf`) — deliberately
   above the Flask cap so Flask returns the JSON 413, not an nginx HTML 413.
3. Flask: 100,000,000 bytes.
4. Chunk: 94,371,840 bytes.

A chunk PUT with no `Content-Length` (chunked transfer encoding) is
rejected with 413: the server must know the exact length before writing.

## 3. Auth model

- **Shared Nginx Basic Auth** (same credential group as wph) at the
  reverse proxy. See `nginx/xfile.conf`.
- Flask has **no app-layer auth by design**. The Flask port must never be
  exposed directly; only the proxy may reach it. Anyone who can reach the
  Flask port directly bypasses auth — that is a deployment constraint, not
  a code gap.
- Never commit a credential, password, or password hash. The htpasswd
  file lives on the server only.
- **iOS credentials:** stored in the iOS Keychain and passed via Shortcut
  directives (`Base-URL:`, `Authorization:`). (The old `Folder-ID:`
  directive is ignored now: v3 Task creation takes no `folder_id`,
  see §8.) Credentials must never appear in Scriptable script source
  or in GitHub.
- **Web:** relies on the browser's Basic Auth session against the proxy;
  the page sends no credential itself.

## 4. Endpoints

All JSON bodies are `application/json` unless stated. Errors are
`{"error": "..."}` plus, where noted, extra fields.

### `GET /` — Web UI

Serves `web/index.html`. `GET /favicon.svg` serves the icon.

### `GET /health`

`{"status": "ok", "used_bytes", "capacity_bytes", "remaining_bytes",
"folders", "files"}`. Also triggers expired-version cleanup (lazy).

### `GET /api/state?folder_id=<id>`

Folder listing (default `root`). 404 if the folder does not exist.
Returns the folder, breadcrumbs, child folders, file versions (each with
`download_url: /files/<version_id>`), limits from `config.json`, and
storage usage.

### `POST /api/folders` — create folder (201, 409 if it exists)

Body: `{"parent_id": "root", "name": "Photos"}`. Creating folders under
root is always allowed.

### `POST /api/folders/ensure` — find-or-create folder (200/201)

Body: `{"parent_id": "root", "name": "Photos"}`. Idempotent; returns the
folder id either way.

### `POST /upload` — legacy single-file upload (201)

Multipart form, field `file` (singular), plus `folder_id`. Kept for old
clients; the Web UI no longer uses it (it uses the Task protocol).

- File upload to the **root folder is banned, server-enforced: 403**.
  Create or choose a subfolder first.
- Capacity is pre-checked **before any byte is written**: if the declared
  request size plus current usage exceeds total capacity, 507 with no
  object written. Requests without `Content-Length` keep the streaming
  checks (single-file limit 413 during streaming, capacity re-checked at
  commit).
- Duplicate content (same SHA-256 in the same folder) returns 200 with
  `"duplicate": true` and refreshes expiry instead of storing twice.

### `GET /files/<version_id>` — download (200 / 206 / 404)

`version_id` is the version id from `download_url`. Supports `Range`
(`Accept-Ranges: bytes`); a satisfiable range returns 206 with
`Content-Range`. Served as an attachment with the original filename.
404 for unknown or malformed ids, or a version whose object is missing.

### `DELETE /api/items` — delete file versions (200)

Body: `{"version_ids": ["<id>", ...]}`. Removes those versions; a logical
file with no versions left is removed too, and unreferenced objects are
deleted. Response: `{"removed_versions", "removed_files",
"missing_version_ids"}`. Unknown ids are reported in
`missing_version_ids` and do not fail the request (delete is idempotent).
400 for a missing/empty/non-array `version_ids`.

### `DELETE /api/folders/<folder_id>` — delete folder (200)

Deletes the folder, all its subfolders, and every file inside them.
Response: `{"removed_files", "removed_folders"}`. 400 for `root` (the root
folder cannot be deleted), 404 for an unknown folder.

### `POST /api/tasks` — create Task v3 (201)

Body: `{"device_id": "<id>", "device_kind": "web"|"ios",
"device_name": "<name>", "files": [{"name", "size"}, ...]}` (see §7).
Files keep selection order; duplicate names (case-insensitive) are
disambiguated with ` (2)`, ` (3)`, …. Response: the Task (id, status
`UPLOADING`, `chunk_size_bytes`, `chunks` with per-chunk `segments`
mapping chunk bytes to `{file_id, file_offset, chunk_offset, size}`),
plus `task_max_bytes` and `http_max_request_bytes`. The Task also
carries `device` (the §7 device info recorded at creation).

- **A valid `device_id` is REQUIRED.** No `device_id`, an empty
  `device_id`, or a malformed `device_id` → **400**. The server
  derives the upload folder from the `device_id` (see §7) and writes
  it into the Task as `folder_id`.
- **Clients must not specify `folder_id`.** ANY client-specified
  `folder_id` — root OR non-root — → **400** (see §8). Root is never
  an upload target.
- `device_kind` is optional: `"web"` requires a 64-character
  lowercase hex SHA-256 `device_id`; `"ios"` requires a UUID
  `device_id` (either case, normalized to lowercase). When
  `device_kind` is absent the server infers it from the format; a
  `device_id` matching neither format (garbage, a device NAME, a
  non-hex 64-char string, an uppercase hex hash) → **400**. A
  `device_kind` that does not match the `device_id` format → **400**.
- An optional `device_name` may be sent with a `device_id`: for a Web
  (hash) device, when the device is still unnamed it binds at
  creation (renamed before the first upload), so the rename popup
  never asks again; for an already-named Web device it is ignored.
  For an iOS (UUID) device it is the display name — it binds at
  creation for a new device and updates the entry's display name when
  it changes (a renamed iPhone keeps the same UUID/entry). Non-string
  or over-100-character `device_name`: **400**; empty string counts
  as absent. Without a `device_id`, `device_name` is ignored (and the
  request itself is already a 400 for the missing `device_id`).
- Total over 2 GiB: **413** (server-side; this is independent of the
  client's end-removal of over-limit files).
- Metadata body over 4 MiB: **413**.
- Empty file list: **400**.
- Invalid `device_id` (non-string, empty, over 128 chars): **400**.
- Creation reserves capacity (object usage + active Task reservations +
  2× total + 64 MiB physical headroom); insufficient capacity: **507**.

### `GET /api/tasks/<task_id>` — Task status (200)

`{"task": {id, status, folder_id, device, file_count, total_bytes,
received_bytes, progress, files, chunks}}`. `device` is the §7 device
info recorded at creation, or null. Status is `UPLOADING`,
`ASSEMBLING`, `COMPLETED`, or `FAILED`. Unknown id: 404. A Task created
under a retired schema: 409.

### `PUT /api/tasks/<task_id>/chunks/<index>` — upload one chunk (201 / 200)

Raw `application/octet-stream` body of exactly the planned chunk size.
Header `X-Chunk-SHA256` (lowercase hex) is **required**.

- 201 first receipt, 200 `{"duplicate": true}` for an idempotent replay
  with identical bytes (the server re-streams and re-hashes every replay;
  same digest → 200, different bytes → 409).
- Missing/invalid digest: 400. Digest mismatch: 422. Wrong length: 400.
  Unknown chunk index: 404. Task not accepting chunks: 409. Body over
  the HTTP cap or without `Content-Length`: 413.

### `POST /api/tasks/<task_id>/complete` — reassemble + publish (201)

Requires all chunks received (else 409). Re-verifies every chunk's size
and SHA-256, reassembles each file from the chunk stream, verifies each
file's size and SHA-256, then publishes all files in one metadata commit.
Already completed: 200 with the stored results. Assembly failure leaves
the Task `UPLOADING` (resumable); commit failure (e.g. capacity) returns
500/507 and publishes nothing — a failed `complete` never publishes a
partial Task. On success the Task's `device` object carries
`completed_uploads` and `first_completed` (true only when this was the
device's first completed upload — see §7); a duplicate `complete` for an
already-completed Task does not count again, and its response reports
`first_completed: false` (a replay is not a first-completion event)
while the stored Task keeps its historical `first_completed` value.

### `GET /api/devices/<device_id>` — device lookup (200 / 404)

Returns `{"device": {device_id, device_kind, name, named,
completed_uploads, updated_at}}` for a known device, 404 for an
unknown one. `name` is
null and `named` is false while a Web (hash) device is unnamed. The
Web client uses this on page load to sync its display name from the
server registry (e.g. renamed in another browser). The DeviceID hash
is recomputed fresh on every upload, so the registry is the only
binding.

### `POST /api/devices/rename` — rename device + its date subdirs (200)

Body: `{"device_id": "<id>", "name": "家里"}`. Updates the registry
name and renames the device's subdir inside **every** existing date
dir (bounded: cleanup keeps at most ~7 days of them). If the name is
already taken in some date dir by another device's folder, the name
itself is disambiguated with ` (2)`, … so the registry name and the
directory name stay identical everywhere. The response carries
`"renamed_folders": [{date, folder_id, name}, …]`. Empty or
over-100-character names: 400. Unknown device: 404 (e.g. renamed
before the first upload — the name is then bound at Task creation
instead, for iOS, or offered once after the first completed upload,
for Web).

### Retired endpoints (410 Gone)

`POST /api/tasks` (legacy shape), `GET /api/tasks/<id>` (legacy),
`PUT /api/tasks/<id>/batches/<batch>/files/<file>/chunks/<n>` — all 410
with a message pointing at the v3 protocol.

## 5. Error codes

| Code | Meaning |
|---:|---|
| 200 | OK (duplicate chunk, duplicate upload, already completed, delete) |
| 201 | Created (folder, Task, chunk, published Task) |
| 400 | Bad request (invalid JSON, bad ids, empty file list, root folder delete) |
| 403 | Forbidden by policy (file upload to the root folder) |
| 404 | Not found (folder, file version, Task, chunk) |
| 409 | Conflict (folder exists, chunk bytes differ, Task not resumable/completable) |
| 410 | Gone (retired Batch API) |
| 413 | Over a size cap (chunk/request/metadata/Task total) |
| 422 | Chunk SHA-256 does not match `X-Chunk-SHA256` |
| 500 | Server failure (assembly/integrity/commit) — Task stays resumable |
| 507 | Insufficient storage capacity |

Note: a request over Flask's `MAX_CONTENT_LENGTH` is rejected by the
HTTP layer before the view runs and returns an **HTML** 413, not JSON.
Clients must parse error bodies by `Content-Type` (the Web client does).

## 6. Resume and retry rules (clients)

- A chunk is identified by `(task_id, index)`; re-PUT with identical
  bytes is a no-op success (200). Re-PUT with different bytes is 409:
  never silently overwrite a received chunk.
- On resume, the client must re-hash the local bytes for every already
  received chunk and compare with the server's stored digest; a mismatch
  means the local selection changed — stop, do not mix old and new files
  into one Task.
- Retry only network failures and 429/5xx. **Do not retry 400/403/404/
  409/410/413/422** — the same request cannot succeed.
- If the selection total exceeds 2 GiB, remove whole files from the end
  of the selection order until it fits, and tell the user which files
  were not sent. Never truncate a file.

## 7. Date/device upload flow (2026-11-27, supersedes the root-level device-folder design)

Uploads go to **root/\<YYYY-MM-DD\>/\<device\>/**. The date is the
**Asia/Shanghai** calendar date (the VPS runs on UTC; the server
computes the date in `Asia/Shanghai`, never server local time). The
date dir is created lazily on Task creation when missing; the device
subdir under it is created lazily at the same time. Folders are never
created on page load — only when a Task is created (a file actually
arrives).

**DeviceID — what the client sends with the Task (`device_id` +
`device_kind`):**

- **iOS (v9):** a UUID, generated ONCE by the script (`UUID.string()`)
  and stored in the Scriptable Keychain under `"xfile-device-id"`,
  read back on every run and sent as `device_id` with
  `device_kind: "ios"`. Scriptable's Device class exposes name/model/
  systemVersion etc. but NO stable device identifier, and
  `UUID.string()` is a random generator, not a device ID — so without
  the Keychain store the device would get a new identity on every run.
  The human device name (from the Shortcut: "Get Device Details" →
  Device Name, passed as a `Device-Name: <name>` plain-text directive,
  or `xfile-device-name` in the Keychain) is sent separately as
  `device_name` and is only the display/folder name. A device NAME
  must never be used as `device_id`: two iPhones with the same name
  would merge into one registry entry and one folder. If no name is
  supplied, the UUID is still sent and the server files the upload
  under root/\<today\>/未命名设备/ (uniquified). The folder name is
  never a raw UUID. A renamed iPhone keeps the same UUID (same
  registry entry); deleting the Keychain entry creates a new identity.
  The device name is resolved in priority order: the Shortcut-provided
  name (`Device-Name:` line / `xfile-device-name` Keychain), then the
  device's own name (`Device.name()`), then the default "未命名设备".
  **Keychain lifecycle + recovery** (`getOrCreateDeviceId`, v9):
  (1) a valid UUID is present → reuse it, every run; (2) absent →
  first-time init: generate, store, read back and verify before the
  first upload; (3) present but MALFORMED → the script STOPS
  (fail-closed) and uploads nothing — a corrupt value is never
  auto-regenerated, because silently minting a new identity would
  split the device's history across two registry entries with no way
  back; fix it by deleting the Keychain entry (or setting a known-good
  UUID) and re-running; rebuilding starts a new identity and the old
  directories stay under the old identity — no auto-migration, no
  auto-merge; (4) the user explicitly chooses "rebuild identity" →
  delete the Keychain entry and re-run; the new UUID starts a new
  registry entry and the old history stays under the old identity;
  (5) merging two identities server-side is a separate controlled
  operation, never done by sending an old `device_id`; (6) a Keychain
  READ/WRITE EXCEPTION (contains/get/set throwing) → the script
  STOPS with a retry-allowed error: an exception is never treated as
  "no stored identity" and the stored value is never deleted or
  overwritten on an error path — retry later with the same stored
  identity intact. No migration is needed: no production iOS data
  exists.
- **Web:** a SHA-256 hash of six cross-browser, hardware-bound
  signals plus one fixed field, sent with `device_kind: "web"` —
  (1) GPU model parsed out of the WebGL renderer string (the raw
  string format differs per browser, so only the model name is
  hashed); (2) `hardwareConcurrency`; (3) `deviceMemory`, or
  `"unknown"` when the browser does not expose it; (4) the screen
  field, fixed to `"not-used"` — see below; (5) `maxTouchPoints`;
  (6) font-set hash (a fixed probe set of 38 fonts measured against
  generic fallbacks); (7) platform + timezone. No Canvas/Audio
  fingerprint (engine-bound: differs across browsers on the same
  machine). No OS hostname detection anywhere. The hash is computed
  **FRESH on every upload** (every Task creation) and is **NEVER
  stored on the client** — no localStorage key, no cache. The same
  machine yields the same hash because the six signals are the
  same; the server registry (hash → name) is the permanent binding:
  once a name is entered it binds hash → name forever, and every
  later upload with the same hash resolves to the same named folder.
  The hash is **not a credential** — it only maps a browser to a
  device folder.
  The hash is SHA-256 in every context: the input string is encoded
  exactly once with `TextEncoder` to UTF-8 bytes, and the SAME bytes
  go to `crypto.subtle` and to the pure-JS fallback
  (`sha256HexBytes` in the device slice) — one encoding, two paths,
  so the paths cannot diverge on non-ASCII input. No Unicode NFC
  normalization is applied. When `crypto.subtle` is absent
  (non-secure context) the same SHA-256 is computed by the pure-JS
  implementation ported from the iOS v9 script. There is no weaker
  hash fallback — the old FNV-1a fallback was deleted in fix round
  2, and `test_device_id.js` asserts both paths produce the
  identical hash for the same input (including Chinese, emoji,
  combining characters, a lone surrogate, and the SHA-256 padding
  bounmyphonees) and match independent standard SHA-256 test vectors.

  **Screen attributes do not participate in the DeviceID at all
  (fix round 3).** Every screen attribute can change without the
  machine changing: dragging the window between monitors,
  plugging/unplugging a display, changing resolution — and page
  zoom, via `devicePixelRatio`. Any of those would mint a phantom
  device and a second rename popup for the same machine, so the
  screen field in the hashed input is the fixed string
  `"not-used"` and the page does not read `window.screen` at all:
  no `primaryScreenValue`, no left/top gate, no `isExtended`
  check, no `availLeft`/`availTop` read. Stability beats
  discrimination: the other six signals still distinguish the
  machines this tool is used on. The hash inputs are FROZEN after
  deployment — changing them would re-hash every browser into a
  new device. Nothing is deployed yet (2026-11-27), so removing
  the screen signal now needs no migration; after the first
  deployment the inputs must not change without an explicit
  migration plan.

**Server resolution (`POST /api/tasks` with `device_id`):**

- The registry in `metadata.json` is `devices: [{device_id,
  device_kind, name, completed_uploads, updated_at}]` — it holds the
  device kind (`"ios"`/`"web"`), the display name, and the
  completed-upload count; folder paths are derived as
  root/\<date\>/\<name-or-hash\>, never stored. `created_at` is the
  record-creation time; `updated_at` is the record's
  LAST-MODIFICATION time (bumped on Task creation, on complete, and
  on rename) — NOT a last-activity timestamp: a rename refreshes it
  without any upload happening. The registry is retained with no
  auto-cleanup yet; if a future inactivity-based cleanup is ever
  needed, `last_seen` must be re-added and updated ONLY on
  successful upload completion (never on rename or other management
  ops). A future disable/manual-delete is out of scope.
- A 64-hex `device_id` (Web hash, `device_kind: "web"`) is looked up
  in the registry: if named, the name is the dir name; if unnamed,
  the hash itself is the dir name for now and the device is marked
  unnamed (needs rename). An optional `device_name` sent with the
  Task binds at creation when the device is still unnamed (renamed
  before the first upload); for an already-named device it is ignored
  and the registry wins.
- A UUID `device_id` (iOS, `device_kind: "ios"`) is looked up by the
  UUID (normalized lowercase): the display name comes from
  `device_name`, or the default "未命名设备" (uniquified) when absent,
  and the display name — never the UUID — is the dir name. A
  `device_name` sent for a known UUID updates that entry's display
  name (a renamed iPhone keeps the same entry). Display names are
  made unique against ALL registry names (disambiguated with
  ` (2)`, …) so two devices can never share one folder — folder
  existence alone is not the test, because a device's folders may
  have been cleaned up while its registry entry lives on. A
  `device_id` matching neither format is rejected with **400**.
- Display names are unique across the registry: renaming (via
  `/api/devices/rename`) disambiguates against every other device's
  registry name as well as against existing folders, so the registry
  name and the directory name stay identical everywhere.
- The resolved folder — never root — becomes the Task's `folder_id`,
  and the Task carries `device: {device_id, device_kind, name, named,
  date, dir_name, completed_uploads, first_completed}` so the client
  knows whether the device is unnamed and how many uploads it
  completed. `first_completed` is false at creation; it is set when
  the Task actually completes (see Rename below).
- **No `device_id`:** not possible — v3 Task creation requires one
  (§4, §8). The old REQ/R6 `device_name` routing (server finds a
  same-name folder by name alone) stays abolished.

**Rename (Web, hash devices):** the server tracks per-device
completed-upload count. On the FIRST completed upload of a device,
the complete response carries `device.first_completed = true`; on
every later completed upload it is false. The Web client shows the
rename popup ("给这台设备起个名字") only when the device is unnamed
AND `first_completed` is true — exactly once per device. Dismissing
("暂不改名") never asks again for that device: the server-side
count, not client storage, enforces the "once". Saving posts `POST
/api/devices/rename {device_id, name}`; the server updates the
registry and renames the device subdir in ALL existing date dirs; the
client also stores the name in localStorage. The device name can
still be changed at any time by clicking the device-name label on the
page (same rename endpoint). Name validation: empty or
over-100-character names → 400; unknown device → 404. A duplicate
`complete` call for an already-completed Task does not count again
(the count is bumped only on the fresh-commit path, never on a
recovery replay). A name set before the first upload (via the label)
is sent as `device_name` with Task creation and binds there instead,
so the popup never appears for that device at all.
 iOS devices have no rename popup: the name comes
from the Shortcut / Keychain `device_name` sent with each Task.

**Known limitations (DeviceID):** (1) if the `complete` response is
lost (network drop after the server committed), the client does not
retry `complete`, so the rename popup is missed for that upload — the
next upload reports `first_completed=false`; the name can still be
set at any time by clicking the device-name label. (2) Safari yields
a generic GPU string ("WebKit WebGL", no unmasked renderer), so the
GPU signal does not discriminate between Macs on Safari and differs
from Chrome's "Apple M1" on the same machine — cross-browser identity
is weaker on Safari. (3) Installing or removing a font changes the
font-set hash, so the hash — and the device identity — changes with
it; the server registry cannot recover the old binding.

**What the Web fingerprint IS (N-03):** a logical device identifier
built from browser-visible signals, NOT a hardware ID. It does not
guarantee cross-browser, cross-config, or cross-upgrade stability:
font, GPU rendering environment, browser upgrades, privacy
protections, hardware-info exposure policy, platform and timezone
changes can all change it, and different physical devices can
collide. It identifies "this browser on this machine as the browser
currently presents itself", nothing more. When the hash drifts, the
server sees a new device and the old binding cannot be recovered. A
future stable browser identity would need a first-pairing step — a
UUID or WebCrypto key generated once and stored by the browser (like
the iOS Keychain UUID) — not more fingerprint signals. The identifier
is only for device-directory organization; it is never used for
authentication or permission isolation.

**DeviceID is an identifier, not a credential (B-04):** device
separation into per-device folders is organizational, not
device-level authentication. The only access control is the shared
Nginx Basic Auth (see §3). Anyone holding that credential can upload
as any device_id. A per-device token scheme is a separate future
feature, not this round. Entry-security acceptance checklist for
deployment (the code needs no device-auth work, but the deployment
must satisfy all of these): (a) the Flask port is reachable only
from the trusted Nginx (no public exposure of the app port); (b)
Docker does not publish the Flask port publicly; (c) the Tunnel
points at the Basic-Auth-protected entry, not at Flask directly;
(d) all file read/write/delete/rename endpoints sit behind auth.
Path traversal and other endpoint protections are not excused by
the no-isolation design — they must hold regardless.

**Cleanup (unchanged):** 7-day per-file expiry; a directory is removed
only when all files in it are expired/empty AND the dir itself is
older than the retention. All files in one date dir share the same
upload date, so this maps cleanly: an old date dir disappears once its
last file expires and the dir is old enough.

**Date-first vs device-first (decided: date-first):** the alternative
was root/\<device\>/\<date\>/. Date-first was chosen because cleanup
maps exactly to the 7-day expiry (a date dir's files all expire
together), the default download view lands on today (the newest files
from all devices), and rename is a bounded loop over at most ~7 date
dirs. Device-first would group one device's history together and make
rename a single-dir operation, but the download default would then
show only that device's files. If the user later prefers
device-first, the change is server-side resolution + the same rename
helper pointed at the other nesting level; the DeviceID mechanism
itself does not change.

## 8. Root-folder rule, as implemented

All v3 uploads must carry a valid DeviceID. The server resolves the
date/device dir from it (root/\<today-Shanghai\>/\<device\>/);
clients must not specify `folder_id` — ANY client-specified
`folder_id` (root OR non-root) is rejected with **400**, and a
request with no valid `device_id` is rejected with **400**. Root is
never an upload target on any interface:

- **Legacy `/upload`:** `folder_id: "root"` → **403** (a subfolder
  is required there, as before).
- **v3 Task creation (`POST /api/tasks`):** `folder_id` specified
  at all → **400** — this is a PRESENCE check: a `"folder_id"` key
  present with a `null` value is still a **400** (a value check
  would let null through); no/empty/malformed `device_id` → **400**.
  The iOS v9 client always sends a `device_id` (Keychain UUID) and
  never sends a `folder_id`; the Web client sends `device_id` +
  `device_kind: "web"` and no `folder_id`.
- Creating folders under root stays allowed, and the root listing
  (folders only) is the download fallback.

B-01 and B-02 ship in the same change set — one acceptance version,
no split deployment (automatic here: nothing is deployed yet).

## 9. NOT implemented (explicit)

- **Source-file SHA-256 comparison:** the server verifies each
  reassembled file's SHA-256, but no client currently supplies an
  independent source-file SHA-256 to compare against (Task creation
  accepts no per-file digest; `sha256` is filled in by the server at
  publish). A wrongly-sliced client could pass chunk checks and still
  publish wrong bytes.
- **Task cancel:** there is no `DELETE /api/tasks/<id>`; an abandoned
  Task expires by `task_retention_hours` (default 24 h) and its chunks
  are removed by cleanup.
- **Lock release during reassembly:** `complete` holds the Task lock
  while reassembling (up to 2 GiB); status queries for that Task block
  until it finishes.
- **7-day cleanup observation:** retention is config-driven
  (`retention_hours`, `task_retention_hours`); the R6 7-day observation
  conclusion is still open and is not claimed here.
- **Chunked transfer without `Content-Length`:** rejected (413).
