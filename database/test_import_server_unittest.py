from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG_DIR = _HERE.parent
_WS_ROOT = _PKG_DIR.parent
if str(_WS_ROOT) not in sys.path:
    sys.path.insert(0, str(_WS_ROOT))


class TestImportServerApp(unittest.TestCase):
    def test_routes_registered(self):
        from robot_crawler.database.import_server import app

        paths = sorted({r.path for r in app.router.routes})
        self.assertIn("/healthz", paths)
        self.assertIn("/import/tasks", paths)
        self.assertIn("/import/tasks/{task_id}", paths)

    def test_detect_protocol(self):
        from robot_crawler.database.import_server import _detect_protocol

        old_ak = os.environ.get("CEPH_ACCESS_KEY")
        old_sk = os.environ.get("CEPH_SECRET_KEY")
        old_root = os.environ.get("CEPHFS_ROOT")
        try:
            os.environ.pop("CEPH_ACCESS_KEY", None)
            os.environ.pop("CEPH_SECRET_KEY", None)
            os.environ["CEPHFS_ROOT"] = "/tmp"
            self.assertEqual(_detect_protocol("auto", cephfs_root=""), "cephfs")

            os.environ["CEPH_ACCESS_KEY"] = "ak"
            os.environ["CEPH_SECRET_KEY"] = "sk"
            self.assertEqual(_detect_protocol("auto", cephfs_root="/tmp"), "s3")

            self.assertEqual(_detect_protocol("cephfs", cephfs_root=""), "cephfs")
            self.assertEqual(_detect_protocol("s3", cephfs_root=""), "s3")
        finally:
            if old_ak is None:
                os.environ.pop("CEPH_ACCESS_KEY", None)
            else:
                os.environ["CEPH_ACCESS_KEY"] = old_ak
            if old_sk is None:
                os.environ.pop("CEPH_SECRET_KEY", None)
            else:
                os.environ["CEPH_SECRET_KEY"] = old_sk
            if old_root is None:
                os.environ.pop("CEPHFS_ROOT", None)
            else:
                os.environ["CEPHFS_ROOT"] = old_root


if __name__ == "__main__":
    unittest.main()
