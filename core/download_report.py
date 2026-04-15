from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd


def write_download_report(rows: List[Dict], out_dir: Path, prefix: str = "download_report") -> Tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S_utc")
    jsonl = out_dir / f"{prefix}_{ts}.jsonl"
    csv_path = out_dir / f"{prefix}_{ts}.csv"
    with jsonl.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    pd.DataFrame(rows).to_csv(csv_path, index=False, encoding="utf-8")
    return jsonl, csv_path
