#!/usr/bin/env python3

import hashlib
import json
import mimetypes
import shutil
import os
import re
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import fcntl

from flask import (
    Flask,
    abort,
    jsonify,
    request,
    send_file,
)


BASE_DIR = Path(os.environ.get("XFILE_BASE_DIR", "/app"))
CONFIG_FILE = Path(os.environ.get("XFILE_CONFIG_PATH", "/config/config.json"))

with CONFIG_FILE.open("r", encoding="utf-8") as f:
    CONFIG = json.load(f)

BIND = CONFIG["bind"]
PORT = int(CONFIG["port"])
UPLOAD_DIR = Path(CONFIG["upload_dir"])
OBJECT_DIR = UPLOAD_DIR / "objects"
METADATA_FILE = UPLOAD_DIR / "metadata.json"
LOCK_FILE = UPLOAD_DIR / ".xfile.lock"

SINGLE_FILE_MAX = int(CONFIG["single_file_max_mb"]) * 1024 * 1024
TOTAL_CAPACITY = int(CONFIG["total_capacity_gb"]) * 1024 * 1024 * 1024
RETENTION_SECONDS = int(CONFIG["retention_hours"]) * 3600
MAX_FILENAME_LENGTH = int(CONFIG["max_filename_length"])

MAX_FOLDER_NAME_LENGTH = 100
MAX_ITEMS_PER_OPERATION = 100

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OBJECT_DIR.mkdir(parents=True, exist_ok=True)


app = Flask(__name__)
HTTP_MAX_REQUEST_BYTES = 100_000_000  # decimal 100 MB hard ceiling
TASK_METADATA_MAX_BYTES = 4 * 1024 * 1024  # request metadata ceiling; no file-count ceiling
CHUNK_SIZE_BYTES = 50 * 1024 * 1024  # fixed 50 MiB Task-wide stream chunks
TASK_MAX_BYTES = 2 * 1024 * 1024 * 1024  # exact 2 GiB hard ceiling
app.config["MAX_CONTENT_LENGTH"] = HTTP_MAX_REQUEST_BYTES
CHUNK_DIR = UPLOAD_DIR / ".xfile-tasks"
CHUNK_DIR.mkdir(parents=True, exist_ok=True)
TASK_RESERVATION_LOCK_FILE = UPLOAD_DIR / ".xfile-task-reservations.lock"

@app.get("/")
def frontend_index():
    return send_file(BASE_DIR / "web" / "index.html")


@app.get("/favicon.svg")
def frontend_favicon():
    return send_file(BASE_DIR / "web" / "favicon.svg", mimetype="image/svg+xml")


def now_ts() -> int:
    return int(time.time())


try:
    SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
except Exception:
    # Fallback when the tz database is unavailable: Shanghai is UTC+8
    # year-round (no daylight saving), so a fixed offset is exact.
    SHANGHAI_TZ = timezone(timedelta(hours=8))


def today_shanghai() -> str:
    """Today's date (YYYY-MM-DD) in Asia/Shanghai, NOT server local time.

    The VPS runs on UTC; the user is in Shanghai. Uploads are grouped
    under the Shanghai calendar date, so the date dir matches the day
    the user sees. Tests may monkeypatch this to freeze the date.
    """
    return datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")


DATE_DIR_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def new_id() -> str:
    return uuid.uuid4().hex


def sanitize_filename(name: str) -> str:
    name = os.path.basename(name or "").strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name)
    name = name.replace("/", "_").replace("\\", "_")
    name = name.strip(". ")

    if not name:
        return "file"

    if len(name) > MAX_FILENAME_LENGTH:
        stem = Path(name).stem[:120]
        suffix = Path(name).suffix[:30]
        name = stem + suffix

    return name


def sanitize_folder_name(name: str) -> str:
    name = str(name or "").strip()
    name = re.sub(r"[\x00-\x1f\x7f]", "_", name)
    name = name.replace("/", "_").replace("\\", "_")
    name = name.strip(". ")

    if not name:
        return ""

    if len(name) > MAX_FOLDER_NAME_LENGTH:
        name = name[:MAX_FOLDER_NAME_LENGTH].rstrip()

    return name


def initial_metadata() -> dict:
    return {
        "schema": 1,
        "folders": [
            {
                "id": "root",
                "name": "",
                "parent_id": None,
                "created_at": now_ts(),
            }
        ],
        "files": [],
        "devices": [],
        "task_commits": {},
    }


def load_metadata() -> dict:
    if not METADATA_FILE.exists():
        return initial_metadata()

    try:
        with METADATA_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return initial_metadata()

    if not isinstance(data, dict):
        return initial_metadata()

    if data.get("schema") != 1:
        return initial_metadata()

    data.setdefault("folders", [])
    data.setdefault("files", [])
    data.setdefault("devices", [])
    if not isinstance(data.get("devices"), list):
        data["devices"] = []
    # Migrate the superseded root-level registry (2026-11-26, never
    # deployed to production): entries were {key, name, folder_id}.
    # Folder paths are now derived as root/<date>/<name-or-hash>, so the
    # stored folder_id is dropped; the old key becomes the device_id.
    for device in data["devices"]:
        if not isinstance(device, dict):
            continue
        if "device_id" not in device and device.get("key"):
            device["device_id"] = device["key"]
        device.pop("key", None)
        device.pop("folder_id", None)
        device.setdefault("name", None)
        # Completed-upload count drives the once-only rename popup
        # (see note_device_completed_upload): old entries predate it.
        completed = device.get("completed_uploads")
        device["completed_uploads"] = completed if isinstance(completed, int) else 0
        # device_kind ("ios"/"web") was added in fix round 2;
        # backfill it for entries that predate it. updated_at is the
        # registry record's LAST-MODIFICATION time (bumped on Task
        # creation, on complete, and on rename) — NOT a
        # last-activity timestamp: a rename refreshes it without any
        # upload happening (see API-v3 §7). The registry is retained
        # with no auto-cleanup yet; if a future inactivity-based
        # cleanup is ever needed, last_seen must be re-added and
        # updated ONLY on successful upload completion.
        device.setdefault("shared_group", None)
        if not device.get("device_kind"):
            device["device_kind"] = (
                "web" if is_hash_device_id(device.get("device_id")) else "ios")
    if not isinstance(data.get("task_commits"), dict):
        data["task_commits"] = {}

    if not any(folder.get("id") == "root" for folder in data["folders"]):
        data["folders"].insert(
            0,
            {
                "id": "root",
                "name": "",
                "parent_id": None,
                "created_at": now_ts(),
            },
        )

    return data


def save_metadata(data: dict) -> None:
    tmp = UPLOAD_DIR / f".metadata.{uuid.uuid4().hex}.tmp"

    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())

    os.chmod(tmp, 0o600)
    os.replace(tmp, METADATA_FILE)


@contextmanager
def metadata_lock():
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)

    with LOCK_FILE.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def folder_by_id(data: dict, folder_id: str):
    for folder in data["folders"]:
        if folder.get("id") == folder_id:
            return folder
    return None


def file_by_id(data: dict, file_id: str):
    for item in data["files"]:
        if item.get("id") == file_id:
            return item
    return None


def ensure_folder(data: dict, parent_id: str, name: str) -> tuple[dict, bool]:
    """Return the exact child folder, creating it once when absent.

    Callers must hold metadata_lock() so concurrent requests cannot create
    duplicate folders for the same parent/name pair.
    """
    if not folder_by_id(data, parent_id):
        raise LookupError("parent folder not found")

    for folder in data["folders"]:
        if (
            folder.get("parent_id") == parent_id
            and folder.get("name") == name
        ):
            return folder, False

    folder = {
        "id": new_id(),
        "name": name,
        "parent_id": parent_id,
        "created_at": now_ts(),
    }
    data["folders"].append(folder)
    return folder, True


WEB_DEVICE_ID_PATTERN = re.compile(r"^[a-f0-9]{64}$")
IOS_DEVICE_ID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
DEFAULT_DEVICE_NAME = "未命名设备"


def is_hash_device_id(value) -> bool:
    """True for a Web DeviceID: 64 lowercase hex chars (SHA-256).

    iOS DeviceIDs are UUIDs (see validate_device_identity); anything
    that is neither a Web hash nor an iOS UUID is not a device_id at
    all — device names are NEVER accepted as device_id anymore
    (two same-named iPhones used to merge into one registry entry).
    """
    return isinstance(value, str) and WEB_DEVICE_ID_PATTERN.fullmatch(value) is not None


