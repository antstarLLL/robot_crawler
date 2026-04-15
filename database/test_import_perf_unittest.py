from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_PKG_DIR = _HERE.parent
_WS_ROOT = _PKG_DIR.parent
if str(_WS_ROOT) not in sys.path:
    sys.path.insert(0, str(_WS_ROOT))


@unittest.skipUnless(os.getenv("RUN_PERF_TESTS") == "1", "perf tests disabled")
class TestImportPerf(unittest.TestCase):
    def test_collect_local_files_perf(self):
        from robot_crawler.database.import_service import collect_local_files

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            d = root / "d"
            d.mkdir()
            for i in range(1500):
                (d / f"f_{i:04d}.bin").write_bytes(b"x" * 1024)

            t0 = time.perf_counter()
            items = collect_local_files([str(root)])
            dt = time.perf_counter() - t0
            self.assertGreaterEqual(len(items), 1500)
            self.assertLess(dt, 3.0)


if __name__ == "__main__":
    unittest.main()

