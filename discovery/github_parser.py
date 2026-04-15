from __future__ import annotations

from typing import List, Optional

from robot_crawler.api.github_client import extract_github_repo_full_name
from robot_crawler.core.catalog_models import CatalogEntry, make_entry_id


def build_catalog_entry_from_github_url(source_url: str, *, target_name: str = "github-api", token: Optional[str] = None) -> CatalogEntry:
    entry_id = make_entry_id(source_url)
    full = extract_github_repo_full_name(source_url)
    if not full:
        return CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=source_url,
            fetch_status="Error",
            fetch_notes="Not a GitHub repo URL",
        )
    cands: List[str] = [f"https://github.com/{full}"]
    desc = ""
    title = full
    try:
        from github import Github

        gh = Github(token) if token else Github()
        repo = gh.get_repo(full)
        title = repo.name or full
        desc = (repo.description or "")[:2000]
        try:
            content = repo.get_contents("README.md")
            if isinstance(content, list):
                readme = ""
            elif content and hasattr(content, "decoded_content") and content.decoded_content:
                readme = content.decoded_content.decode("utf-8", errors="ignore")
            else:
                readme = ""
        except Exception:
            readme = ""
        return CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=source_url,
            page_title=title[:500],
            meta_description=desc,
            readme_text=readme[:120_000],
            extra_metadata={"github_full_name": full},
            candidate_hosting_urls=cands,
            fetch_status="ok",
            fetch_notes="discovery.github_parser API-only",
        )
    except Exception as e:
        return CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=source_url,
            page_title=title[:500],
            meta_description=desc,
            candidate_hosting_urls=cands,
            fetch_status="Error",
            fetch_notes=str(e)[:2000],
        )
