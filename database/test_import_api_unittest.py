from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG_DIR = _HERE.parent
_WS_ROOT = _PKG_DIR.parent
if str(_WS_ROOT) not in sys.path:
    sys.path.insert(0, str(_WS_ROOT))


class TestImportApi(unittest.TestCase):
    def test_protocols_and_paths(self):
        from fastapi.testclient import TestClient
        from robot_crawler.database.import_server import app

        client = TestClient(app)
        r = client.get("/import/protocols")
        self.assertEqual(r.status_code, 200)
        self.assertIn("s3", r.json())

        with tempfile.TemporaryDirectory() as td:
            os.environ["IMPORT_ALLOWED_ROOTS"] = td
            p = Path(td) / "a.txt"
            p.write_text("x", encoding="utf-8")
            rv = client.post("/import/paths/validate", json={"path": str(p), "require_write": False})
            self.assertEqual(rv.status_code, 200)
            self.assertTrue(rv.json().get("ok"))

            rl = client.get("/import/paths/list", params={"path": td})
            self.assertEqual(rl.status_code, 200)
            self.assertEqual(rl.json().get("path"), str(Path(td).resolve()))

            mk = client.post("/import/paths/mkdir", json={"parent": td, "name": "batch_a"})
            self.assertEqual(mk.status_code, 200)
            self.assertTrue(mk.json().get("ok"))
            self.assertTrue(mk.json().get("created"))
            mk2 = client.post("/import/paths/mkdir", json={"parent": td, "name": "batch_b"})
            self.assertEqual(mk2.status_code, 200)
            self.assertTrue(mk2.json().get("created"))
            mk_idem = client.post("/import/paths/mkdir", json={"parent": td, "name": "batch_a"})
            self.assertEqual(mk_idem.status_code, 200)
            self.assertFalse(mk_idem.json().get("created"))

    def test_logs_stream_not_found(self):
        from fastapi.testclient import TestClient
        from robot_crawler.database.import_server import app

        client = TestClient(app)
        r = client.get("/import/tasks/imp_nonexistent99999999/logs/stream")
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main()

