from __future__ import annotations

from typing import Any, Dict, List, Optional

from robot_crawler.core.catalog_models import CatalogEntry, make_entry_id
from robot_crawler.downloaders.hf_downloader import extract_hf_repo_id


def _readme_max_chars() -> int:
    return 120_000


def build_catalog_entry_from_hf_url(source_url: str, *, target_name: str = "hf-api", token: Optional[str] = None) -> CatalogEntry:
    """纯 API：dataset_info + 可选 README 文件，不启动浏览器。"""
    entry_id = make_entry_id(source_url)
    repo_id = extract_hf_repo_id(source_url)
    if not repo_id:
        return CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=source_url,
            fetch_status="Error",
            fetch_notes="Not a Hugging Face dataset URL",
        )
    try:
        from huggingface_hub import HfApi, hf_hub_download

        api = HfApi(token=token) if token else HfApi()
        info = api.dataset_info(repo_id=repo_id)
        desc = (getattr(info, "description", "") or "")[:2000]
        extra: Dict[str, Any] = {
            "hf_repo_id": repo_id,
            "hf_private": bool(getattr(info, "private", False)),
            "final_url": f"https://huggingface.co/datasets/{repo_id}",
        }
        tags = getattr(info, "tags", None)
        if tags:
            extra["hf_tags"] = tags[:30]
        siblings = getattr(info, "siblings", None) or []
        extra["hf_num_files"] = len(siblings)

        readme_txt = ""
        try:
            readme_path = hf_hub_download(repo_id=repo_id, repo_type="dataset", filename="README.md", token=token)
            from pathlib import Path

            readme_txt = Path(readme_path).read_text(encoding="utf-8", errors="ignore")
        except Exception:
            pass

        canonical = f"https://huggingface.co/datasets/{repo_id}"
        cands: List[str] = [canonical]
        return CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=source_url,
            page_title=(getattr(info, "id", None) or repo_id)[:500],
            meta_description=desc,
            readme_text=readme_txt[: _readme_max_chars()],
            extra_metadata=extra,
            candidate_hosting_urls=cands,
            related_page_urls=[],
            fetch_status="ok",
            fetch_notes="discovery.hf_parser API-only",
        )
    except Exception as e:
        return CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=source_url,
            fetch_status="Error",
            fetch_notes=str(e)[:2000],
        )


def expand_hf_org_url_to_dataset_urls(
    url: str, *, token: Optional[str] = None, limit: int = 50
) -> List[str]:
    """
    针对类似 https://huggingface.co/bones-studio 这样的组织首页，
    通过 HF API 反查该组织下的数据集列表，返回对应的 dataset 页面 URL 列表。
    """
    from urllib.parse import urlparse
    try:
        u = urlparse((url or '').strip())
        host = (u.netloc or '').lower()
        if 'huggingface.co' not in host:
            return []
        parts = [x for x in (u.path or '').split('/') if x]
        if not parts:
            return []
        # 仅一个段且不是 datasets/models/spaces 等保留前缀时，视为组织名。
        if len(parts) == 1 and parts[0] not in {'datasets', 'models', 'spaces'}:
            org = parts[0]
        else:
            return []
        from huggingface_hub import HfApi
        api = HfApi(token=token) if token else HfApi()
        ds = api.list_datasets(author=org, limit=limit)
        urls: List[str] = []
        for d in ds:
            rid = getattr(d, 'id', None) or ''
            if not rid:
                continue
            urls.append(f'https://huggingface.co/datasets/{rid}')
        return urls
    except Exception:
        return []




def is_hf_dataset_url(url: str) -> bool:
    return bool(extract_hf_repo_id(url))
