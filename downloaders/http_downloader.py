from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

import requests

from robot_crawler.downloaders.base import BaseDownloader, DownloadOutcome, ProgressCallback


class StreamHTTPDownloader(BaseDownloader):
    """支持 `Range: bytes=` 的断点续传 HTTP(S) 下载。"""

    def __init__(self, *, chunk_size: int = 512 * 1024, headers: Optional[Dict[str, str]] = None) -> None:
        self.chunk_size = chunk_size
        self._extra_headers = headers or {}

    def run(self, target_url: str, dest_dir: Path, *, progress: ProgressCallback = None) -> DownloadOutcome:
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = target_url.rstrip("/").rsplit("/", 1)[-1].split("?")[0] or "download.bin"
        if not name or name.endswith("/"):
            name = "download.bin"
        dest = dest_dir / name
        tmp = dest.with_suffix(dest.suffix + ".part")

        resume_from = 0
        if tmp.exists():
            resume_from = tmp.stat().st_size

        headers = dict(self._extra_headers)
        if resume_from > 0:
            headers["Range"] = f"bytes={resume_from}-"

        try:
            with requests.get(
                target_url,
                headers=headers,
                stream=True,
                timeout=120,
                allow_redirects=True,
            ) as r:
                if resume_from > 0 and r.status_code == 416:
                    tmp.unlink(missing_ok=True)
                    return self.run(target_url, dest_dir, progress=progress)

                if r.status_code not in (200, 206):
                    r.raise_for_status()

                mode = "ab" if resume_from > 0 and r.status_code == 206 else "wb"
                if mode == "wb":
                    resume_from = 0
                    tmp.unlink(missing_ok=True)

                total = r.headers.get("Content-Length")
                total_i = int(total) + resume_from if total and total.isdigit() else None

                with tmp.open(mode) as f:
                    for chunk in r.iter_content(chunk_size=self.chunk_size):
                        if not chunk:
                            continue
                        f.write(chunk)
                        if progress:
                            try:
                                progress(f.tell(), total_i)
                            except Exception:
                                pass

            os.replace(tmp, dest)
            sz = dest.stat().st_size
            return DownloadOutcome(ok=True, local_path=str(dest), bytes_downloaded=sz, total_size=sz)
        except Exception as e:
            try:
                if tmp.exists() and tmp.stat().st_size == 0:
                    tmp.unlink()
            except OSError:
                pass
            return DownloadOutcome(ok=False, error=str(e)[:4000])
