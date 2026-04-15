from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional
from urllib.parse import urlparse


def extract_github_repo_full_name(url_or_repo: str) -> str:
    s = (url_or_repo or "").strip()
    if not s:
        return ""
    if "://" not in s and s.count("/") == 1:
        return s
    try:
        p = urlparse(s)
        if "github.com" not in (p.netloc or "").lower():
            return ""
        parts = [x for x in (p.path or "").split("/") if x]
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
    except Exception:
        return ""
    return ""


@dataclass
class GitHubClient:
    token: Optional[str] = None

    def _client(self):
        from github import Github

        return Github(self.token) if self.token else Github()

    def search_repositories(self, keyword: str, *, limit: int = 50) -> List[str]:
        gh = self._client()
        repos = gh.search_repositories(query=f"{keyword} in:name,description")
        out: List[str] = []
        for i, repo in enumerate(repos):
            if i >= limit:
                break
            out.append(repo.full_name)
        return out

    def list_release_assets(self, repo_full_name: str, *, limit: int = 100) -> List[Dict[str, str]]:
        gh = self._client()
        repo = gh.get_repo(repo_full_name)
        out: List[Dict[str, str]] = []
        for release in repo.get_releases():
            for asset in release.get_assets():
                out.append(
                    {
                        "repo_full_name": repo_full_name,
                        "release_tag": release.tag_name or "",
                        "asset_name": asset.name or "",
                        "download_url": asset.browser_download_url or "",
                        "size": str(asset.size or 0),
                    }
                )
                if len(out) >= limit:
                    return out
        return out
