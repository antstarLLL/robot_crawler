from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional


class TokenManager:
    """集中管理 HF / GitHub Token，支持轮换（429 等场景）。"""

    def __init__(
        self,
        hf_tokens: Optional[List[str]] = None,
        github_tokens: Optional[List[str]] = None,
    ) -> None:
        env_hf = (os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN") or "").strip()
        env_gh = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        self._hf: List[str] = [t for t in (hf_tokens or []) if t and str(t).strip()]
        if env_hf and env_hf not in self._hf:
            self._hf.insert(0, env_hf)
        self._gh: List[str] = [t for t in (github_tokens or []) if t and str(t).strip()]
        if env_gh and env_gh not in self._gh:
            self._gh.insert(0, env_gh)
        self._hf_idx = 0
        self._gh_idx = 0

    @classmethod
    def from_token_files(cls, hf_path: Optional[str] = None, github_path: Optional[str] = None) -> "TokenManager":
        hf_list: List[str] = []
        gh_list: List[str] = []
        if hf_path and Path(hf_path).exists():
            for line in Path(hf_path).read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    hf_list.append(s)
        if github_path and Path(github_path).exists():
            for line in Path(github_path).read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s and not s.startswith("#"):
                    gh_list.append(s)
        return cls(hf_tokens=hf_list, github_tokens=gh_list)

    def next_hf(self, rotate: bool = False) -> Optional[str]:
        if not self._hf:
            return None
        if rotate:
            self._hf_idx = (self._hf_idx + 1) % len(self._hf)
        return self._hf[self._hf_idx]

    def next_github(self, rotate: bool = False) -> Optional[str]:
        if not self._gh:
            return None
        if rotate:
            self._gh_idx = (self._gh_idx + 1) % len(self._gh)
        return self._gh[self._gh_idx]

    def all_hf_tokens(self) -> List[str]:
        return list(self._hf)

    def all_github_tokens(self) -> List[str]:
        return list(self._gh)
