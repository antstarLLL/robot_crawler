from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from robot_crawler.auth.token_manager import TokenManager
from robot_crawler.core.dispatcher import Dispatcher, DispatcherConfig
from robot_crawler.db.engine import get_pg_context
from robot_crawler.db.migrations import ensure_schema


@dataclass
class DownloadRunnerConfig:
    """兼容旧 CLI 字段名，映射到 DispatcherConfig / TokenManager。"""

    concurrency: int = 3
    max_retries: int = 2
    backoff_seconds: int = 2
    network_retry_sleep_seconds: float = 30.0
    min_free_disk_gb: float = 50.0
    hf_max_workers: int = 8
    hf_tokens: Optional[List[str]] = None
    github_tokens: Optional[List[str]] = None

    # Ceph/DataLake
    ceph_enable: bool = False
    ceph_protocol: str = "s3"
    ceph_remove_local: bool = False
    ceph_cfg: Optional[object] = None


class DownloadRunner:
    """薄封装：保留原类名，内部使用 ORM + Dispatcher。"""

    def __init__(
        self,
        *,
        data_dir: Path,
        config: DownloadRunnerConfig,
        pg_cfg: object,
    ) -> None:
        pg = get_pg_context(pg_cfg)
        ensure_schema(pg.engine)
        self.SessionLocal = pg.SessionLocal
        self.pg_dsn = pg.dsn
        self.data_dir = Path(data_dir)
        tokens = TokenManager(hf_tokens=config.hf_tokens, github_tokens=config.github_tokens)
        dcfg = DispatcherConfig(
            concurrency=config.concurrency,
            max_retries=config.max_retries,
            backoff_seconds=config.backoff_seconds,
            network_retry_sleep_seconds=config.network_retry_sleep_seconds,
            min_free_disk_gb=config.min_free_disk_gb,
            hf_max_workers=config.hf_max_workers,
            ceph_enable=getattr(config, "ceph_enable", False),
            ceph_protocol=getattr(config, "ceph_protocol", "s3"),
            ceph_remove_local=getattr(config, "ceph_remove_local", False),
            ceph_cfg=getattr(config, "ceph_cfg", None),
        )
        self._dispatcher = Dispatcher(self.SessionLocal, data_dir=self.data_dir, tokens=tokens, config=dcfg)

    def run(self, *, include_failed: bool = False, limit: Optional[int] = None) -> Dict[str, int]:
        return self._dispatcher.run(limit=limit, include_failed=include_failed)