def is_uuid_device_id(value) -> bool:
    """True for an iOS DeviceID: UUID, either case (normalized later)."""
    return isinstance(value, str) and IOS_DEVICE_ID_PATTERN.fullmatch(value) is not None


def validate_device_identity(device_id, device_kind):
    """Validate and normalize a (device_id, device_kind) pair.

    Returns (normalized_device_id, kind) where kind is "web" or "ios".
    Web: 64 lowercase hex chars (SHA-256) — uppercase hex is rejected,
    not silently lowered, so a mistyped hash cannot resolve to another
    device. iOS: UUID in either case, normalized to lowercase.
    device_kind absent: infer from the format. Neither format matches
    (garbage, a device NAME, non-hex 64 chars, …) -> ValueError.
    Raises ValueError with a human-readable message; callers map it
    to 400.
    """
    if not isinstance(device_id, str) or not device_id.strip():
        raise ValueError("invalid device_id")
    device_id = device_id.strip()
    if device_kind is not None:
        if device_kind not in ("web", "ios"):
            raise ValueError(
                "invalid device_kind: must be 'web' or 'ios'")
        if device_kind == "web":
            if not is_hash_device_id(device_id):
                raise ValueError(
                    "device_kind 'web' requires a 64-character lowercase "
                    "hex SHA-256 device_id")
            return device_id, "web"
        if not is_uuid_device_id(device_id):
            raise ValueError(
                "device_kind 'ios' requires a UUID device_id")
        return device_id.lower(), "ios"
    if is_hash_device_id(device_id):
        return device_id, "web"
    if is_uuid_device_id(device_id):
        return device_id.lower(), "ios"
    raise ValueError(
        "invalid device_id: must be a 64-character lowercase hex "
        "SHA-256 hash (web) or a UUID (ios)")


def normalize_lookup_device_id(value):
    """Normalize a device_id for registry lookup (UUIDs lowercase)."""
    if isinstance(value, str) and is_uuid_device_id(value.strip()):
        return value.strip().lower()
    return value.strip() if isinstance(value, str) else value


def _is_default_device_name(name) -> bool:
    """True when a display name is the unnamed-device default
    ("未命名设备", optionally disambiguated with " (2)", …)."""
    if not isinstance(name, str):
        return False
    return re.fullmatch(r"未命名设备( \(\d+\))?", name) is not None

def device_is_named(entry) -> bool:
    """True when a registry entry has a real display name.

    Web (hash) devices: any stored name counts. iOS (UUID) devices:
    the default "未命名设备" (or its " (2)" form) does NOT count —
    it is only the folder-name fallback while the device is unnamed.
    """
    name = entry.get("name") if isinstance(entry, dict) else None
    if not name:
        return False
    if is_hash_device_id(entry.get("device_id")):
        return True
    return not _is_default_device_name(name)


def unique_device_name(data: dict, desired: str, self_device_id: str | None = None) -> str:
    """Make a device display name unique across the registry.

    Two devices must never share one display name, or their uploads
    would resolve into the same folder. Folder existence alone is not
    a sufficient check: a device's folders may have been cleaned up
    while its registry entry (and name) lives on. Disambiguate with
    " (2)", " (3)", … within MAX_FOLDER_NAME_LENGTH.
    """
    self_group = next((d.get("shared_group") for d in data.get("devices", [])
                       if d.get("device_id") == self_device_id), None)
    taken = {
        d.get("name")
        for d in data.get("devices", [])
        if d.get("name") and d.get("device_id") != self_device_id
        and not (self_group and d.get("shared_group") == self_group)
    }
    if desired not in taken:
        return desired
    serial = 2
    while True:
        tail = f" ({serial})"
        available = max(1, MAX_FOLDER_NAME_LENGTH - len(tail))
        candidate = desired[:available] + tail
        if candidate not in taken:
            return candidate
        serial += 1


def find_merge_candidate(data: dict, self_device_id: str, desired: str):
    """Another device already owning `desired` (name or shared group).

    Returns that entry, or None. Same-group members are not candidates
    (already bound). Used to prompt for an explicit bind instead of
    silently uniquifying to "name (2)" forever.
    """
    if not desired or _is_default_device_name(desired):
        return None
    self_group = next((d.get("shared_group") for d in data.get("devices", [])
                       if d.get("device_id") == self_device_id), None)
    for d in data.get("devices", []):
        if d.get("device_id") == self_device_id:
            continue
        if self_group and d.get("shared_group") == self_group:
            continue
        if d.get("name") == desired or d.get("shared_group") == desired:
            return d
    return None


def _merge_folder_into(data: dict, source_id: str, target_id: str) -> int:
    """Move files/subfolders from source folder into target; drop source."""
    moved = 0
    for item in list(data["files"]):
        if item.get("folder_id") != source_id:
            continue
        existing = find_logical_file(data, target_id, item.get("name"))
        if existing is not None and existing is not item:
            existing.setdefault("versions", []).extend(item.get("versions", []))
            data["files"].remove(item)
        else:
            item["folder_id"] = target_id
        moved += 1
    for folder in list(data["folders"]):
        if folder.get("parent_id") != source_id:
            continue
        clash = next((f for f in data["folders"]
                      if f.get("parent_id") == target_id
                      and f.get("name") == folder.get("name")), None)
        if clash is not None:
            moved += _merge_folder_into(data, folder["id"], clash["id"])
        else:
            folder["parent_id"] = target_id
            moved += 1
    data["folders"] = [f for f in data["folders"] if f.get("id") != source_id]
    return moved


def migrate_device_dirs(data: dict, old_display: str, target_name: str) -> int:
    """Merge old_display device dirs (all date dirs) into target_name."""
    if old_display == target_name:
        return 0
    moved = 0
    date_dirs = [f for f in data["folders"] if f.get("parent_id") == "root"
                 and DATE_DIR_PATTERN.match(str(f.get("name") or ""))]
    for date_dir in date_dirs:
        source = next((f for f in data["folders"]
                       if f.get("parent_id") == date_dir["id"]
                       and f.get("name") == old_display), None)
        if source is None:
            continue
        target, _ = ensure_folder(data, date_dir["id"], target_name)
        moved += _merge_folder_into(data, source["id"], target["id"])
    return moved


def bind_shared_group(data: dict, entry: dict, target_name: str) -> int:
    """Bind entry (and existing owners of target_name) to one folder.

    Sets shared_group=target_name on all of them, migrates this
    device's existing dirs into target_name, returns moved count.
    Caller must hold metadata_lock() and save afterwards.
    """
    old_display = entry.get("name") or entry["device_id"]
    for d in data.get("devices", []):
        if d.get("name") == target_name or d.get("shared_group") == target_name:
            d["shared_group"] = target_name
            d["name"] = target_name
            d["updated_at"] = now_ts()
    entry["shared_group"] = target_name
    entry["name"] = target_name
    entry["updated_at"] = now_ts()
    return migrate_device_dirs(data, old_display, target_name)


