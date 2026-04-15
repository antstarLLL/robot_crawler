from __future__ import annotations

import subprocess
from pathlib import Path

from loguru import logger

from robot_crawler.downloaders.base import BaseDownloader, DownloadOutcome, ProgressCallback


class GCPDownloader(BaseDownloader):
    """
    使用本机 `gsutil -m cp -r` 拉取 gs:// 前缀（需已安装 Google Cloud SDK）。
    """

    def run(self, target_url: str, dest_dir: Path, *, progress: ProgressCallback = None) -> DownloadOutcome:
        _ = progress
        src = (target_url or "").strip()
        if not src.startswith("gs://"):
            return DownloadOutcome(ok=False, error="GCP downloader expects gs:// URI")
        dest_dir.mkdir(parents=True, exist_ok=True)
        local_name = src.rstrip("/").split("/")[-1] or "bucket_root"
        dest = dest_dir / local_name
        try:
            cmd = ["gsutil", "-m", "cp", "-r", src, str(dest_dir)]
            logger.info("Running: {}", " ".join(cmd))
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=86400)
            if p.returncode != 0:
                err = (p.stderr or p.stdout or "")[:4000]
                return DownloadOutcome(ok=False, error=f"gsutil failed: {err}")
            sz = dest.stat().st_size if dest.is_file() else 0
            return DownloadOutcome(ok=True, local_path=str(dest), bytes_downloaded=sz, total_size=sz)
        except FileNotFoundError:
            return DownloadOutcome(ok=False, error="gsutil not found; install Google Cloud SDK")
        except Exception as e:
            return DownloadOutcome(ok=False, error=str(e)[:4000])
