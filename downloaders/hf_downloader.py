from __future__ import annotations

import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from robot_crawler.api.huggingface_client import HuggingFaceClient
from robot_crawler.downloaders.base import BaseDownloader, DownloadOutcome, ProgressCallback


def extract_hf_repo_id(url_or_repo: str) -> str:
    s = (url_or_repo or "").strip()
    if not s:
        return ""
    if "://" not in s:
        return s
    try:
        p = urlparse(s)
        parts = [x for x in (p.path or "").split("/") if x]
        if len(parts) >= 3 and parts[0] == "datasets":
            return f"{parts[1]}/{parts[2]}"
    except Exception:
        return ""
    return ""


def extract_hf_config_from_url(url_or_repo: str) -> Optional[str]:
    """从 `...?config=子集名` 解析 Hugging Face Datasets 的 config（如 OXE 机器人子集）。"""
    s = (url_or_repo or "").strip()
    if "://" not in s:
        return None
    try:
        q = parse_qs(urlparse(s).query)
        raw = (q.get("config") or [None])[0]
        if not raw:
            return None
        cfg = str(raw).strip()
        return cfg if cfg else None
    except Exception:
        return None


def _sanitize_dir_name(name: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._\-]+", "_", (name or "").strip())[:200]
    return safe or "subset"


class HFDownloader(BaseDownloader):
    """Hugging Face：`snapshot_download(resume_download=True)`；可选 hf_transfer 由环境/HF 栈启用。"""

    def __init__(
        self,
        *,
        token: Optional[str] = None,
        base_dir: Path,
        max_workers: int = 8,
    ) -> None:
        self._client = HuggingFaceClient(token=token)
        self._base = Path(base_dir)
        self._max_workers = max_workers
        self._base.mkdir(parents=True, exist_ok=True)

    def _dir_size(self, path: Path) -> int:
        total = 0
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except OSError:
                    continue
        return total

    def run(self, target_url: str, dest_dir: Path, *, progress: ProgressCallback = None) -> DownloadOutcome:
        _ = progress
        repo_id = extract_hf_repo_id(target_url)
        if not repo_id:
            return DownloadOutcome(ok=False, error=f"Invalid HF dataset URL/repo: {target_url}")
        safe = repo_id.replace("/", "__")

        # 为保持与 Hugging Face 仓库一致的原始目录结构，这里统一使用 snapshot_download。
        # 特例：对 Open X-Embodiment（jxu124/OpenX-Embodiment）一类带 config 的数据集，
        # 利用 snapshot_download 的 allow_patterns 按子目录前缀过滤，只下载所选子数据集。
        from robot_crawler.data.open_x_embodiment import OXE_HF_REPO_ID

        cfg = extract_hf_config_from_url(target_url)
        allow_patterns = None
        if cfg and repo_id == OXE_HF_REPO_ID:
            # OXE 仓库中每个子集位于顶层目录 <config_name>/...，例如 taco_play/...
            # 这里按该前缀限制下载范围，避免整库 1500+ 文件全部拉取。
            allow_patterns = [f"{cfg}/*", f"{cfg}/**"]

        local_dir = dest_dir / safe
        try:
            out = self._client.download_snapshot(
                repo_id,
                local_dir=local_dir,
                max_workers=self._max_workers,
                resume_download=True,
                allow_patterns=allow_patterns,
            )
            sz = self._dir_size(out)
            return DownloadOutcome(ok=True, local_path=str(out), bytes_downloaded=sz, total_size=sz)
        except Exception as e:
            return DownloadOutcome(ok=False, error=str(e)[:4000])

    def _download_hf_dataset_config(self, repo_id: str, config: str, local_dir: Path) -> DownloadOutcome:
        """
        按 Hugging Face `datasets` 的 config 下载单个子集（如 Open X-Embodiment 的某一机器人数据），
        使用 `load_dataset` + `save_to_disk`，避免整库 snapshot。
        """
        _ = self._max_workers
        token = self._client.token
        local_dir = Path(local_dir)
        cache_root = local_dir.parent / ".hf_datasets_builder_cache"
        cache_root.mkdir(parents=True, exist_ok=True)
        try:
            from datasets import load_dataset  # type: ignore[import-not-found]

            ds = load_dataset(
                repo_id,
                config,
                cache_dir=str(cache_root),
                token=token,
                trust_remote_code=True,
            )
            if local_dir.exists():
                import shutil

                shutil.rmtree(local_dir)
            local_dir.parent.mkdir(parents=True, exist_ok=True)
            ds.save_to_disk(str(local_dir))
            sz = self._dir_size(local_dir)
            return DownloadOutcome(ok=True, local_path=str(local_dir), bytes_downloaded=sz, total_size=sz)
        except Exception as e:
            return DownloadOutcome(ok=False, error=str(e)[:4000])