def resolve_device_upload_folder(data: dict, device_id: str, device_name: str | None = None, device_kind: str | None = None) -> tuple[str, dict, bool]:
    """Resolve a Task upload to root/<today-Shanghai>/<device>/.

    The date dir is created lazily when missing; the device subdir is
    created lazily under it. Nothing is ever created on page load —
    only when a Task is created (i.e. a file actually arrives).
    `device_id` is an identity, never a display name: a Web SHA-256
    hash ("web") or an iOS UUID ("ios", normalized lowercase). The
    folder name is NEVER a raw UUID and NEVER a raw hash for iOS.
    - Web: the hash is the identity; the display name (if any) comes
      from the registry. Unnamed for now — the Web client offers a
      rename popup after the first completed upload — unless the
      client supplied a device_name with the Task (renamed before
      the first upload), which binds here so the popup never asks
      again. An already-named device keeps its registry name; a
      device_name sent for it is ignored.
    - iOS: the UUID is the identity; the display name comes from
      `device_name` (the human device name from the Shortcut /
      Keychain), or the default "未命名设备" (uniquified) when absent.
      A device_name sent for an already-known UUID updates that
      entry's display name — a renamed iPhone keeps the same UUID
      and the same registry entry, only its display name changes.
      The folder name is the display name, never the UUID.
    Callers must hold metadata_lock() and save_metadata() when the
    third return value says the registry changed.
    Returns (folder_id, device_info, changed). device_info:
    {"device_id", "name" (display name or None when unnamed),
     "named" (bool), "date" (YYYY-MM-DD), "dir_name" (folder name used),
     "completed_uploads" (int), "first_completed" (bool, always False
     here — it is set when the Task actually completes, see
     note_device_completed_upload)}.
    """
    today = today_shanghai()
    date_folder, date_created = ensure_folder(data, "root", today)
    devices = data.setdefault("devices", [])
    changed = date_created
    device_id = device_id.strip()
    if device_kind is None:
        device_kind = "web" if is_hash_device_id(device_id) else "ios"
    entry = next(
        (d for d in devices if d.get("device_id") == device_id),
        None,
    )
    if device_kind == "web":
        if entry is None:
            entry = {"device_id": device_id, "name": None,
                     "device_kind": "web", "completed_uploads": 0,
                     "updated_at": now_ts()}
            devices.append(entry)
            changed = True
        else:
            # Every Task creation modifies the record: bump
            # updated_at (the last-modification time, not a
            # last-activity timestamp — see the migration note
            # above; there is no separate last_seen).
            entry["updated_at"] = now_ts()
            entry.setdefault("device_kind", "web")
            changed = True
        if not entry.get("name") and device_name:
            entry["name"] = unique_device_name(
                data, sanitize_folder_name(device_name) or DEFAULT_DEVICE_NAME,
                device_id)
            entry["updated_at"] = now_ts()
            changed = True
        dir_name = entry.get("name") or device_id
        named = device_is_named(entry)
    else:
        # iOS: UUID identity, human name as the display/folder name.
        candidate = sanitize_folder_name(device_name) if device_name else ""
        if entry is None:
            name = unique_device_name(
                data, candidate or DEFAULT_DEVICE_NAME, device_id)
            entry = {"device_id": device_id, "name": name,
                     "device_kind": "ios", "completed_uploads": 0,
                     "updated_at": now_ts()}
            devices.append(entry)
            changed = True
        else:
            entry["updated_at"] = now_ts()
            entry.setdefault("device_kind", "ios")
            changed = True
            if candidate and candidate != entry.get("name"):
                entry["name"] = unique_device_name(data, candidate, device_id)
                entry["updated_at"] = now_ts()
        dir_name = entry.get("name") or DEFAULT_DEVICE_NAME
        named = device_is_named(entry)
    merge_candidate = None
    desired = sanitize_folder_name(device_name) if device_name else ""
    if entry.get("shared_group"):
        dir_name = entry["shared_group"]
        entry["name"] = dir_name
        named = True
    elif desired and find_merge_candidate(data, device_id, desired) is not None:
        # Same name owned by another device_id (e.g. Shortcut UUID vs
        # browser hash of the same phone): this upload stays in its
        # uniquified dir; client prompts, then POST /api/devices/bind.
        merge_candidate = {"name": desired, "action": "bind"}
    device_folder, device_created = ensure_folder(data, date_folder["id"], dir_name)
    changed = changed or device_created
    info = {
        "device_id": device_id,
        "device_kind": device_kind,
        "name": entry.get("name") if named else None,
        "named": named,
        "date": today,
        "dir_name": dir_name,
        "completed_uploads": entry.get("completed_uploads", 0),
        "first_completed": False,
        "shared_group": entry.get("shared_group"),
        "merge_candidate": merge_candidate,
    }
    return device_folder["id"], info, changed


def note_device_completed_upload(data: dict, device_id: str) -> tuple[bool, dict | None]:
    """Count one completed Task upload for a device.

    Returns (first_completed, entry). first_completed is True only
    when this was the device's first completed upload — the Web client
    shows the rename popup exactly once, on that upload, and never
    again: every later upload reports first_completed=False. Callers
    must hold metadata_lock() and save_metadata() afterwards. Bump
    only on the fresh-commit path of complete_task_v3, never on a
    recovery replay of an already-committed task (the bump and the
    task_commits entry are saved in the same metadata write, so a
    replayed task already counted).
    """
    entry = next(
        (d for d in data.get("devices", []) if d.get("device_id") == device_id),
        None,
    )
    if entry is None:
        return False, None
    count = entry.get("completed_uploads")
    count = count + 1 if isinstance(count, int) else 1
    entry["completed_uploads"] = count
    entry["updated_at"] = now_ts()
    return count == 1, entry


def rename_device_dirs(data: dict, old_display: str, new_name: str, self_device_id: str | None = None) -> tuple[str, list]:
    """Rename a device's subdir inside every date dir that has one.

    Date dirs are root children named YYYY-MM-DD (bounded: cleanup
    keeps at most ~7 days of them). If the requested name is already
    taken — by another device's registry name OR by a folder in some
    date dir that is NOT this device's own dir — the name itself is
    disambiguated (" (2)", …) so the registry name and the directory
    name stay identical everywhere — otherwise the next upload would
    resolve into another device's folder. The registry check matters
    even when no folder exists: a device's folders may have been
    cleaned up while its registry entry (and name) lives on.
    Returns (final_name, [{date, folder_id, name}, …]).
    """
    date_dirs = [
        folder for folder in data["folders"]
        if folder.get("parent_id") == "root"
        and DATE_DIR_PATTERN.match(str(folder.get("name") or ""))
    ]
    final_name = new_name
    serial = 2
    while True:
        taken = False
        for date_dir in date_dirs:
            for folder in data["folders"]:
                if (
                    folder.get("parent_id") == date_dir["id"]
                    and folder.get("name") == final_name
                    and final_name != old_display
                ):
                    taken = True
                    break
            if taken:
                break
        if not taken:
            self_group = next((d.get("shared_group") for d in data.get("devices", [])
                               if d.get("device_id") == self_device_id), None)
            for device in data.get("devices", []):
                if (
                    device.get("name") == final_name
                    and device.get("device_id") != self_device_id
                    and not (self_group and device.get("shared_group") == self_group)
                ):
                    taken = True
                    break
        if not taken:
            break
        tail = f" ({serial})"
        available = max(1, MAX_FOLDER_NAME_LENGTH - len(tail))
        final_name = new_name[:available] + tail
        serial += 1
    renamed = []
    for date_dir in date_dirs:
        for folder in data["folders"]:
            if (
                folder.get("parent_id") == date_dir["id"]
                and folder.get("name") == old_display
            ):
                folder["name"] = final_name
                renamed.append({
                    "date": date_dir["name"],
                    "folder_id": folder["id"],
                    "name": final_name,
                })
    return final_name, renamed


def version_by_id(data: dict, version_id: str):
    for item in data["files"]:
        for version in item.get("versions", []):
            if version.get("id") == version_id:
                return item, version
    return None, None


def folder_path(data: dict, folder_id: str) -> list[str]:
    result = []
    current = folder_by_id(data, folder_id)
    seen = set()

    while current and current.get("id") != "root":
        current_id = current.get("id")

        if current_id in seen:
            break

        seen.add(current_id)
        result.append(current.get("name", ""))
        current = folder_by_id(data, current.get("parent_id"))

    result.reverse()
    return result


def folder_is_empty(data: dict, folder_id: str) -> bool:
    for item in data["files"]:
        if item.get("folder_id") == folder_id and item.get("versions"):
            return False

    for folder in data["folders"]:
        if folder.get("parent_id") == folder_id:
            return False

    return True


def referenced_hashes(data: dict) -> set[str]:
    hashes = set()

    for item in data["files"]:
        for version in item.get("versions", []):
            sha256 = version.get("sha256")
            if sha256:
                hashes.add(sha256)

    return hashes


def object_usage_bytes() -> int:
    total = 0

    try:
        for path in OBJECT_DIR.iterdir():
            if not path.is_file():
                continue

            try:
                total += path.stat().st_size
            except OSError:
                continue
    except OSError:
        return 0

    return total


def cleanup_orphan_objects(data: dict) -> int:
    keep = referenced_hashes(data)
    removed = 0

    try:
        for path in OBJECT_DIR.iterdir():
            if not path.is_file():
                continue

            if path.name not in keep:
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass

    return removed


