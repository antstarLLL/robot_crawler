from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd

from robot_crawler.core.catalog_models import CatalogEntry


def write_catalog(entries: List[CatalogEntry], out_dir: Path, prefix: str = "dataset_catalog") -> Tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S_utc")
    jsonl = out_dir / f"{prefix}_{ts}.jsonl"
    csv_path = out_dir / f"{prefix}_{ts}.csv"

    rows = []
    with jsonl.open("w", encoding="utf-8") as f:
        for e in entries:
            d = e.to_row()
            full: Dict[str, Any] = {
                "entry_id": e.entry_id,
                "target_name": e.target_name,
                "source_url": e.source_url,
                "page_title": e.page_title,
                "meta_description": e.meta_description,
                "readme_text": e.readme_text,
                "extra_metadata": e.extra_metadata,
                "candidate_hosting_urls": e.candidate_hosting_urls,
                "related_page_urls": e.related_page_urls,
                "selected_for_deep": e.selected_for_deep,
                "fetch_status": e.fetch_status,
                "fetch_notes": e.fetch_notes,
                "fetched_at_utc": e.fetched_at_utc,
            }
            f.write(json.dumps(full, ensure_ascii=False) + "\n")
            rows.append(d)

    pd.DataFrame(rows).to_csv(csv_path, index=False, encoding="utf-8")
    return jsonl, csv_path


def load_catalog_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    text = path.read_text(encoding="utf-8", errors="ignore")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        rows.append(json.loads(line))
    return rows


def filter_catalog_for_deep(
    rows: List[Dict[str, Any]],
    *,
    deep_all: bool = False,
    marked_only: bool = False,
    select_urls: Optional[Set[str]] = None,
    select_entry_ids: Optional[Set[str]] = None,
) -> List[Dict[str, Any]]:
    if deep_all:
        return list(rows)
    if marked_only:
        return [r for r in rows if r.get("selected_for_deep")]
    if select_urls:
        return [r for r in rows if (r.get("source_url") or "").strip() in select_urls]
    if select_entry_ids:
        return [r for r in rows if (r.get("entry_id") or "").strip() in select_entry_ids]
    return []


def selection_from_file(path: Path) -> Set[str]:
    s: Set[str] = set()
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        t = line.strip()
        if not t or t.startswith("#"):
            continue
        s.add(t)
    return s
