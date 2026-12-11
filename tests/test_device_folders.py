"""Regression tests for the date/device upload flow (2026-11-27).

Upload path is root/<YYYY-MM-DD, Asia/Shanghai>/<device>/. The date
dir is created lazily on Task creation; the device subdir under it is
resolved from the DeviceID sent with the Task:
- Web: a 64-hex SHA-256 hash of the 7-signal cross-browser
  fingerprint, computed fresh on every upload and never stored on
  the client. Unnamed until renamed; the hash itself is the dir name
  until then. The server counts completed uploads per device and
  reports first_completed=true only on the device's first completed
  upload (the rename popup shows exactly once, on that upload).
- iOS: a UUID generated once by the v9 script (UUID.string()) and kept
  in the Scriptable Keychain ("xfile-device-id"); the human device
  NAME is sent separately as device_name and is only the display /
  folder name — never the identity, never a raw UUID in a folder.
  Two same-named iPhones therefore get different registry entries
  and different folders.
No device_id is rejected: v3 Task creation requires a device_id and
the server derives the folder. Cleanup is
unchanged (7-day per-file expiry; a dir is removed only when empty
AND older than the retention).
"""
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

TEST_ROOT = Path(tempfile.mkdtemp(prefix="xfile-device-folders-"))
CONFIG_PATH = TEST_ROOT / "config.json"
CONFIG_PATH.write_text(json.dumps({
    "bind": "127.0.0.1",
    "port": 9002,
    "upload_dir": str(TEST_ROOT / "uploads"),
    "single_file_max_mb": 100,
    "total_capacity_gb": 30,
    "retention_hours": 168,
    "max_filename_length": 240,
}), encoding="utf-8")
os.environ["XFILE_CONFIG_PATH"] = str(CONFIG_PATH)
os.environ["XFILE_BASE_DIR"] = str(TEST_ROOT)

import app as xfile  # noqa: E402


def hash_device_id(letter):
    return letter * 64


IOS_UUID_1 = "11111111-1111-4111-8111-111111111111"
IOS_UUID_2 = "22222222-2222-4222-8222-222222222222"
IOS_UUID_3 = "33333333-3333-4333-8333-333333333333"


class DeviceDateFolderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = xfile.app.test_client()

    def setUp(self):
        # Isolate each test: wipe metadata, objects, tasks and temp files.
        for child in xfile.UPLOAD_DIR.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        xfile.OBJECT_DIR.mkdir(parents=True, exist_ok=True)
        xfile.CHUNK_DIR.mkdir(parents=True, exist_ok=True)
        self._real_today = xfile.today_shanghai

    def tearDown(self):
        # Never leak a frozen date into the other test modules: they
        # share this app module in one discover run.
        xfile.today_shanghai = self._real_today

    def set_today(self, date_str):
        xfile.today_shanghai = lambda: date_str

    def create_device_task(self, device_id, files, folder_id=None, device_name=None,
                           device_kind=None):
        body = {"files": files}
        if device_id is not None:
            body["device_id"] = device_id
        if device_name is not None:
            body["device_name"] = device_name
        if device_kind is not None:
            body["device_kind"] = device_kind
        if folder_id is not None:
            body["folder_id"] = folder_id
        return self.client.post("/api/tasks", json=body)

    def make_folder(self, name):
        response = self.client.post("/api/folders", json={
            "parent_id": "root", "name": name})
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        return response.get_json()["folder"]["id"]

    def finish_task(self, task, contents):
        stream = b"".join(contents)
        chunk_size = task["chunk_size_bytes"]
        for chunk in task["chunks"]:
            start = chunk["index"] * chunk_size
            payload = stream[start:start + chunk["size"]]
            digest = hashlib.sha256(payload).hexdigest()
            response = self.client.put(
                f"/api/tasks/{task['id']}/chunks/{chunk['index']}",
                data=payload,
                content_type="application/octet-stream",
                headers={"X-Chunk-SHA256": digest},
            )
            self.assertIn(response.status_code, (200, 201),
                          response.get_data(as_text=True))
        response = self.client.post(f"/api/tasks/{task['id']}/complete")
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        return response.get_json()

    def device_registry(self):
        return xfile.load_metadata().get("devices", [])

    def folder_path(self, folder_id):
        return xfile.folder_path(xfile.load_metadata(), folder_id)

    def child_folder_names(self, parent_id="root"):
        data = xfile.load_metadata()
        return [f["name"] for f in data["folders"]
                if f.get("parent_id") == parent_id]

    def test_shanghai_date_is_used(self):
        # Asia/Shanghai is UTC+8 year-round. The VPS runs on UTC, so
        # the date must come from the Shanghai tz, not server local time.
        now_utc = datetime.now(timezone.utc)
        offset = xfile.SHANGHAI_TZ.utcoffset(now_utc)
        self.assertEqual(offset, timedelta(hours=8))
        expected_before = (now_utc + timedelta(hours=8)).date().isoformat()
        got = xfile.today_shanghai()
        expected_after = (datetime.now(timezone.utc) + timedelta(hours=8)).date().isoformat()
        self.assertIn(got, {expected_before, expected_after})

    def test_device_name_bound_at_task_creation(self):
        # B2: renamed before the first upload — the name rides with
        # Task creation and binds, so the rename popup never asks again.
        device = hash_device_id("a")
        response = self.create_device_task(
            device, [{"name": "a.txt", "size": 1}], device_name="家里")
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        task = response.get_json()["task"]
        today = xfile.today_shanghai()
        self.assertEqual(self.folder_path(task["folder_id"]), [today, "家里"])
        self.assertTrue(task["device"]["named"])
        self.assertEqual(task["device"]["name"], "家里")
        self.assertEqual(self.device_registry()[0]["name"], "家里")
        # Completing reports named=True: the popup condition (unnamed
        # AND first_completed) can never fire for this device.
        done = self.finish_task(task, [b"x"])
        completed = done["task"]["device"]
        self.assertTrue(completed["first_completed"])
        self.assertTrue(completed["named"])
        self.assertEqual(completed["name"], "家里")
        # A later Task without device_name still resolves to 家里.
        again = self.create_device_task(device, [{"name": "b.txt", "size": 1}])
        self.assertEqual(again.get_json()["task"]["folder_id"], task["folder_id"])

    def test_device_name_ignored_when_already_named(self):
        device = hash_device_id("b")
        first = self.create_device_task(
            device, [{"name": "a.txt", "size": 1}], device_name="家里")
        self.assertEqual(first.get_json()["task"]["device"]["name"], "家里")
        # The registry wins: a different device_name later cannot
        # rename the device behind the rename endpoint's back.
        second = self.create_device_task(
            device, [{"name": "b.txt", "size": 1}], device_name="单位")
        self.assertEqual(second.get_json()["task"]["device"]["name"], "家里")
        self.assertEqual(second.get_json()["task"]["folder_id"],
                         first.get_json()["task"]["folder_id"])

    def test_device_name_validation(self):
        device = hash_device_id("c")
        # Non-string device_name: 400.
        response = self.client.post("/api/tasks", json={
            "device_id": device, "device_name": 123,
            "files": [{"name": "a.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        # Overlong device_name: 400.
        response = self.create_device_task(
            device, [{"name": "a.txt", "size": 1}], device_name="x" * 101)
        self.assertEqual(response.status_code, 400)
        # Empty device_name counts as absent: 201, still unnamed.
        response = self.create_device_task(
            device, [{"name": "a.txt", "size": 1}], device_name="   ")
        self.assertEqual(response.status_code, 201)
        self.assertFalse(response.get_json()["task"]["device"]["named"])
        # device_name without device_id: 400 — a Task requires a
        # device_id, and device_name alone does not supply one.
        response = self.client.post("/api/tasks", json={
            "device_name": "家里",
            "files": [{"name": "a.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)

    def test_ios_uuid_disambiguated_against_registry(self):
        # B-02: a Web device renamed to 家里 holds the name in the
        # registry; an iOS device (UUID identity) arriving with the
        # same display name must take 家里 (2), not merge into the
        # Web device's folder. The folder name is never the raw UUID.
        web = hash_device_id("d")
        self.create_device_task(web, [{"name": "a.txt", "size": 1}])
        self.client.post("/api/devices/rename", json={
            "device_id": web, "name": "家里"})
        response = self.create_device_task(
            IOS_UUID_1, [{"name": "b.txt", "size": 1}], device_name="家里")
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        today = xfile.today_shanghai()
        self.assertEqual(
            self.folder_path(response.get_json()["task"]["folder_id"]),
            [today, "家里 (2)"])
        self.assertNotIn(IOS_UUID_1,
                         self.folder_path(response.get_json()["task"]["folder_id"]))
        registry = {d["device_id"]: d for d in self.device_registry()}
        self.assertEqual(registry[IOS_UUID_1]["name"], "家里 (2)")
        self.assertEqual(registry[web]["name"], "家里")
        # The same iOS device (same UUID) keeps its disambiguated folder.
        again = self.create_device_task(
            IOS_UUID_1, [{"name": "c.txt", "size": 1}], device_name="家里")
        self.assertEqual(
            again.get_json()["task"]["folder_id"],
            response.get_json()["task"]["folder_id"])

    def test_rename_uniqueness_against_registry_after_cleanup(self):
        # S3: the registry — not folder existence — decides uniqueness.
        # An iOS device's folders were cleaned up, but its registry
        # entry still holds the name; renaming another device to it
        # must still disambiguate.
        self.create_device_task(
            IOS_UUID_1, [{"name": "a.txt", "size": 1}], device_name="家里")
        # Simulate cleanup removing the iOS device's folders (its
        # files expired and the empty dirs were removed); the registry
        # entry survives.
        with xfile.metadata_lock():
            data = xfile.load_metadata()
            data["folders"] = [
                f for f in data["folders"]
                if not (f.get("name") == "家里" and f.get("parent_id") != "root")]
            xfile.save_metadata(data)
        self.assertEqual(self.device_registry()[0]["device_id"], IOS_UUID_1)
        self.assertEqual(self.device_registry()[0]["name"], "家里")
        web = hash_device_id("e")
        self.create_device_task(web, [{"name": "b.txt", "size": 1}])
        renamed = self.client.post("/api/devices/rename", json={
            "device_id": web, "name": "家里"})
        # 2026-12-10 shared-folder: same name now prompts to merge (409)
        # instead of silently disambiguating; registry still decides.
        self.assertEqual(renamed.status_code, 409, renamed.get_data(as_text=True))
        self.assertEqual(renamed.get_json()["merge_candidate"]["name"], "家里")

    def test_hash_device_creates_date_and_device_dirs(self):
        today = xfile.today_shanghai()
        device = hash_device_id("a")
        response = self.create_device_task(
            device, [{"name": "a.txt", "size": 4}])
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        task = response.get_json()["task"]
        self.assertNotEqual(task["folder_id"], "root")
        self.assertEqual(self.folder_path(task["folder_id"]), [today, device])
        self.assertEqual(task["device"]["device_id"], device)
        self.assertEqual(task["device"]["date"], today)
        self.assertEqual(task["device"]["dir_name"], device)
        self.assertFalse(task["device"]["named"])
        self.assertIsNone(task["device"]["name"])
        registry = self.device_registry()
        self.assertEqual(len(registry), 1)
        self.assertEqual(registry[0]["device_id"], device)
        self.assertIsNone(registry[0]["name"])
        self.assertIn(today, self.child_folder_names())
        self.assertIn(device, self.child_folder_names(
            self._folder_id_by_path([today])))
        self.finish_task(task, [b"data"])
        state = self.client.get(
            f"/api/state?folder_id={task['folder_id']}").get_json()
        self.assertEqual([item["name"] for item in state["files"]], ["a.txt"])
        root_state = self.client.get("/api/state?folder_id=root").get_json()
        self.assertEqual(root_state["files"], [])

    def _folder_id_by_path(self, path):
        data = xfile.load_metadata()
        parent_id = "root"
        for name in path:
            folder = next(
                (f for f in data["folders"]
                 if f.get("parent_id") == parent_id and f.get("name") == name),
                None)
            self.assertIsNotNone(folder, f"missing folder {name} under {parent_id}")
            parent_id = folder["id"]
        return parent_id

    def test_hash_device_reuses_same_dir(self):
        device = hash_device_id("b")
        first = self.create_device_task(
            device, [{"name": "one.txt", "size": 1}])
        second = self.create_device_task(
            device, [{"name": "two.txt", "size": 1}])
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(first.get_json()["task"]["folder_id"],
                         second.get_json()["task"]["folder_id"])
        self.assertEqual(len(self.device_registry()), 1)

    def test_ios_uuid_uses_device_name_as_dir(self):
        # B-02: the UUID is the identity; the human name is the dir.
        today = xfile.today_shanghai()
        response = self.create_device_task(
            IOS_UUID_1, [{"name": "p.txt", "size": 1}], device_name="家里iPhone")
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        task = response.get_json()["task"]
        self.assertEqual(self.folder_path(task["folder_id"]), [today, "家里iPhone"])
        self.assertNotIn(IOS_UUID_1, self.folder_path(task["folder_id"]))
        self.assertTrue(task["device"]["named"])
        self.assertEqual(task["device"]["name"], "家里iPhone")
        self.assertEqual(task["device"]["device_id"], IOS_UUID_1)
        registry = self.device_registry()
        self.assertEqual(registry[0]["device_id"], IOS_UUID_1)
        self.assertEqual(registry[0]["name"], "家里iPhone")

    def test_ios_uuid_without_name_uses_default_name(self):
        # B-02: no device_name -> the folder is the default
        # "未命名设备" (uniquified), never the raw UUID.
        today = xfile.today_shanghai()
        first = self.create_device_task(
            IOS_UUID_1, [{"name": "p.txt", "size": 1}])
        self.assertEqual(first.status_code, 201, first.get_data(as_text=True))
        task = first.get_json()["task"]
        self.assertEqual(self.folder_path(task["folder_id"]), [today, "未命名设备"])
        self.assertFalse(task["device"]["named"])
        self.assertIsNone(task["device"]["name"])
        # A second unnamed iOS device must not share the folder.
        second = self.create_device_task(
            IOS_UUID_2, [{"name": "q.txt", "size": 1}])
        self.assertEqual(
            self.folder_path(second.get_json()["task"]["folder_id"]),
            [today, "未命名设备 (2)"])
        self.assertNotEqual(first.get_json()["task"]["folder_id"],
                           second.get_json()["task"]["folder_id"])
        self.assertEqual(len(self.device_registry()), 2)

    def test_ios_rename_via_device_name_keeps_same_entry(self):
        # B-02(c): a renamed iPhone keeps the same UUID and the same
        # registry entry; only its display name (and new uploads'
        # folder) changes.
        self.create_device_task(
            IOS_UUID_1, [{"name": "a.txt", "size": 1}], device_name="iPhone")
        self.assertEqual(len(self.device_registry()), 1)
        self.assertEqual(self.device_registry()[0]["name"], "iPhone")
        first_folder = self.create_device_task(
            IOS_UUID_1, [{"name": "b.txt", "size": 1}],
            device_name="iPhone Pro").get_json()["task"]["folder_id"]
        self.assertEqual(len(self.device_registry()), 1)
        self.assertEqual(self.device_registry()[0]["device_id"], IOS_UUID_1)
        self.assertEqual(self.device_registry()[0]["name"], "iPhone Pro")
        today = xfile.today_shanghai()
        self.assertEqual(self.folder_path(first_folder), [today, "iPhone Pro"])

    def test_rename_renames_across_date_dirs(self):
        device = hash_device_id("c")
        self.set_today("2026-11-26")
        first = self.create_device_task(
            device, [{"name": "a.txt", "size": 1}])
        first_folder = first.get_json()["task"]["folder_id"]
        self.set_today("2026-11-27")
        second = self.create_device_task(
            device, [{"name": "b.txt", "size": 1}])
        second_folder = second.get_json()["task"]["folder_id"]
        self.assertNotEqual(first_folder, second_folder)
        self.assertEqual(
            self.folder_path(first_folder), ["2026-11-26", device])
        self.assertEqual(
            self.folder_path(second_folder), ["2026-11-27", device])

        renamed = self.client.post("/api/devices/rename", json={
            "device_id": device, "name": "家里"})
        self.assertEqual(renamed.status_code, 200, renamed.get_data(as_text=True))
        body = renamed.get_json()
        self.assertEqual(body["device"]["name"], "家里")
        self.assertEqual(len(body["renamed_folders"]), 2)
        self.assertEqual(
            {entry["date"] for entry in body["renamed_folders"]},
            {"2026-11-26", "2026-11-27"})
        # Both date dirs now hold "家里"; the hash dir name is gone.
        self.assertEqual(
            self.child_folder_names(self._folder_id_by_path(["2026-11-26"])),
            ["家里"])
        self.assertEqual(
            self.child_folder_names(self._folder_id_by_path(["2026-11-27"])),
            ["家里"])
        self.assertEqual(self.device_registry()[0]["name"], "家里")
        # The next upload resolves to the same (renamed) folder.
        again = self.create_device_task(
            device, [{"name": "c.txt", "size": 1}])
        self.assertEqual(again.get_json()["task"]["folder_id"], second_folder)
        self.assertEqual(
            self.folder_path(second_folder), ["2026-11-27", "家里"])

    def test_rename_to_taken_name_disambiguated(self):
        self.set_today("2026-11-27")
        first = self.create_device_task(
            hash_device_id("d"), [{"name": "a.txt", "size": 1}])
        second = self.create_device_task(
            hash_device_id("e"), [{"name": "b.txt", "size": 1}])
        self.assertEqual(self.client.post("/api/devices/rename", json={
            "device_id": hash_device_id("d"), "name": "家里"}).status_code, 200)
        renamed = self.client.post("/api/devices/rename", json={
            "device_id": hash_device_id("e"), "name": "家里"})
        # 2026-12-10 shared-folder: rename to a taken name returns 409
        # merge_candidate; without confirm_merge nothing is merged and
        # the second device keeps its own (hash) folder.
        self.assertEqual(renamed.status_code, 409, renamed.get_data(as_text=True))
        self.assertEqual(renamed.get_json()["merge_candidate"]["name"], "家里")
        names = self.child_folder_names(self._folder_id_by_path(["2026-11-27"]))
        self.assertEqual(sorted(names), sorted(["家里", hash_device_id("e")]))
        self.assertEqual(
            self.folder_path(second.get_json()["task"]["folder_id"]),
            ["2026-11-27", hash_device_id("e")])
        self.assertEqual(
            self.folder_path(first.get_json()["task"]["folder_id"]),
            ["2026-11-27", "家里"])

    def test_rename_rejects_bad_requests(self):
        self.assertEqual(self.client.post("/api/devices/rename", json={
            "device_id": "no-such-device", "name": "x"}).status_code, 404)
        self.create_device_task(
            hash_device_id("f"), [{"name": "t.txt", "size": 1}])
        self.assertEqual(self.client.post("/api/devices/rename", json={
            "device_id": hash_device_id("f"), "name": "   "}).status_code, 400)
        self.assertEqual(self.client.post("/api/devices/rename", json={
            "device_id": hash_device_id("f"), "name": "x" * 101}).status_code, 400)
        self.assertEqual(self.client.post("/api/devices/rename", json={
            "device_id": hash_device_id("f")}).status_code, 400)
        self.assertEqual(self.client.post("/api/devices/rename", json={
            "device_id": 123, "name": "x"}).status_code, 400)

    def test_task_without_device_id_rejected(self):
        # B-01 (stricter): no device_id at all -> 400, with or
        # without a folder_id.
        response = self.client.post("/api/tasks", json={
            "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
        # Empty device_id -> 400.
        response = self.client.post("/api/tasks", json={
            "device_id": "", "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        # Whitespace-only device_id -> 400.
        response = self.client.post("/api/tasks", json={
            "device_id": "   ", "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        # Malformed device_id -> 400.
        response = self.client.post("/api/tasks", json={
            "device_id": "not-a-device-id",
            "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.device_registry(), [])

    def test_task_with_root_folder_rejected(self):
        # B-01 (stricter): folder_id "root" is rejected even WITH a
        # valid device_id — clients must not specify folder_id at all.
        response = self.client.post("/api/tasks", json={
            "device_id": hash_device_id("a"), "folder_id": "root",
            "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
        self.assertIn("folder_id", response.get_json()["error"])
        # Root without a device_id is 400 too.
        response = self.client.post("/api/tasks", json={
            "folder_id": "root", "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.device_registry(), [])

    def test_task_with_null_folder_id_rejected(self):
        # B-01 (fix round 3): the folder_id check is PRESENCE, not
        # value — a "folder_id" key present with a null value is
        # still a 400 (a .get() is-not-None check would let it
        # through). With and without a valid device_id.
        response = self.client.post("/api/tasks", json={
            "device_id": hash_device_id("a"), "folder_id": None,
            "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
        self.assertIn("folder_id", response.get_json()["error"])
        response = self.client.post("/api/tasks", json={
            "folder_id": None, "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.device_registry(), [])

    def test_task_with_nonroot_folder_id_rejected(self):
        # B-01 (stricter): a NON-root folder_id is rejected just the
        # same — the server derives the folder from the device_id.
        folder_id = self.make_folder("plain")
        response = self.client.post("/api/tasks", json={
            "device_id": hash_device_id("a"), "folder_id": folder_id,
            "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400, response.get_data(as_text=True))
        # And without a device_id, a non-root folder_id is 400 too
        # (no device_id at all).
        response = self.client.post("/api/tasks", json={
            "folder_id": folder_id, "files": [{"name": "plain.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.device_registry(), [])

    def test_web_device_hash_routes_to_date_device_folder(self):
        # B-01: a Web hash device routes to root/<today>/<hash>/.
        today = xfile.today_shanghai()
        device = hash_device_id("a")
        response = self.create_device_task(
            device, [{"name": "a.txt", "size": 1}])
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        task = response.get_json()["task"]
        self.assertNotEqual(task["folder_id"], "root")
        self.assertEqual(self.folder_path(task["folder_id"]), [today, device])
        self.assertEqual(task["device"]["device_id"], device)
        self.assertEqual(task["device"]["device_kind"], "web")
        self.assertEqual(self.device_registry()[0]["device_kind"], "web")

    def test_ios_uuid_routes_to_date_device_folder(self):
        # B-01: an iOS UUID device routes to root/<today>/<name>/.
        today = xfile.today_shanghai()
        response = self.create_device_task(
            IOS_UUID_1, [{"name": "p.txt", "size": 1}], device_name="家里iPhone")
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        task = response.get_json()["task"]
        self.assertNotEqual(task["folder_id"], "root")
        self.assertEqual(self.folder_path(task["folder_id"]), [today, "家里iPhone"])
        self.assertEqual(task["device"]["device_id"], IOS_UUID_1)
        self.assertEqual(task["device"]["device_kind"], "ios")
        self.assertEqual(self.device_registry()[0]["device_kind"], "ios")
        # updated_at is the last-MODIFICATION time (not last
        # activity): a second Task creation for the same device
        # modifies the record, so it does not move it backwards.
        first_seen = self.device_registry()[0]["updated_at"]
        self.create_device_task(
            IOS_UUID_1, [{"name": "q.txt", "size": 1}], device_name="家里iPhone")
        self.assertGreaterEqual(
            self.device_registry()[0]["updated_at"], first_seen)

    def test_first_completed_flag_on_complete(self):
        device = hash_device_id("a")
        first = self.create_device_task(
            device, [{"name": "one.txt", "size": 1}])
        first_task = first.get_json()["task"]
        self.assertFalse(first_task["device"]["first_completed"])
        self.assertEqual(first_task["device"]["completed_uploads"], 0)
        done = self.finish_task(first_task, [b"x"])
        completed = done["task"]["device"]
        self.assertTrue(completed["first_completed"])
        self.assertEqual(completed["completed_uploads"], 1)
        self.assertFalse(completed["named"])
        # A duplicate complete call does not count again, and its
        # RESPONSE reports first_completed=false (the replay is not a
        # first-completion event) — while the STORED Task keeps its
        # historical first_completed=true.
        again = self.client.post(f"/api/tasks/{first_task['id']}/complete")
        self.assertEqual(again.status_code, 200)
        self.assertFalse(again.get_json()["task"]["device"]["first_completed"])
        self.assertEqual(self.device_registry()[0]["completed_uploads"], 1)
        stored = self.client.get(f"/api/tasks/{first_task['id']}").get_json()["task"]
        self.assertTrue(stored["device"]["first_completed"])
        self.assertEqual(stored["device"]["completed_uploads"], 1)
        # Second completed upload for the same device: not first.
        second = self.create_device_task(
            device, [{"name": "two.txt", "size": 1}])
        second_task = second.get_json()["task"]
        self.assertFalse(second_task["device"]["first_completed"])
        self.assertEqual(second_task["device"]["completed_uploads"], 1)
        done2 = self.finish_task(second_task, [b"y"])
        self.assertFalse(done2["task"]["device"]["first_completed"])
        self.assertEqual(done2["task"]["device"]["completed_uploads"], 2)
        self.assertEqual(self.device_registry()[0]["completed_uploads"], 2)

    def test_first_completed_flag_after_rename(self):
        # Renaming between Task creation and completion does not
        # disturb the flag: the first completed upload still reports
        # first_completed=true, with the new name.
        device = hash_device_id("b")
        created = self.create_device_task(
            device, [{"name": "one.txt", "size": 1}])
        task = created.get_json()["task"]
        self.client.post("/api/devices/rename", json={
            "device_id": device, "name": "家里"})
        done = self.finish_task(task, [b"x"])
        completed = done["task"]["device"]
        self.assertTrue(completed["first_completed"])
        self.assertEqual(completed["completed_uploads"], 1)
        self.assertTrue(completed["named"])
        self.assertEqual(completed["name"], "家里")

    def test_get_device_lookup(self):
        device = hash_device_id("a")
        self.assertEqual(
            self.client.get("/api/devices/" + device).status_code, 404)
        self.create_device_task(device, [{"name": "g.txt", "size": 1}])
        response = self.client.get("/api/devices/" + device)
        self.assertEqual(response.status_code, 200)
        body = response.get_json()["device"]
        self.assertEqual(body["device_id"], device)
        self.assertIsNone(body["name"])
        self.assertFalse(body["named"])
        self.client.post("/api/devices/rename", json={
            "device_id": device, "name": "出差本"})
        response = self.client.get("/api/devices/" + device)
        self.assertEqual(response.get_json()["device"]["name"], "出差本")
        self.assertTrue(response.get_json()["device"]["named"])
        self.assertEqual(
            self.client.get("/api/devices/not-a-device").status_code, 404)

    def test_invalid_device_id_rejected(self):
        response = self.create_device_task(
            "", [{"name": "a.txt", "size": 1}])
        self.assertEqual(response.status_code, 400)
        response = self.client.post("/api/tasks", json={
            "device_id": 123, "files": [{"name": "a.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)
        response = self.create_device_task(
            "x" * 129, [{"name": "a.txt", "size": 1}])
        self.assertEqual(response.status_code, 400)
        # B-02 (round 4): canonical UUID only — invalid version nibble
        # (9) and invalid variant nibble (c) are both rejected, matching
        # the v9 client regex.
        response = self.create_device_task(
            "11111111-1111-9111-8111-111111111111",
            [{"name": "a.txt", "size": 1}])
        self.assertEqual(response.status_code, 400)
        response = self.create_device_task(
            "11111111-1111-4111-c111-111111111111",
            [{"name": "a.txt", "size": 1}])
        self.assertEqual(response.status_code, 400)

    def test_non_json_and_non_object_task_requests_rejected(self):
        # B-01 (round 5): invalid JSON and non-object JSON roots -> 400,
        # never a 500 from the folder_id presence check.
        response = self.client.post(
            "/api/tasks", data="{not json",
            content_type="application/json")
        self.assertEqual(response.status_code, 400)
        response = self.client.post(
            "/api/tasks", data="plain text",
            content_type="text/plain")
        self.assertEqual(response.status_code, 400)
        for raw in ("[]", "null", '"x"', "123"):
            response = self.client.post(
                "/api/tasks", data=raw,
                content_type="application/json")
            self.assertEqual(response.status_code, 400)

    def test_cleanup_removes_expired_date_dir_only(self):
        # Day 1: a file into 2026-11-20/<hash>. Day 2: a file into today.
        self.set_today("2026-11-20")
        old = self.create_device_task(
            hash_device_id("a"), [{"name": "old.txt", "size": 3}])
        old_task = old.get_json()["task"]
        self.finish_task(old_task, [b"old"])
        self.set_today("2026-11-27")
        new = self.create_device_task(
            hash_device_id("b"), [{"name": "new.txt", "size": 3}])
        new_task = new.get_json()["task"]
        self.finish_task(new_task, [b"new"])

        # Age the day-1 file past its expiry and its folders past the
        # retention; the day-2 file stays fresh.
        now = xfile.now_ts()
        with xfile.metadata_lock():
            data = xfile.load_metadata()
            for item in data["files"]:
                if item.get("name") == "old.txt":
                    for version in item.get("versions", []):
                        version["expires_at"] = now - 1
            for folder in data["folders"]:
                if folder.get("name") in ("2026-11-20", hash_device_id("a")):
                    folder["created_at"] = now - xfile.RETENTION_SECONDS - 10
            xfile.save_metadata(data)

        xfile.cleanup_expired()
        data = xfile.load_metadata()
        self.assertEqual(
            [item["name"] for item in data["files"]], ["new.txt"])
        self.assertNotIn("2026-11-20", self.child_folder_names())
        self.assertIn("2026-11-27", self.child_folder_names())
        self.assertEqual(
            self.child_folder_names(self._folder_id_by_path(["2026-11-27"])),
            [hash_device_id("b")])

    def test_device_kind_validation(self):
        # S-02: explicit device_kind is validated strictly.
        web = hash_device_id("a")
        ios = IOS_UUID_1
        # web + hash -> 201.
        self.assertEqual(self.create_device_task(
            web, [{"name": "a.txt", "size": 1}],
            device_kind="web").status_code, 201)
        # web + UUID -> 400 (a UUID is not a Web hash).
        self.assertEqual(self.create_device_task(
            ios, [{"name": "a.txt", "size": 1}],
            device_kind="web").status_code, 400)
        # web + UPPERCASE hex 64-char -> 400 (hashes are lowercase only).
        self.assertEqual(self.create_device_task(
            "A" * 64, [{"name": "a.txt", "size": 1}],
            device_kind="web").status_code, 400)
        # web + non-hex 64-char -> 400.
        self.assertEqual(self.create_device_task(
            "g" * 64, [{"name": "a.txt", "size": 1}],
            device_kind="web").status_code, 400)
        # ios + UUID -> 201.
        self.assertEqual(self.create_device_task(
            ios, [{"name": "a.txt", "size": 1}],
            device_kind="ios").status_code, 201)
        # ios + hash -> 400.
        self.assertEqual(self.create_device_task(
            web, [{"name": "a.txt", "size": 1}],
            device_kind="ios").status_code, 400)
        # Unknown kind -> 400.
        self.assertEqual(self.create_device_task(
            web, [{"name": "a.txt", "size": 1}],
            device_kind="android").status_code, 400)
        # device_kind without device_id -> 400.
        response = self.client.post("/api/tasks", json={
            "device_kind": "web",
            "files": [{"name": "a.txt", "size": 1}]})
        self.assertEqual(response.status_code, 400)

    def test_device_kind_inferred_when_absent(self):
        # S-02: kind absent -> infer from the format; neither format
        # matches -> 400 (a device NAME is not a device_id anymore).
        web = hash_device_id("b")
        self.assertEqual(self.create_device_task(
            web, [{"name": "a.txt", "size": 1}]).status_code, 201)
        self.assertEqual(self.create_device_task(
            IOS_UUID_1, [{"name": "a.txt", "size": 1}]).status_code, 201)
        # A bare device name: 400.
        self.assertEqual(self.create_device_task(
            "家里iPhone", [{"name": "a.txt", "size": 1}]).status_code, 400)
        # Garbage string: 400.
        self.assertEqual(self.create_device_task(
            "not-a-device-id", [{"name": "a.txt", "size": 1}]).status_code, 400)
        # Non-hex 64-char: 400.
        self.assertEqual(self.create_device_task(
            "g" * 64, [{"name": "a.txt", "size": 1}]).status_code, 400)
        # Uppercase-hex 64-char: 400 (not silently lowered).
        self.assertEqual(self.create_device_task(
            "B" * 64, [{"name": "a.txt", "size": 1}]).status_code, 400)

    def test_ios_uuid_case_normalized(self):
        # S-02: an uppercase UUID is accepted for iOS and normalized
        # to lowercase, so the same device never gets two entries.
        upper = IOS_UUID_1.upper()
        response = self.create_device_task(
            upper, [{"name": "a.txt", "size": 1}], device_name="iPhone")
        self.assertEqual(response.status_code, 201, response.get_data(as_text=True))
        self.assertEqual(
            response.get_json()["task"]["device"]["device_id"], IOS_UUID_1)
        again = self.create_device_task(
            IOS_UUID_1, [{"name": "b.txt", "size": 1}], device_name="iPhone")
        self.assertEqual(
            again.get_json()["task"]["folder_id"],
            response.get_json()["task"]["folder_id"])
        self.assertEqual(len(self.device_registry()), 1)

    def test_device_name_path_traversal(self):
        # S-05: a hostile device_name must never escape
        # root/<YYYY-MM-DD>/<device>/ — every resulting folder path is
        # strictly [today, sanitized-name], no separators, no "..".
        today = xfile.today_shanghai()
        cases = [
            "../outside",
            "..\\outside",
            "/absolute/path",
            "\\\\server\\share",
            "a\x01b",
            "...",
        ]
        seen_names = {}
        for index, raw_name in enumerate(cases):
            device = hash_device_id(chr(ord("a") + index))
            response = self.create_device_task(
                device, [{"name": "a.txt", "size": 1}], device_name=raw_name)
            self.assertEqual(response.status_code, 201,
                             (raw_name, response.get_data(as_text=True)))
            path = self.folder_path(response.get_json()["task"]["folder_id"])
            self.assertEqual(len(path), 2, (raw_name, path))
            self.assertEqual(path[0], today)
            self.assertNotIn("/", path[1])
            self.assertNotIn("\\", path[1])
            self.assertNotIn("..", path[1])
            # The sanitized name, disambiguated when an earlier case
            # already took it ("../outside" and "..\\outside" both
            # sanitize to "_outside").
            base = xfile.sanitize_folder_name(raw_name) or "未命名设备"
            serial = seen_names.get(base, 0) + 1
            seen_names[base] = serial
            expected = base if serial == 1 else f"{base} ({serial})"
            self.assertEqual(path[1], expected, raw_name)
        # Two different inputs that sanitize to the same name land in
        # DISTINCT folders (the second is disambiguated). ("a_b" itself
        # is already held by the "a\x01b" case above, so this pair
        # takes "a_b (2)" and "a_b (3)".)
        first = self.create_device_task(
            "0" * 64, [{"name": "a.txt", "size": 1}],
            device_name="a/b")
        second = self.create_device_task(
            "1" * 64, [{"name": "b.txt", "size": 1}], device_name="a\\b")
        self.assertEqual(
            self.folder_path(first.get_json()["task"]["folder_id"]),
            [today, "a_b (2)"])
        self.assertEqual(
            self.folder_path(second.get_json()["task"]["folder_id"]),
            [today, "a_b (3)"])
        self.assertNotEqual(first.get_json()["task"]["folder_id"],
                           second.get_json()["task"]["folder_id"])
        # Rename is sanitized the same way.
        device = "3" * 64
        self.create_device_task(device, [{"name": "a.txt", "size": 1}])
        renamed = self.client.post("/api/devices/rename", json={
            "device_id": device, "name": "../evil"})
        self.assertEqual(renamed.status_code, 200, renamed.get_data(as_text=True))
        self.assertEqual(renamed.get_json()["device"]["name"], "_evil")

    def test_shanghai_date_boundary(self):
        # N-01: the date dir flips at the SHANGHAI midnight
        # (UTC 16:00), not at the server-local (UTC) midnight.
        # Freeze datetime.now() at UTC instants and check the
        # Shanghai date the server computes from them.
        from unittest.mock import patch

        real_datetime = datetime

        class FrozenDatetime(real_datetime):
            frozen = None

            @classmethod
            def now(cls, tz=None):
                instant = cls.frozen
                return instant.astimezone(tz) if tz is not None else instant

        cases = [
            # (UTC instant, expected Shanghai date)
            (real_datetime(2026, 11, 26, 15, 59, tzinfo=timezone.utc), "2026-11-26"),
            (real_datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc), "2026-11-27"),
            (real_datetime(2026, 11, 26, 16, 1, tzinfo=timezone.utc), "2026-11-27"),
            (real_datetime(2026, 11, 26, 23, 59, tzinfo=timezone.utc), "2026-11-27"),
            (real_datetime(2026, 11, 27, 15, 59, tzinfo=timezone.utc), "2026-11-27"),
            (real_datetime(2026, 11, 27, 16, 0, tzinfo=timezone.utc), "2026-11-28"),
        ]
        with patch.object(xfile, "datetime", FrozenDatetime):
            for instant, expected in cases:
                FrozenDatetime.frozen = instant
                self.assertEqual(xfile.today_shanghai(), expected,
                                 (instant.isoformat(), expected))
            # A Task created just before the boundary lands in the
            # old date dir; just after, in the new one.
            FrozenDatetime.frozen = real_datetime(
                2026, 11, 26, 15, 59, tzinfo=timezone.utc)
            before = self.create_device_task(
                hash_device_id("a"), [{"name": "a.txt", "size": 1}])
            self.assertEqual(
                self.folder_path(before.get_json()["task"]["folder_id"]),
                ["2026-11-26", hash_device_id("a")])
            FrozenDatetime.frozen = real_datetime(
                2026, 11, 26, 16, 0, tzinfo=timezone.utc)
            after = self.create_device_task(
                hash_device_id("a"), [{"name": "b.txt", "size": 1}])
            self.assertEqual(
                self.folder_path(after.get_json()["task"]["folder_id"]),
                ["2026-11-27", hash_device_id("a")])


if __name__ == "__main__":
    unittest.main()
