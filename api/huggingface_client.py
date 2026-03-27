from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class HuggingFaceClient:
    """
    Optional API client layer (diagram layer 3).
    We keep it optional; crawler still works without tokens.
    """

    token: Optional[str] = None

    def enabled(self) -> bool:
        return bool(self.token)

    def try_resolve_dataset_repo(self, org: str, repo: str) -> Optional[str]:
        """
        Best-effort helper: validate that a dataset repo exists via HF Hub.
        This is optional and not required for crawling.
        """
        if not self.enabled():
            return None
        try:
            from huggingface_hub import HfApi

            api = HfApi(token=self.token)
            api.dataset_info(repo_id=f"{org}/{repo}")
            return f"https://huggingface.co/datasets/{org}/{repo}"
        except Exception:
            return None

