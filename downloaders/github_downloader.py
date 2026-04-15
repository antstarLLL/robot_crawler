from __future__ import annotations

from pathlib import Path
from typing import Optional

from robot_crawler.api.github_client import GitHubClient, extract_github_repo_full_name
from robot_crawler.downloaders.base import BaseDownloader, DownloadOutcome, ProgressCallback
from robot_crawler.downloaders.http_downloader import StreamHTTPDownloader


class GitHubDownloader(BaseDownloader):
    """GitHub Release / raw URL：枚举资源 + HTTP 断点下载。"""

    def __init__(self, *, token: Optional[str] = None, base_dir: Path) -> None:
        self._client = GitHubClient(token=token)
        self._base = Path(base_dir)
        self._base.mkdir(parents=True, exist_ok=True)
        self._http = StreamHTTPDownloader(
            headers={"Authorization": f"token {token}"} if token else {}
        )

    def run(self, target_url: str, dest_dir: Path, *, progress: ProgressCallback = None) -> DownloadOutcome:
        s = (target_url or "").strip()
        if not s:
            return DownloadOutcome(ok=False, error="Empty GitHub target")

        if s.startswith("https://") and ("/releases/download/" in s or "raw.githubusercontent.com" in s):
            return self._http.run(s, dest_dir, progress=progress)

        full_name = extract_github_repo_full_name(s)
        if not full_name:
            return DownloadOutcome(ok=False, error=f"Invalid GitHub URL/repo: {s}")
        try:
            assets = self._client.list_release_assets(full_name, limit=20)
            if not assets:
                return DownloadOutcome(ok=False, error=f"No release assets found: {full_name}")
            picked = None
            for a in assets:
                n = (a.get("asset_name") or "").lower()
                if n.endswith((".zip", ".tar.gz", ".tgz", ".json", ".jsonl", ".csv", ".parquet")):
                    picked = a
                    break
            picked = picked or assets[0]
            url = picked.get("download_url", "")
            if not url:
                return DownloadOutcome(ok=False, error=f"Invalid asset URL in repo: {full_name}")
            sub = dest_dir / full_name.replace("/", "__")
            sub.mkdir(parents=True, exist_ok=True)
            return self._http.run(url, sub, progress=progress)
        except Exception as e:
            return DownloadOutcome(ok=False, error=str(e)[:4000])
