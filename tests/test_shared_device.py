"""Shared-folder binding: browser hash + Shortcut UUID, same phone."""
import json, os, shutil, tempfile, unittest
from pathlib import Path
TEST_ROOT = Path(tempfile.mkdtemp(prefix="xfile-shared-"))
CONFIG_PATH = TEST_ROOT / "config.json"
CONFIG_PATH.write_text(json.dumps({
    "bind": "127.0.0.1", "port": 9003,
    "upload_dir": str(TEST_ROOT / "uploads"),
    "single_file_max_mb": 100, "total_capacity_gb": 30,
    "retention_hours": 168, "max_filename_length": 240}), encoding="utf-8")
os.environ["XFILE_CONFIG_PATH"] = str(CONFIG_PATH)
os.environ["XFILE_BASE_DIR"] = str(TEST_ROOT)
import app as xfile  # noqa: E402

WEB = "a" * 64
IOS = "11111111-1111-4111-8111-111111111111"

class SharedDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = xfile.app.test_client()
    def setUp(self):
        for child in xfile.UPLOAD_DIR.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        xfile.OBJECT_DIR.mkdir(parents=True, exist_ok=True)
        xfile.CHUNK_DIR.mkdir(parents=True, exist_ok=True)
    def task(self, device_id, kind, name=None):
        body = {"files": [{"name": "f.txt", "size": 1}],
                "device_id": device_id, "device_kind": kind}
        if name: body["device_name"] = name
        r = self.client.post("/api/tasks", json=body)
        self.assertIn(r.status_code, (200, 201), r.get_json())
        return r.get_json()["task"]["device"]

    def test_shortcut_second_prompts_then_bind_shares(self):
        d1 = self.task(WEB, "web", "MyPhone")
        self.assertEqual(d1["dir_name"], "MyPhone")
        d2 = self.task(IOS, "ios", "MyPhone")
        self.assertEqual(d2["dir_name"], "MyPhone (2)")
        self.assertEqual(d2["merge_candidate"]["name"], "MyPhone")
        # bind without confirm rejected
        r = self.client.post("/api/devices/bind", json={
            "device_id": IOS, "target_name": "MyPhone"})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/devices/bind", json={
            "device_id": IOS, "target_name": "MyPhone", "confirm": True})
        self.assertEqual(r.status_code, 200, r.get_json())
        d3 = self.task(IOS, "ios", "MyPhone")
        self.assertEqual(d3["dir_name"], "MyPhone")
        self.assertEqual(d3["shared_group"], "MyPhone")
        self.assertIsNone(d3["merge_candidate"])
        d4 = self.task(WEB, "web")
        self.assertEqual(d4["dir_name"], "MyPhone")

    def test_web_rename_same_name_409_then_merge_migrates(self):
        self.task(IOS, "ios", "MyPhone")
        self.task(WEB, "web")  # unnamed, dir = hash
        # seed a file in web dir to verify migration
        with xfile.metadata_lock():
            data = xfile.load_metadata()
            web_dir = next(f for f in data["folders"] if f["name"] == WEB)
            data["files"].append({"id": "file1", "folder_id": web_dir["id"],
                                  "name": "old.txt", "versions": [{"id": "v1"}]})
            xfile.save_metadata(data)
        r = self.client.post("/api/devices/rename", json={
            "device_id": WEB, "name": "MyPhone"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["merge_candidate"]["name"], "MyPhone")
        r = self.client.post("/api/devices/rename", json={
            "device_id": WEB, "name": "MyPhone", "confirm_merge": True})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertTrue(r.get_json()["merged"])
        with xfile.metadata_lock():
            data = xfile.load_metadata()
            myphone = [f for f in data["folders"] if f["name"] == "MyPhone"]
            self.assertEqual(len(myphone), 1)
            moved = next(f for f in data["files"] if f["id"] == "file1")
            self.assertEqual(moved["folder_id"], myphone[0]["id"])
            self.assertFalse(any(f["name"] == WEB for f in data["folders"]))
        d = self.task(WEB, "web")
        self.assertEqual(d["dir_name"], "MyPhone")

if __name__ == "__main__":
    unittest.main()
