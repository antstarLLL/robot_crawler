"""
从官方 Google Sheet 通过 **CSV 导出** 同步数据集列表（比爬 HTML 稳定）。

表格：[Open X-Embodiment Dataset Overview](https://docs.google.com/spreadsheets/d/1rPBD77tk60AEIGZrGSODwyyzs5FgCU9Uz3h-3_t2A9g/edit)
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

# 公开表格的 CSV 导出（需网络可达 Google；不可达时使用本地缓存或内置列表）
OXE_SHEET_ID = "1rPBD77tk60AEIGZrGSODwyyzs5FgCU9Uz3h-3_t2A9g"
OXE_SHEET_WEB_URL = f"https://docs.google.com/spreadsheets/d/{OXE_SHEET_ID}/edit"
OXE_SHEET_CSV_EXPORT = (
    f"https://docs.google.com/spreadsheets/d/{OXE_SHEET_ID}/export?format=csv&gid=0"
)


def _pkg_outputs_dir() -> Path:
    from pathlib import Path

    here = Path(__file__).resolve().parent.parent
    d = here / "outputs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def sheet_cache_path() -> Path:
    return _pkg_outputs_dir() / "oxe_sheet_cache.json"


def fetch_sheet_csv_text(*, timeout_s: float = 120.0) -> str:
    headers = {
        "User-Agent": "robot_crawler/oxe (sheet sync; +https://github.com/)",
        "Accept": "text/csv,*/*",
    }
    r = requests.get(OXE_SHEET_CSV_EXPORT, headers=headers, timeout=timeout_s)
    r.raise_for_status()
    r.encoding = r.encoding or "utf-8"
    return r.text


def _norm_header(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def parse_oxe_sheet_csv(text: str) -> List[Dict[str, Any]]:
    """
    解析 CSV，自动定位含「Registered Dataset Name」的表头行。
    返回行字典列表，至少含：registered_name, dataset_name, robot。
    """
    if not (text or "").strip():
        return []
    f = io.StringIO(text)
    reader = csv.reader(f)
    rows = list(reader)
    header_idx = None
    col_index: Dict[str, int] = {}
    want_sub = "registered dataset name"
    want_ds = "dataset"
    want_robot = "robot"

    for i, row in enumerate(rows[:50]):
        lowered = [_norm_header(c) for c in row]
        if not any(want_sub in x for x in lowered):
            continue
        header_idx = i
        for j, cell in enumerate(row):
            key = _norm_header(cell)
            if want_sub in key:
                col_index["registered_name"] = j
            elif key == want_ds or key.startswith("dataset "):
                col_index.setdefault("dataset_name", j)
            elif key == want_robot:
                col_index["robot"] = j
            elif "# episodes" in key or key.startswith("# episodes"):
                col_index["episodes"] = j
            elif "file size" in key and "gb" in key:
                col_index["size_gb"] = j
        if "registered_name" in col_index:
            break

    if header_idx is None or "registered_name" not in col_index:
        raise ValueError("无法在 CSV 中定位表头（需包含「Registered Dataset Name」列）")

    ir = col_index["registered_name"]
    idn = col_index.get("dataset_name", 0)
    irobot = col_index.get("robot", 1)
    iep = col_index.get("episodes")
    isz = col_index.get("size_gb")

    out: List[Dict[str, Any]] = []
    for row in rows[header_idx + 1 :]:
        if not row or len(row) <= ir:
            continue
        reg = (row[ir] if ir < len(row) else "").strip()
        if not reg or reg.startswith("#"):
            continue
        ds = (row[idn] if idn < len(row) else "").strip() if idn is not None else ""
        robot = (row[irobot] if irobot < len(row) else "").strip() if irobot is not None else ""
        item: Dict[str, Any] = {
            "registered_name": reg,
            "dataset_name": ds,
            "robot": robot,
        }
        if iep is not None and iep < len(row):
            item["episodes"] = (row[iep] or "").strip()
        if isz is not None and isz < len(row):
            item["size_gb"] = (row[isz] or "").strip()
        out.append(item)
    return out


def rows_to_dropdown_tuples(rows: List[Dict[str, Any]]) -> List[Tuple[str, str]]:
    """(展示标签, registered_name) 供 Gradio Dropdown。"""
    tuples: List[Tuple[str, str]] = []
    from robot_crawler.data.open_x_embodiment import oxe_website_name_for_config
    for r in rows:
        cfg = (r.get("registered_name") or "").strip()
        if not cfg:
            continue
        # 下拉框展示需要对齐 OXE.md 的「网站呈现 Dataset 名称」列
        ds = oxe_website_name_for_config(cfg)
        robot = (r.get("robot") or "").strip()
        ep = (r.get("episodes") or "").strip()
        sz = (r.get("size_gb") or "").strip()
        extra = []
        if ep:
            extra.append(f"ep≈{ep}")
        if sz:
            extra.append(f"{sz}GB")
        tail = " · ".join(extra)
        label = f"{ds}  |  {robot}  |  `{cfg}`"
        if tail:
            label += f"  ({tail})"
        tuples.append((label, cfg))
    tuples.sort(key=lambda x: (x[1].lower()))
    return tuples


def sync_sheet_to_cache(*, timeout_s: float = 120.0) -> Tuple[int, str]:
    """
    拉取 CSV → 解析 → 写入 JSON 缓存。
    返回 (行数, 日志摘要)。
    """
    raw = fetch_sheet_csv_text(timeout_s=timeout_s)
    rows = parse_oxe_sheet_csv(raw)
    payload = {
        "synced_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_url": OXE_SHEET_CSV_EXPORT,
        "web_url": OXE_SHEET_WEB_URL,
        "row_count": len(rows),
        "rows": rows,
    }
    path = sheet_cache_path()
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return len(rows), f"已写入 {path}，共 {len(rows)} 条（Registered Dataset Name）。"


def load_cache_payload() -> Optional[Dict[str, Any]]:
    p = sheet_cache_path()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def get_oxe_dropdown_choices() -> List[Tuple[str, str]]:
    """优先使用缓存对照表，否则回退到 data/open_x_embodiment 内置列表。"""
    pl = load_cache_payload()
    rows = pl.get("rows") if pl else None
    if isinstance(rows, list) and rows:
        try:
            return rows_to_dropdown_tuples(rows)
        except Exception:
            pass
    from robot_crawler.data.open_x_embodiment import oxe_dropdown_choices

    return oxe_dropdown_choices()


def cache_status_line() -> str:
    pl = load_cache_payload()
    if not pl:
        return "对照表：使用内置静态列表（尚未同步 Google Sheet）。"
    ts = pl.get("synced_at_utc") or "?"
    n = pl.get("row_count") or len(pl.get("rows") or [])
    return f"对照表：已缓存 {n} 条（同步时间 UTC: {ts}）。来源 CSV 导出。"