def cleanup_expired() -> dict:
    current = now_ts()
    expired_versions = 0
    removed_files = 0
    removed_folders = 0

    task_retention = int(CONFIG.get("task_retention_hours", 24)) * 3600
    with metadata_lock():
        data = load_metadata()

        # Idempotency markers are retained for at least the transfer-task lifetime.
        data["task_commits"] = {
            task_id: committed_at
            for task_id, committed_at in data.get("task_commits", {}).items()
            if current - int(committed_at) < task_retention
        }

        # 1. Remove file versions whose configured retention has expired.
        for item in list(data["files"]):
            kept_versions = []

            for version in item.get("versions", []):
                expires_at = int(version.get("expires_at", 0))

                if expires_at > current:
                    kept_versions.append(version)
                else:
                    expired_versions += 1

            item["versions"] = kept_versions

            if not kept_versions:
                data["files"].remove(item)
                removed_files += 1

        # 2. Remove folders only when:
        #    - the folder itself is older than the configured retention
        #    - the folder is completely empty
        #
        #    Empty folders younger than the configured retention are preserved.
        changed = True

        while changed:
            changed = False

            for folder in list(data["folders"]):
                folder_id = folder.get("id")

                if folder_id == "root":
                    continue

                created_at = int(folder.get("created_at", 0))

                if current - created_at < RETENTION_SECONDS:
                    continue

                if not folder_is_empty(data, folder_id):
                    continue

                data["folders"].remove(folder)
                removed_folders += 1
                changed = True

        removed_objects = cleanup_orphan_objects(data)

        save_metadata(data)

    # Expire abandoned transfer tasks independently from committed files.
    expired_tasks = 0
    try:
        for directory in CHUNK_DIR.iterdir():
            if not directory.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", directory.name):
                continue
            try:
                with task_lock(directory.name):
                    task_data = json.loads((directory / "task.json").read_text(encoding="utf-8"))
                    updated = int(task_data.get("updated_at", task_data.get("created_at", 0)))
                    if current - updated >= task_retention:
                        shutil.rmtree(directory)
                        expired_tasks += 1
            except (OSError, ValueError, json.JSONDecodeError):
                # Leave malformed task state for operator inspection.
                continue
    except OSError:
        pass

    return {
        "expired_tasks": expired_tasks,
        "expired_versions": expired_versions,
        "removed_files": removed_files,
        "removed_folders": removed_folders,
        "removed_objects": removed_objects,
    }

def find_logical_file(data: dict, folder_id: str, filename: str):
    for item in data["files"]:
        if (
            item.get("folder_id") == folder_id
            and item.get("name") == filename
        ):
            return item

    return None


def object_path(sha256: str) -> Path:
    return OBJECT_DIR / sha256


def file_version_response(item: dict, version: dict) -> dict:
    return {
        "file_id": item["id"],
        "version_id": version["id"],
        "name": item["name"],
        "version": version["version"],
        "sha256": version["sha256"],
        "size": version["size"],
        "uploaded_at": version["last_uploaded_at"],
        "first_uploaded_at": version["first_uploaded_at"],
        "expires_at": version["expires_at"],
        "upload_count": version["upload_count"],
        "is_latest": (
            version["version"]
            == max(
                v["version"]
                for v in item.get("versions", [])
            )
        ),
        "download_url": f"/files/{version['id']}",
    }


def build_state(data: dict, folder_id: str) -> dict:
    current_folder = folder_by_id(data, folder_id)

    if not current_folder:
        folder_id = "root"
        current_folder = folder_by_id(data, "root")

    child_folders = [
        {
            "id": folder["id"],
            "name": folder["name"],
            "created_at": folder["created_at"],
        }
        for folder in data["folders"]
        if folder.get("parent_id") == folder_id
    ]

    child_folders.sort(key=lambda item: item["name"].casefold())

    versions = []

    for item in data["files"]:
        if item.get("folder_id") != folder_id:
            continue

        for version in item.get("versions", []):
            versions.append(file_version_response(item, version))

    versions.sort(
        key=lambda item: (
            item["name"].casefold(),
            -item["version"],
        )
    )

    breadcrumbs = [
        {"id": "root", "name": "首页"}
    ]

    path_parts = folder_path(data, folder_id)
    current = "root"

    for part in path_parts:
        next_folder = next(
            (
                folder
                for folder in data["folders"]
                if folder.get("parent_id") == current
                and folder.get("name") == part
            ),
            None,
        )

        if next_folder:
            current = next_folder["id"]
            breadcrumbs.append(
                {
                    "id": current,
                    "name": part,
                }
            )

    return {
        "folder": {
            "id": current_folder["id"],
            "name": (
                current_folder["name"]
                if current_folder["id"] != "root"
                else "首页"
            ),
        },
        "breadcrumbs": breadcrumbs,
        "folders": child_folders,
        "files": versions,
        "limits": {
            "single_file_max_mb": CONFIG["single_file_max_mb"],
            "total_capacity_gb": CONFIG["total_capacity_gb"],
            "retention_hours": CONFIG["retention_hours"],
        },
        "storage": {
            "used_bytes": object_usage_bytes(),
            "capacity_bytes": TOTAL_CAPACITY,
            "remaining_bytes": max(
                TOTAL_CAPACITY - object_usage_bytes(),
                0,
            ),
        },
    }


@app.get("/health")
def health():
    cleanup_expired()

    with metadata_lock():
        data = load_metadata()

        return jsonify({
            "status": "ok",
            "used_bytes": object_usage_bytes(),
            "capacity_bytes": TOTAL_CAPACITY,
            "remaining_bytes": max(
                TOTAL_CAPACITY - object_usage_bytes(),
                0,
            ),
            "folders": len(data["folders"]),
            "files": len(data["files"]),
        })


@app.get("/api/state")
def api_state():
    cleanup_expired()

    folder_id = request.args.get("folder_id", "root")

    with metadata_lock():
        data = load_metadata()
        folder = folder_by_id(data, folder_id)

        if not folder:
            return jsonify({"error": "folder not found"}), 404

        return jsonify(build_state(data, folder_id))


@app.post("/api/folders/ensure")
def ensure_folder_api():
    """Idempotently find or create a folder and always return its ID."""
    data_json = request.get_json(silent=True)

    if not isinstance(data_json, dict):
        return jsonify({"error": "invalid request"}), 400

    parent_id = str(data_json.get("parent_id") or "root")
    name = sanitize_folder_name(data_json.get("name"))

    if not name:
        return jsonify({"error": "invalid folder name"}), 400

    with metadata_lock():
        data = load_metadata()

        try:
            folder, created = ensure_folder(data, parent_id, name)
        except LookupError:
            return jsonify({"error": "parent folder not found"}), 404

        if created:
            save_metadata(data)

        return jsonify({
            "message": "folder created" if created else "folder already exists",
            "created": created,
            "folder": {
                "id": folder["id"],
                "name": folder["name"],
                "parent_id": folder["parent_id"],
                "created_at": folder["created_at"],
            },
        }), 201 if created else 200


@app.post("/api/folders")
def create_folder():
    data_json = request.get_json(silent=True)

    if not isinstance(data_json, dict):
        return jsonify({"error": "invalid request"}), 400

    parent_id = str(data_json.get("parent_id") or "root")
    name = sanitize_folder_name(data_json.get("name"))

    if not name:
        return jsonify({"error": "invalid folder name"}), 400

    with metadata_lock():
        data = load_metadata()

        if not folder_by_id(data, parent_id):
            return jsonify({"error": "parent folder not found"}), 404

        for folder in data["folders"]:
            if (
                folder.get("parent_id") == parent_id
                and folder.get("name") == name
            ):
                return jsonify({
                    "error": "folder already exists"
                }), 409

        folder = {
            "id": new_id(),
            "name": name,
            "parent_id": parent_id,
            "created_at": now_ts(),
        }

        data["folders"].append(folder)
        save_metadata(data)

        return jsonify({
            "message": "folder created",
            "folder": folder,
        }), 201


