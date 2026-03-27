from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

import pandas as pd


def write_outputs(results: List[object], out_dir: Path, prefix: str) -> Tuple[Path, Path]:
    """
    Matches "输出层 / 数据处理框架(Pandas)" in the architecture diagram.
    Writes JSONL + CSV.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S_utc")
    json_path = out_dir / f"{prefix}_{ts}.jsonl"
    csv_path = out_dir / f"{prefix}_{ts}.csv"

    rows = []
    with json_path.open("w", encoding="utf-8") as f:
        for r in results:
            d = r.__dict__ if hasattr(r, "__dict__") else asdict(r)  # type: ignore[arg-type]
            rows.append(d)
            f.write(json.dumps(d, ensure_ascii=False) + "\n")

    df = pd.DataFrame(rows)
    # Keep jump_path readable in CSV
    if "jump_path" in df.columns:
        df["jump_path"] = df["jump_path"].apply(lambda x: json.dumps(x, ensure_ascii=False))
    df.to_csv(csv_path, index=False, encoding="utf-8")

    return json_path, csv_path

