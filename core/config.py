from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml


@dataclass
class AppConfig:
    """
    Matches the "输入与配置层" in the architecture diagram.
    """

    # Defaults
    max_depth: int = 3
    concurrency: int = 3
    navigation_timeout_ms: int = 45000
    headless: bool = True

    # Optional auth/session state
    storage_state_path: Optional[str] = None  # playwright storage_state json

    # Optional tokens/env
    token_env: Dict[str, str] = field(default_factory=dict)

    # Optional per-site overrides
    site_overrides: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def load_config(path: Optional[str]) -> AppConfig:
    if not path:
        return AppConfig()
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    cfg = AppConfig()
    for k, v in raw.items():
        if hasattr(cfg, k):
            setattr(cfg, k, v)
    return cfg