@app.post("/upload")
def upload():
    cleanup_expired()
    # Capacity pre-check before any request byte is consumed: the declared
    # request size is an upper bound for the uploaded file (multipart
    # overhead included), so this can only refuse uploads that cannot fit.
    # Requests without Content-Length keep the streaming checks below.
    if (
        request.content_length is not None
        and object_usage_bytes() + request.content_length > TOTAL_CAPACITY
    ):
        return jsonify({"error": "total storage capacity exceeded",
                        "capacity_gb": CONFIG["total_capacity_gb"]}), 507
    folder_id = request.form.get("folder_id", "root")
    if "file" not in request.files:
        return jsonify({"error": "missing file"}), 400
    uploaded = request.files["file"]
    if not uploaded.filename:
        return jsonify({"error": "empty filename"}), 400
    filename = sanitize_filename(uploaded.filename)

    # Read/validate the folder briefly, then stream without holding the global
    # metadata lock. Re-read metadata under lock before the final commit.
    with metadata_lock():
        snapshot = load_metadata()
        if not folder_by_id(snapshot, folder_id):
            return jsonify({"error": "folder not found"}), 404
        # Root-directory file upload is banned on every interface,
        # server-enforced. Creating folders under root stays allowed.
        if folder_id == "root":
            return jsonify({"error": "files cannot be uploaded to the root folder; create or choose a subfolder"}), 403

    temp_path = UPLOAD_DIR / f".upload-{uuid.uuid4().hex}.part"
    sha256 = hashlib.sha256()
    written = 0
    try:
        with temp_path.open("wb") as out:
            while True:
                block = uploaded.stream.read(1024 * 1024)
                if not block:
                    break
                written += len(block)
                if written > SINGLE_FILE_MAX:
                    raise ValueError("single file limit exceeded")
                sha256.update(block)
                out.write(block)
            out.flush(); os.fsync(out.fileno())

        digest = sha256.hexdigest()
        final_object = object_path(digest)
        with metadata_lock():
            data = load_metadata()
            if not folder_by_id(data, folder_id):
                return jsonify({"error": "folder not found"}), 404
            existing_item = find_logical_file(data, folder_id, filename)
            matching_version = next((v for v in (existing_item or {}).get("versions", []) if v.get("sha256") == digest), None)
            if matching_version:
                temp_path.unlink(missing_ok=True)
                current = now_ts()
                matching_version["last_uploaded_at"] = current
                matching_version["expires_at"] = current + RETENTION_SECONDS
                matching_version["upload_count"] = matching_version.get("upload_count", 0) + 1
                save_metadata(data)
                return jsonify({"message": "duplicate content", "duplicate": True,
                                "file": file_version_response(existing_item, matching_version)}), 200

            if final_object.exists():
                if final_object.stat().st_size != written:
                    temp_path.unlink(missing_ok=True)
                    return jsonify({"error": "object integrity conflict"}), 500
                temp_path.unlink(missing_ok=True)
            else:
                if object_usage_bytes() + written > TOTAL_CAPACITY:
                    temp_path.unlink(missing_ok=True)
                    return jsonify({"error": "total storage capacity exceeded", "capacity_gb": CONFIG["total_capacity_gb"]}), 507
                os.chmod(temp_path, 0o640)
                os.replace(temp_path, final_object)

            current = now_ts()
            next_version = max((v["version"] for v in (existing_item or {}).get("versions", [])), default=0) + 1
            version = {"id": new_id(), "version": next_version, "sha256": digest,
                       "size": written, "first_uploaded_at": current,
                       "last_uploaded_at": current, "expires_at": current + RETENTION_SECONDS,
                       "upload_count": 1}
            if not existing_item:
                existing_item = {"id": new_id(), "folder_id": folder_id, "name": filename, "versions": []}
                data["files"].append(existing_item)
            existing_item["versions"].append(version)
            save_metadata(data)
            return jsonify({"message": "upload successful", "duplicate": False,
                            "file": file_version_response(existing_item, version)}), 201
    except ValueError:
        temp_path.unlink(missing_ok=True)
        return jsonify({"error": "single file size limit exceeded", "limit_mb": CONFIG["single_file_max_mb"]}), 413
    except OSError as exc:
        temp_path.unlink(missing_ok=True)
        if "capacity" in str(exc):
            return jsonify({"error": "total storage capacity exceeded", "capacity_gb": CONFIG["total_capacity_gb"]}), 507
        return jsonify({"error": "upload failed"}), 500


@app.get("/files/<version_id>")
def download_file(version_id):
    """Download one published file version. Supports Range (206).

    The id is the version id from file_version_response().download_url.
    """
    if not re.fullmatch(r"[a-f0-9]{32}", version_id or ""):
        return jsonify({"error": "file not found"}), 404

    with metadata_lock():
        data = load_metadata()
        item, version = version_by_id(data, version_id)
        if not version:
            return jsonify({"error": "file not found"}), 404
        object_file = object_path(version["sha256"])
        if not object_file.is_file() or object_file.stat().st_size != int(version["size"]):
            return jsonify({"error": "file not found"}), 404
        name = item["name"]

    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    return send_file(
        object_file,
        mimetype=mime,
        as_attachment=True,
        download_name=name,
        conditional=True,
    )


@app.delete("/api/items")
def delete_items():
    """Delete file versions by id. Missing ids are reported, not fatal."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "invalid request"}), 400
    version_ids = body.get("version_ids")
    if (
        not isinstance(version_ids, list)
        or not version_ids
        or not all(isinstance(v, str) for v in version_ids)
    ):
        return jsonify({"error": "version_ids must be a non-empty array of strings"}), 400

    with metadata_lock():
        data = load_metadata()
        removed_versions = 0
        removed_files = 0
        missing = []
        for version_id in version_ids:
            item, version = version_by_id(data, version_id)
            if not version:
                missing.append(version_id)
                continue
            item["versions"] = [
                v for v in item.get("versions", []) if v.get("id") != version_id
            ]
            removed_versions += 1
            if not item["versions"]:
                data["files"].remove(item)
                removed_files += 1
        if removed_versions:
            cleanup_orphan_objects(data)
            save_metadata(data)
        return jsonify({
            "message": "versions deleted",
            "removed_versions": removed_versions,
            "removed_files": removed_files,
            "missing_version_ids": missing,
        })


@app.delete("/api/folders/<folder_id>")
def delete_folder(folder_id):
    """Delete a folder, its subfolders, and every file inside them."""
    if folder_id == "root":
        return jsonify({"error": "the root folder cannot be deleted"}), 400

    with metadata_lock():
        data = load_metadata()
        folder = folder_by_id(data, folder_id)
        if not folder:
            return jsonify({"error": "folder not found"}), 404

        doomed = {folder_id}
        changed = True
        while changed:
            changed = False
            for candidate in data["folders"]:
                if (
                    candidate.get("parent_id") in doomed
                    and candidate.get("id") not in doomed
                ):
                    doomed.add(candidate["id"])
                    changed = True

        removed_files = 0
        for item in list(data["files"]):
            if item.get("folder_id") in doomed:
                data["files"].remove(item)
                removed_files += 1

        removed_folders = 0
        for doomed_id in doomed:
            target = folder_by_id(data, doomed_id)
            if target:
                data["folders"].remove(target)
                removed_folders += 1

        cleanup_orphan_objects(data)
        save_metadata(data)
        return jsonify({
            "message": "folder deleted",
            "removed_files": removed_files,
            "removed_folders": removed_folders,
        })


@app.get("/api/devices/<device_id>")
def get_device(device_id):
    """Look up one device by DeviceID (200) or 404.

    The Web client uses this on page load to sync its display name
    from the server registry (e.g. renamed in another browser). The
    DeviceID hash is recomputed fresh on every upload, so the registry
    is the only binding. For an unnamed hash device the name is null
    and named is false.
    """
    if not isinstance(device_id, str) or not device_id.strip() or len(device_id) > 128:
        return jsonify({"error": "invalid device_id"}), 400
    device_id = normalize_lookup_device_id(device_id)

    with metadata_lock():
        data = load_metadata()
        device = next(
            (d for d in data.get("devices", []) if d.get("device_id") == device_id),
            None,
        )
        if device is None:
            return jsonify({"error": "unknown device"}), 404
        return jsonify({
            "device": {
                "device_id": device["device_id"],
                "device_kind": device.get("device_kind"),
                "name": device.get("name"),
                "named": bool(device.get("name")),
                "shared_group": device.get("shared_group"),
                "completed_uploads": device.get("completed_uploads", 0),
                "updated_at": device.get("updated_at"),
            },
        })


@app.post("/api/devices/bind")
def bind_device():
    """Bind this device_id to another device's folder (shared_group).

    Body: {device_id, target_name, confirm: true}. Explicit confirm is
    required — same-name detection alone never merges. Existing files
    in this device's dirs are migrated into the target folder.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or body.get("confirm") is not True:
        return jsonify({"error": "confirm:true required"}), 400
    device_id = body.get("device_id")
    raw_name = body.get("target_name")
    if not isinstance(device_id, str) or not device_id.strip():
        return jsonify({"error": "invalid device_id"}), 400
    if not isinstance(raw_name, str) or not raw_name.strip():
        return jsonify({"error": "invalid target_name"}), 400
    device_id = normalize_lookup_device_id(device_id)
    target_name = sanitize_folder_name(raw_name)
    with metadata_lock():
        data = load_metadata()
        device = next((d for d in data.get("devices", [])
                       if d.get("device_id") == device_id), None)
        if device is None:
            return jsonify({"error": "unknown device"}), 404
        if find_merge_candidate(data, device_id, target_name) is None \
                and device.get("shared_group") != target_name:
            return jsonify({"error": "unknown target device name"}), 404
        moved = bind_shared_group(data, device, target_name)
        save_metadata(data)
        return jsonify({
            "message": "devices bound to shared folder",
            "merged": True, "moved_items": moved,
            "device": {"device_id": device["device_id"],
                       "device_kind": device.get("device_kind"),
                       "name": device["name"], "named": True,
                       "shared_group": device.get("shared_group"),
                       "updated_at": device["updated_at"]},
        })


