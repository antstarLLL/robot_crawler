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

    # Download pipeline
    download_concurrency: int = 3
    max_retries: int = 2
    backoff_seconds: int = 2
    network_retry_sleep_seconds: int = 30
    min_free_disk_gb: int = 50
    download_db_path: str = "./outputs/download_tasks.db"
    download_data_dir: str = "./data"
    hf_token_file: str = ""
    github_token_file: str = ""
    hf_tokens: List[str] = field(default_factory=list)
    github_tokens: List[str] = field(default_factory=list)

    # Ceph / DataLake (RGW S3 + PostgreSQL 元数据)
    ceph_enable: bool = False
    ceph_protocol: str = "s3"  # s3 | cephfs
    ceph_remove_local: bool = False
    ceph_bucket: str = ""  # 为空则走环境变量 CEPH_BUCKET
    ceph_region: str = ""  # 为空则走环境变量 CEPH_REGION
    ceph_endpoints: str = ""  # 逗号分隔；为空则走环境变量 CEPH_ENDPOINTS
    ceph_access_key: str = ""  # 为空则走环境变量 CEPH_ACCESS_KEY
    ceph_secret_key: str = ""  # 为空则走环境变量 CEPH_SECRET_KEY

    pg_user: str = ""
    pg_password: str = ""
    pg_host: str = ""
    pg_port: str = ""
    pg_db: str = ""


_DEFAULT_CONFIG_NAMES = ("config.yaml",)


def load_config(path: Optional[str], *, base_dir: Optional[Path] = None) -> AppConfig:
    if not path:
        base = base_dir or Path.cwd()
        for name in _DEFAULT_CONFIG_NAMES:
            candidate = base / name
            if candidate.exists():
                return load_config(str(candidate), base_dir=base_dir)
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

