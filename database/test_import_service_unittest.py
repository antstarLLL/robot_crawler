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

from robot_crawler.database.import_service import (
    TokenBucket,
    _copy_to_cephfs_resumable,
    _join_s3_key,
    _safe_rel_path,
    collect_local_files,
)


class TestImportServiceUtils(unittest.TestCase):
    def test_safe_rel_path(self):
        self.assertEqual(_safe_rel_path("a/b/c"), "a/b/c")
        self.assertEqual(_safe_rel_path("/a/b/../c"), "a/b/c")
        self.assertEqual(_safe_rel_path("C:\\a\\b\\c"), "C:/a/b/c")
        self.assertEqual(_safe_rel_path(""), "")

    def test_join_s3_key(self):
        self.assertEqual(_join_s3_key("", "a/b"), "a/b")
        self.assertEqual(_join_s3_key("pfx", "a/b"), "pfx/a/b")
        self.assertEqual(_join_s3_key("pfx/", "/a/b"), "pfx/a/b")

    def test_collect_local_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a").mkdir()
            (root / "a" / "x.txt").write_text("x", encoding="utf-8")
            (root / "b.bin").write_bytes(b"\x00\x01")

            items = collect_local_files([str(root)])
            paths = sorted([Path(x.local_path).name for x in items])
            self.assertEqual(paths, ["b.bin", "x.txt"])

    def test_token_bucket_zero_is_noop(self):
        tb = TokenBucket(bytes_per_sec=0)
        tb.wait(10)

    def test_cephfs_copy_resumable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src.bin"
            dst = root / "dst.bin"
            data = b"a" * (1024 * 1024) + b"b" * (1024 * 1024)
            src.write_bytes(data)

            n1, sha1 = _copy_to_cephfs_resumable(
                src_path=str(src),
                dst_path=str(dst),
                limiter=None,
                retry_limit=0,
                chunk_size=512 * 1024,
            )
            self.assertEqual(n1, len(data))
            self.assertTrue(sha1)
            self.assertEqual(dst.read_bytes(), data)

            (Path(str(dst) + ".partial")).unlink(missing_ok=True)
            dst.unlink(missing_ok=True)
            partial = Path(str(dst) + ".partial")
            partial.write_bytes(data[: 1024 * 1024])

            n2, sha2 = _copy_to_cephfs_resumable(
                src_path=str(src),
                dst_path=str(dst),
                limiter=None,
                retry_limit=0,
                chunk_size=512 * 1024,
            )
            self.assertEqual(n2, len(data))
            self.assertEqual(sha1, sha2)
            self.assertEqual(dst.read_bytes(), data)


if __name__ == "__main__":
    unittest.main()
