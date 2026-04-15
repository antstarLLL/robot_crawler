from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional


@dataclass
class HuggingFaceClient:
    """
    Optional API client layer (diagram layer 3).
    We keep it optional; crawler still works without tokens.
    """

    token: Optional[str] = None

    def enabled(self) -> bool:
        return bool(self.token)

    def _api(self):
        from huggingface_hub import HfApi

        return HfApi(token=self.token) if self.token else HfApi()

    def try_resolve_dataset_repo(self, org: str, repo: str) -> Optional[str]:
        """
        Best-effort helper: validate that a dataset repo exists via HF Hub.
        This is optional and not required for crawling.
        """
        try:
            api = self._api()
            api.dataset_info(repo_id=f"{org}/{repo}")
            return f"https://huggingface.co/datasets/{org}/{repo}"
        except Exception:
            return None

    def search_datasets(
        self,
        query: str = "robotics",
        *,
        limit: int = 100,
        sort: str = "downloads",
        direction: int = -1,
    ) -> List[str]:
        api = self._api()
        datasets = api.list_datasets(search=query, limit=limit, sort=sort, direction=direction)
        return [d.id for d in datasets]

    def download_snapshot(
        self,
        repo_id: str,
        *,
        local_dir: Path,
        max_workers: int = 8,
        resume_download: bool = True,
        allow_patterns: Optional[List[str]] = None,
    ) -> Path:
        from huggingface_hub import snapshot_download

        local_dir = Path(local_dir)
        local_dir.mkdir(parents=True, exist_ok=True)
        snapshot_download_kwargs = {
            "repo_id": repo_id,
            "repo_type": "dataset",
            "local_dir": str(local_dir),
            "token": self.token,
            "resume_download": resume_download,
            "max_workers": max_workers,
        }
        if allow_patterns:
            snapshot_download_kwargs["allow_patterns"] = allow_patterns
        snapshot_download(**snapshot_download_kwargs)
        return local_dir

