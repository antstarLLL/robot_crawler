from __future__ import annotations

from pathlib import Path

from robot_crawler.downloaders.base import BaseDownloader, DownloadOutcome, ProgressCallback


class GDriveDownloader(BaseDownloader):
    """Google Drive：gdown（大文件 resume + fuzzy）。"""

    def run(self, target_url: str, dest_dir: Path, *, progress: ProgressCallback = None) -> DownloadOutcome:
        _ = progress
        url_or_id = (target_url or "").strip()
        if not url_or_id:
            return DownloadOutcome(ok=False, error="Empty GDrive target")
        dest_dir.mkdir(parents=True, exist_ok=True)
        try:
            import gdown
        except ImportError:
            return DownloadOutcome(ok=False, error="gdown not installed; pip install gdown")
        try:
            out = gdown.download(url_or_id, output=str(dest_dir / "gdrive_download.bin"), fuzzy=True, resume=True)
            if not out:
                return DownloadOutcome(ok=False, error="gdown returned no path")
            p = Path(out)
            sz = p.stat().st_size if p.exists() else 0
            return DownloadOutcome(ok=True, local_path=str(p), bytes_downloaded=sz, total_size=sz)
        except Exception as e:
            return DownloadOutcome(ok=False, error=str(e)[:4000])