@app.post("/api/devices/rename")
def rename_device():
    """Rename a device: registry name + its subdir in every date dir.

    The device's directory name today is its registry name, or the
    DeviceID itself while unnamed (Web hash devices). Renaming updates
    the registry and renames that subdir inside ALL existing date dirs
    (bounded: cleanup keeps at most ~7 days of them), so past days'
    uploads move with the name. Returns 404 for an unknown device
    (e.g. renamed before the first upload — the name is then bound at
    Task creation instead, when the client sends device_name with the
    Task; otherwise it is offered once after the first completed
    upload, for Web).
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "invalid request"}), 400
    device_id = body.get("device_id")
    raw_name = body.get("name")
    if not isinstance(device_id, str) or not device_id.strip():
        return jsonify({"error": "invalid device_id"}), 400
    device_id = normalize_lookup_device_id(device_id)
    if not isinstance(raw_name, str) or not raw_name.strip():
        return jsonify({"error": "invalid device name"}), 400
    if len(raw_name.strip()) > MAX_FOLDER_NAME_LENGTH:
        return jsonify({"error": "device name too long",
                        "limit": MAX_FOLDER_NAME_LENGTH}), 400
    name = sanitize_folder_name(raw_name)
    if not name:
        return jsonify({"error": "invalid device name"}), 400

    with metadata_lock():
        data = load_metadata()
        device = next(
            (d for d in data.get("devices", []) if d.get("device_id") == device_id),
            None,
        )
        if device is None:
            return jsonify({"error": "unknown device"}), 404
        old_display = device.get("name") or device["device_id"]
        candidate = find_merge_candidate(data, device["device_id"], name)
        if candidate is not None and not body.get("confirm_merge"):
            return jsonify({
                "error": "device name already used by another device",
                "merge_candidate": {"name": name, "action": "bind"},
            }), 409
        if candidate is not None:
            moved = bind_shared_group(data, device, name)
            save_metadata(data)
            return jsonify({
                "message": "devices merged into shared folder",
                "merged": True, "moved_items": moved,
                "device": {"device_id": device["device_id"],
                           "device_kind": device.get("device_kind"),
                           "name": device["name"], "named": True,
                           "shared_group": device.get("shared_group"),
                           "updated_at": device["updated_at"]},
                "renamed_folders": [],
            })
        final_name, renamed = rename_device_dirs(
            data, old_display, name, device["device_id"])
        device["name"] = final_name
        if device.get("shared_group"):
            # Renaming a bound device renames the shared folder for all.
            for d in data.get("devices", []):
                if d.get("shared_group") == device["shared_group"]:
                    d["name"] = final_name
                    d["shared_group"] = final_name
                    d["updated_at"] = now_ts()
        device["updated_at"] = now_ts()
        save_metadata(data)
        return jsonify({
            "message": "device renamed",
            "device": {
                "device_id": device["device_id"],
                "device_kind": device.get("device_kind"),
                "name": device["name"],
                "named": True,
                "updated_at": device["updated_at"],
            },
            "renamed_folders": renamed,
        })


# ------------------------------
# Task transfer storage helpers
# ------------------------------

def task_dir(task_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", task_id or ""):
        abort(404)
    return CHUNK_DIR / task_id


def load_task(task_id: str) -> dict:
    path = task_dir(task_id) / "task.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        abort(404)
    if data.get("id") != task_id:
        abort(404)
    return data


def save_task(task: dict) -> None:
    directory = task_dir(task["id"])
    tmp = directory / f".task.{uuid.uuid4().hex}.tmp"
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(task, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, directory / "task.json")


@contextmanager
def task_reservation_lock():
    with TASK_RESERVATION_LOCK_FILE.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def active_task_reserved_bytes() -> int:
    reserved = 0
    for directory in CHUNK_DIR.iterdir():
        if not directory.is_dir() or not re.fullmatch(r"[a-f0-9]{32}", directory.name):
            continue
        try:
            task = json.loads((directory / "task.json").read_text(encoding="utf-8"))
            if task.get("status") in {"UPLOADING", "ASSEMBLING"}:
                reserved += int(task.get("total_bytes", 0))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
    return reserved


@contextmanager
def task_lock(task_id: str):
    directory = task_dir(task_id)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


@app.post("/api/tasks")
def create_task():
    return jsonify({"error": "legacy Task/Batch API is retired; create a new Task using the Task-wide chunk protocol"}), 410


@app.get("/api/tasks/<task_id>")
def get_task(task_id):
    return jsonify({"error": "legacy Task API is retired; use the current Task protocol"}), 410


@app.put("/api/tasks/<task_id>/batches/<batch_id>/files/<file_id>/chunks/<int:chunk_index>")
def put_task_chunk(task_id, batch_id, file_id, chunk_index):
    return jsonify({"error": "legacy Transfer Batch API is retired; use Task-wide chunk API"}), 410


def task_public_v3(task: dict) -> dict:
    received_bytes = sum(int(chunk["size"]) for chunk in task["chunks"] if chunk.get("received"))
    total_bytes = int(task["total_bytes"])
    return {
        "id": task["id"], "status": task["status"],
        "folder_id": task["folder_id"], "device": task.get("device"),
        "file_count": len(task["files"]),
        "total_bytes": total_bytes, "received_bytes": received_bytes,
        "progress": (received_bytes / total_bytes * 100) if total_bytes else 100,
        "created_at": task["created_at"], "updated_at": task["updated_at"],
        "files": [
            {"id": item["id"], "name": item["name"], "source_name": item.get("source_name", item["name"]),
             "size": item["size"], "offset": item["offset"], "sha256": item.get("sha256")}
            for item in task["files"]
        ],
        "chunk_size_bytes": CHUNK_SIZE_BYTES,
        "chunks": [
            {"index": chunk["index"], "size": chunk["size"],
             "segments": chunk["segments"], "received": bool(chunk.get("received")),
             "sha256": chunk.get("sha256")}
            for chunk in task["chunks"]
        ],
    }


def create_task_v3():
    if request.content_length is None or request.content_length > TASK_METADATA_MAX_BYTES:
        return jsonify({"error": "task metadata request exceeds limit",
                        "limit_bytes": TASK_METADATA_MAX_BYTES}), 413
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "invalid task request"}), 400
    files = body.get("files")
    device_id = body.get("device_id")
    device_kind = body.get("device_kind")
    if device_id is not None:
        if not isinstance(device_id, str) or not device_id.strip() or len(device_id) > 128:
            return jsonify({"error": "invalid device_id"}), 400
        try:
            device_id, device_kind = validate_device_identity(
                device_id, device_kind)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    elif device_kind is not None:
        return jsonify({"error": "device_kind requires device_id"}), 400
    # B-01 (stricter, fix round 2; presence check hardened in fix
    # round 3): v3 Task creation REQUIRES a valid device_id — the
    # server derives folder_id from it (root/<today>/<device>) and
    # writes it into the Task. ANY client-specified folder_id (root
    # OR non-root) is rejected with 400: clients must not specify
    # where files land. The check is PRESENCE, not value: a
    # "folder_id" key present with a null value is still a 400
    # (a .get() is-not-None check would let null through). No
    # device_id, an empty device_id, or a malformed device_id is
    # a 400.
    if "folder_id" in body:
        return jsonify({"error": "folder_id must not be specified; "
                        "send device_id and the server resolves the "
                        "upload folder"}), 400
    if not device_id:
        return jsonify({"error": "device_id is required"}), 400
    folder_id = None
    # Optional display name, bound at creation when the device is
    # still unnamed (renamed before its first upload). For Web (hash)
    # devices an already-named device ignores it (the registry wins);
    # for iOS (UUID) devices it is the display name and updates the
    # entry when it changes. Ignored when no device_id is sent.
    # Empty string counts as absent.
    device_name = body.get("device_name")
    if device_id and device_name is not None:
        if not isinstance(device_name, str):
            return jsonify({"error": "invalid device_name"}), 400
        device_name = device_name.strip()
        if not device_name:
            device_name = None
        elif len(device_name) > MAX_FOLDER_NAME_LENGTH:
            return jsonify({"error": "invalid device_name"}), 400
    else:
        device_name = None
    if not isinstance(files, list) or not files:
        return jsonify({"error": "files must be a non-empty array"}), 400

    normalized = []
    total = 0
    used_names = set()
    for raw in files:
        if not isinstance(raw, dict):
            return jsonify({"error": "invalid file descriptor"}), 400
        size = raw.get("size")
        raw_name = raw.get("name", "")
        if not isinstance(raw_name, str):
            return jsonify({"error": "file name must be a string"}), 400
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            return jsonify({"error": "file size must be a non-negative integer"}), 400
        source_name = sanitize_filename(raw_name)
        final_name = source_name
        suffix = Path(source_name).suffix
        stem = source_name[:-len(suffix)] if suffix else source_name
        serial = 2
        while final_name.casefold() in used_names:
            tail = f" ({serial})"
            available = max(1, MAX_FILENAME_LENGTH - len(suffix) - len(tail))
            final_name = stem[:available] + tail + suffix
            serial += 1
        used_names.add(final_name.casefold())
        normalized.append({
            "id": new_id(), "name": final_name, "source_name": raw_name,
            "size": size, "offset": total, "sha256": None,
        })
        total += size
        if total > TASK_MAX_BYTES:
            return jsonify({"error": "task total size limit exceeded",
                            "limit_bytes": TASK_MAX_BYTES}), 413

    with metadata_lock():
        data = load_metadata()
        device_info = None
        # A device upload always resolves to root/<today>/<device>,
        # never to root and never to a folder the client chose. The
        # date dir is created here when missing.
        folder_id, device_info, changed = resolve_device_upload_folder(
            data, device_id, device_name, device_kind)
        if changed:
            save_metadata(data)

    chunks = []
    chunk_count = (total + CHUNK_SIZE_BYTES - 1) // CHUNK_SIZE_BYTES
    for index in range(chunk_count):
        chunk_start = index * CHUNK_SIZE_BYTES
        chunk_end = min(total, chunk_start + CHUNK_SIZE_BYTES)
        segments = []
        for item in normalized:
            file_start = item["offset"]
            file_end = file_start + item["size"]
            overlap_start = max(chunk_start, file_start)
            overlap_end = min(chunk_end, file_end)
            if overlap_start < overlap_end:
                segments.append({
                    "file_id": item["id"],
                    "file_offset": overlap_start - file_start,
                    "chunk_offset": overlap_start - chunk_start,
                    "size": overlap_end - overlap_start,
                })
        chunks.append({
            "index": index, "size": chunk_end - chunk_start,
            "segments": segments, "received": False, "sha256": None,
        })

    task_id = new_id()
    task = {
        "id": task_id, "schema": 3, "status": "UPLOADING",
        "folder_id": folder_id, "device": device_info,
        "files": normalized, "chunks": chunks,
        "total_bytes": total, "created_at": now_ts(), "updated_at": now_ts(),
    }
    directory = task_dir(task_id)
    with task_reservation_lock():
        with metadata_lock():
            used = object_usage_bytes()
        reserved = active_task_reserved_bytes()
        logical_available = max(0, TOTAL_CAPACITY - used - reserved)
        physical_free = shutil.disk_usage(UPLOAD_DIR).free
        physical_required = total * 2 + 64 * 1024 * 1024
        if total > logical_available or physical_free < physical_required:
            return jsonify({"error": "insufficient capacity for task reservation",
                            "logical_available_bytes": logical_available,
                            "physical_free_bytes": physical_free,
                            "physical_required_bytes": physical_required}), 507
        directory.mkdir(parents=True, mode=0o700)
        (directory / "chunks").mkdir(mode=0o700)
        save_task(task)

    return jsonify({
        "task": task_public_v3(task),
        "chunk_size_bytes": CHUNK_SIZE_BYTES,
        "task_max_bytes": TASK_MAX_BYTES,
        "http_max_request_bytes": HTTP_MAX_REQUEST_BYTES,
    }), 201


def get_task_v3(task_id):
    with task_lock(task_id):
        task = load_task(task_id)
        if task.get("schema") != 3:
            return jsonify({"error": "this task uses a retired transfer protocol; create a new Task"}), 409
        return jsonify({"task": task_public_v3(task)})


def put_task_chunk_v3(task_id, chunk_index):
    body_size = request.content_length
    if body_size is None or body_size > HTTP_MAX_REQUEST_BYTES:
        return jsonify({"error": "chunk request exceeds HTTP request limit"}), 413

    with task_lock(task_id):
        task = load_task(task_id)
        if task.get("schema") != 3 or task["status"] != "UPLOADING":
            return jsonify({"error": "task is not accepting chunks"}), 409
        if chunk_index < 0 or chunk_index >= len(task["chunks"]):
            return jsonify({"error": "chunk not found"}), 404
        expected_size = task["chunks"][chunk_index]["size"]
        if body_size != expected_size:
            return jsonify({"error": "chunk length mismatch",
                            "expected_bytes": expected_size,
                            "received_bytes": body_size}), 400
        # Do not trust the received flag alone. Stream and hash every retry so
        # an idempotent replay is accepted only when its bytes are identical.

    expected_client_digest = request.headers.get("X-Chunk-SHA256", "").lower()
    if not re.fullmatch(r"[a-f0-9]{64}", expected_client_digest):
        return jsonify({"error": "missing or invalid X-Chunk-SHA256"}), 400

    chunk_dir = task_dir(task_id) / "chunks"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    chunk_path = chunk_dir / f"{chunk_index:08d}.part"
    tmp = chunk_dir / f".{chunk_index:08d}.{uuid.uuid4().hex}.tmp"
    digest = hashlib.sha256()
    written = 0
    try:
        # Stream request bytes to disk; do not retain a 50 MiB payload in RAM.
        with tmp.open("wb") as out:
            while True:
                block = request.stream.read(1024 * 1024)
                if not block:
                    break
                written += len(block)
                if written > expected_size:
                    return jsonify({"error": "chunk request exceeds planned size"}), 413
                digest.update(block)
                out.write(block)
            if written != expected_size:
                return jsonify({"error": "chunk body ended before planned size",
                                "expected_bytes": expected_size,
                                "received_bytes": written}), 400
            out.flush()
            os.fsync(out.fileno())
        chunk_digest = digest.hexdigest()
        if chunk_digest != expected_client_digest:
            return jsonify({"error": "chunk SHA-256 does not match client digest"}), 422

        with task_lock(task_id):
            task = load_task(task_id)
            if task.get("schema") != 3 or task["status"] != "UPLOADING":
                return jsonify({"error": "task is no longer accepting chunks"}), 409
            chunk = task["chunks"][chunk_index]
            if chunk.get("received"):
                if chunk.get("sha256") != chunk_digest:
                    return jsonify({"error": "chunk conflict"}), 409
                return jsonify({"message": "chunk already received", "duplicate": True,
                                "sha256": chunk_digest}), 200
            os.replace(tmp, chunk_path)
            chunk["received"] = True
            chunk["sha256"] = chunk_digest
            task["updated_at"] = now_ts()
            save_task(task)
        return jsonify({"message": "chunk stored", "duplicate": False,
                        "sha256": chunk_digest}), 201
    finally:
        tmp.unlink(missing_ok=True)


@app.post("/api/tasks/<task_id>/complete", endpoint="complete_task")
def complete_task_v3(task_id):
    with task_lock(task_id):
        task = load_task(task_id)
        if task.get("schema") != 3:
            return jsonify({"error": "unsupported task schema"}), 409
        if task["status"] == "COMPLETED":
            # A replay is not a first-completion event: report
            # first_completed=false in THIS response only. The stored
            # Task keeps its historical flag (and the registry count
            # stays untouched) — do not save_task() here.
            public = task_public_v3(task)
            if public.get("device") is not None:
                public["device"] = dict(public["device"])
                public["device"]["first_completed"] = False
            return jsonify({"message": "task already completed",
                            "task": public,
                            "files": task.get("results", [])}), 200
        if not all(chunk.get("received") for chunk in task["chunks"]):
            return jsonify({"error": "task has missing chunks",
                            "task": task_public_v3(task)}), 409
        task["status"] = "ASSEMBLING"
        task["updated_at"] = now_ts()
        save_task(task)

        staged = []
        try:
            chunk_paths = []
            for chunk in task["chunks"]:
                part = task_dir(task_id) / "chunks" / f"{chunk['index']:08d}.part"
                if not part.is_file() or part.stat().st_size != chunk["size"]:
                    raise ValueError("chunk file missing or size mismatch")
                check = hashlib.sha256()
                with part.open("rb") as src:
                    while True:
                        block = src.read(1024 * 1024)
                        if not block:
                            break
                        check.update(block)
                if check.hexdigest() != chunk["sha256"]:
                    raise ValueError("chunk SHA-256 mismatch")
                chunk_paths.append(part)

            for item in task["files"]:
                temp = UPLOAD_DIR / f".task-assemble-{uuid.uuid4().hex}.part"
                digest = hashlib.sha256()
                written = 0
                file_start = item["offset"]
                file_end = file_start + item["size"]
                with temp.open("wb") as out:
                    for chunk in task["chunks"]:
                        chunk_start = chunk["index"] * CHUNK_SIZE_BYTES
                        chunk_end = chunk_start + chunk["size"]
                        overlap_start = max(file_start, chunk_start)
                        overlap_end = min(file_end, chunk_end)
                        if overlap_start >= overlap_end:
                            continue
                        source_offset = overlap_start - chunk_start
                        remaining = overlap_end - overlap_start
                        with chunk_paths[chunk["index"]].open("rb") as src:
                            src.seek(source_offset)
                            while remaining:
                                block = src.read(min(1024 * 1024, remaining))
                                if not block:
                                    raise ValueError("unexpected end of chunk while assembling file")
                                out.write(block)
                                digest.update(block)
                                written += len(block)
                                remaining -= len(block)
                    out.flush()
                    os.fsync(out.fileno())
                if written != item["size"]:
                    raise ValueError("assembled file size mismatch")
                staged.append((item, temp, digest.hexdigest(), written))
        except Exception as exc:
            for _, temp, _, _ in staged:
                temp.unlink(missing_ok=True)
            task["status"] = "UPLOADING"
            task["error"] = str(exc)
            task["updated_at"] = now_ts()
            save_task(task)
            return jsonify({"error": "assembly or chunk integrity check failed; task remains resumable",
                            "detail": str(exc)}), 500

        # Whether this completion was the device's first completed
        # upload (drives the once-only rename popup). Set inside the
        # metadata lock below; defaults keep the Task's creation-time
        # device view when there is no device.
        first_completed = False
        device_entry = None
        try:
            with metadata_lock():
                data = load_metadata()
                results = []
                if task_id in data.get("task_commits", {}):
                    for item, temp, digest, size in staged:
                        existing = find_logical_file(data, task["folder_id"], item["name"])
                        version = next((v for v in (existing or {}).get("versions", [])
                                        if v.get("sha256") == digest), None)
                        if not existing or not version or not object_path(digest).is_file():
                            raise OSError("committed task recovery integrity check failed")
                        if object_path(digest).stat().st_size != size:
                            raise OSError("committed task object size mismatch")
                        temp.unlink(missing_ok=True)
                        results.append(file_version_response(existing, version))
                    # Recovery replay of a task whose files were already
                    # committed by a crashed earlier attempt: that
                    # attempt bumped the completed-upload count in the
                    # same metadata save as the task_commits entry, so
                    # do NOT bump again — just refresh the view.
                    device_id = (task.get("device") or {}).get("device_id")
                    if device_id:
                        device_entry = next(
                            (d for d in data.get("devices", [])
                             if d.get("device_id") == device_id),
                            None,
                        )
                        if device_entry is not None:
                            first_completed = device_entry.get("completed_uploads", 0) == 1
                else:
                    if not folder_by_id(data, task["folder_id"]):
                        raise LookupError("target folder no longer exists")
                    needed_hashes = {
                        digest: size for _, _, digest, size in staged
                        if not object_path(digest).exists()
                    }
                    needed = sum(needed_hashes.values())
                    if object_usage_bytes() + needed > TOTAL_CAPACITY:
                        raise OSError("capacity exceeded")
                    for item, temp, digest, size in staged:
                        final_object = object_path(digest)
                        existing = find_logical_file(data, task["folder_id"], item["name"])
                        if final_object.exists():
                            if final_object.stat().st_size != size:
                                raise OSError("object integrity conflict")
                            temp.unlink(missing_ok=True)
                        else:
                            os.chmod(temp, 0o640)
                            os.replace(temp, final_object)
                        current = now_ts()
                        same = next((v for v in (existing or {}).get("versions", [])
                                     if v.get("sha256") == digest), None)
                        if same:
                            same["last_uploaded_at"] = current
                            same["expires_at"] = current + RETENTION_SECONDS
                            same["upload_count"] = same.get("upload_count", 0) + 1
                            version = same
                        else:
                            version = {
                                "id": new_id(),
                                "version": max((v["version"] for v in (existing or {}).get("versions", [])), default=0) + 1,
                                "sha256": digest, "size": size,
                                "first_uploaded_at": current,
                                "last_uploaded_at": current,
                                "expires_at": current + RETENTION_SECONDS,
                                "upload_count": 1,
                            }
                            if not existing:
                                existing = {"id": new_id(), "folder_id": task["folder_id"],
                                            "name": item["name"], "versions": []}
                                data["files"].append(existing)
                            existing["versions"].append(version)
                        results.append(file_version_response(existing, version))
                    # Fresh commit: count this completed upload for the
                    # device (first_completed drives the once-only
                    # rename popup). Saved together with the
                    # task_commits entry below.
                    device_id = (task.get("device") or {}).get("device_id")
                    if device_id:
                        first_completed, device_entry = note_device_completed_upload(data, device_id)
                    data.setdefault("task_commits", {})[task_id] = now_ts()
                    save_metadata(data)

            # Refresh the Task's stored device view from the registry so
            # the complete response (and later GET task) carries the
            # post-completion count and first_completed flag.
            if task.get("device") is not None and device_entry is not None:
                task["device"]["named"] = device_is_named(device_entry)
                task["device"]["name"] = (
                    device_entry.get("name") if task["device"]["named"] else None)
                task["device"]["dir_name"] = (
                    device_entry.get("name") or task["device"].get("dir_name"))
                task["device"]["completed_uploads"] = device_entry.get("completed_uploads", 0)
                task["device"]["first_completed"] = first_completed
            for item, _, digest, _ in staged:
                item["sha256"] = digest
            task["status"] = "COMPLETED"
            task["completed_at"] = now_ts()
            task["updated_at"] = now_ts()
            task["results"] = results
            save_task(task)
            for index in range(len(task["chunks"])):
                (task_dir(task_id) / "chunks" / f"{index:08d}.part").unlink(missing_ok=True)
            return jsonify({"message": "task completed", "files": results,
                            "task": task_public_v3(task)}), 201
        except LookupError as exc:
            for _, temp, _, _ in staged:
                temp.unlink(missing_ok=True)
            task["status"] = "FAILED"
            task["error"] = str(exc)
            task["updated_at"] = now_ts()
            save_task(task)
            return jsonify({"error": str(exc)}), 404
        except OSError as exc:
            for _, temp, _, _ in staged:
                temp.unlink(missing_ok=True)
            task["status"] = "UPLOADING"
            task["error"] = str(exc)
            task["updated_at"] = now_ts()
            save_task(task)
            code = 507 if "capacity" in str(exc) else 500
            return jsonify({"error": "total storage capacity exceeded" if code == 507
                            else "task commit failed"}), code


def legacy_batch_chunk_gone(task_id, batch_id, file_id, chunk_index):
    return jsonify({"error": "legacy Transfer Batch API is retired; use Task-wide chunk API"}), 410


# Rebind the existing Task endpoints to the current schema and add the
# Task-wide chunk endpoint. The legacy batch URL is retained only as a 410
# response so old clients fail explicitly rather than writing incompatible data.
app.view_functions["create_task"] = create_task_v3
app.view_functions["get_task"] = get_task_v3
app.view_functions["put_task_chunk"] = legacy_batch_chunk_gone
app.view_functions["complete_task"] = complete_task_v3
app.add_url_rule(
    "/api/tasks/<task_id>/chunks/<int:chunk_index>",
    endpoint="put_task_chunk_v3",
    view_func=put_task_chunk_v3,
    methods=["PUT"],
)


if __name__ == "__main__":
    app.run(
        host=BIND,
        port=PORT,
        debug=False,
        threaded=True,
    )
