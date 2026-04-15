from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from loguru import logger

from robot_crawler.database.datalake_manager import DataLakeManager


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _iter_files(root: Path) -> Iterable[Path]:
    for p in root.rglob("*"):
        if p.is_file():
            yield p


def _dataset_name_from_path(root: Path, file_path: Path) -> str:
    """
    默认规则：dataset_name=CephFS 根目录下的第一层目录名。
    例如：
      root=/mnt/cephfs_data/robot_datasets
      file=/mnt/cephfs_data/robot_datasets/yifengzhu-hf__LIBERO-datasets/libero_90/a.hdf5
      -> dataset_name=yifengzhu-hf__LIBERO-datasets
    """
    try:
        rel = file_path.relative_to(root)
        parts = rel.parts
        if parts:
            return str(parts[0])[:120]
    except Exception:
        pass
    return "dataset"


@dataclass
class CephFsScanStats:
    scanned: int = 0
    inserted: int = 0
    skipped: int = 0
    errors: int = 0
    total_bytes: int = 0


def scan_cephfs_and_register(
    *,
    cephfs_root: str,
    prefix: str = "",
    remove_cache: bool = True,
    dataset_name_override: str = "",
    extra_meta: Optional[Dict[str, Any]] = None,
    pg_user: Optional[str] = None,
    pg_password: Optional[str] = None,
    pg_host: Optional[str] = None,
    pg_port: Optional[str] = None,
    pg_db: Optional[str] = None,
) -> CephFsScanStats:
    """
    扫描 CephFS 挂载目录并把文件登记到 PG 的 datasets_catalog（不上传、不下载）。
    依赖环境变量 PG_* 或显式参数。
    """
    root = Path(cephfs_root).expanduser().resolve()
    if prefix:
        root = (root / prefix).resolve()
    if not root.exists():
        raise FileNotFoundError(f"cephfs_root not found: {root}")

    mgr = DataLakeManager(
        pg_user=pg_user,
        pg_password=pg_password,
        pg_host=pg_host,
        pg_port=pg_port,
        pg_db=pg_db,
        skip_s3_probe=True,  # 只落 PG，不探测 RGW
    )

    stats = CephFsScanStats()
    now = _utc_now()
    base_meta = dict(extra_meta or {})
    base_meta.update({"source": "cephfs_scan", "scanned_at_utc": now, "cephfs_root": str(root)})

    for fp in _iter_files(root):
        stats.scanned += 1
        try:
            rel = str(fp.relative_to(root)).replace(os.sep, "/")
            if remove_cache and (rel.startswith(".cache/") or "/.cache/" in rel):
                stats.skipped += 1
                continue

            ds = dataset_name_override.strip() or _dataset_name_from_path(root, fp)
            size = fp.stat().st_size
            stats.total_bytes += int(size)
            uri = f"cephfs://{str(fp)}"
            meta = dict(base_meta)
            meta.update({"relative_path": rel, "dataset_name": ds})

            ok = mgr.register_only(
                dataset_name=ds,
                file_name=rel[:255],
                uri=uri,
                file_size_bytes=int(size),
                meta_dict=meta,
                protocol="cephfs",
            )
            if ok:
                stats.inserted += 1
            else:
                # 重复 uri 会被 ON CONFLICT DO NOTHING，此处视为 skipped
                stats.skipped += 1
        except Exception as e:
            stats.errors += 1
            logger.warning("scan failed {}: {}", fp, e)

    return stats

