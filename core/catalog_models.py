from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def make_entry_id(source_url: str) -> str:
    return hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:16]


@dataclass
class CatalogEntry:
    """
    阶段一：元数据 + README 目录项。
    阶段二：用户对 selected_for_deep=true 的条目执行深度爬取。
    """

    entry_id: str
    target_name: str
    source_url: str
    page_title: str = ""
    meta_description: str = ""
    readme_text: str = ""
    extra_metadata: Dict[str, Any] = field(default_factory=dict)
    candidate_hosting_urls: List[str] = field(default_factory=list)
    related_page_urls: List[str] = field(default_factory=list)
    selected_for_deep: bool = False
    fetch_status: str = "ok"
    fetch_notes: str = ""
    fetched_at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_row(self) -> Dict[str, Any]:
        d = asdict(self)
        d["extra_metadata"] = json.dumps(d["extra_metadata"], ensure_ascii=False)
        d["candidate_hosting_urls"] = json.dumps(d["candidate_hosting_urls"], ensure_ascii=False)
        d["related_page_urls"] = json.dumps(d["related_page_urls"], ensure_ascii=False)
        d["readme_preview"] = (d.get("readme_text") or "")[:500]
        return d
