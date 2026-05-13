from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, cast

from loguru import logger

from sqlalchemy import text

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


@dataclass
class CephFsReconcileStats:
    """固定根路径下：删除磁盘已不存在的 cephfs 登记行。"""

    examined: int = 0
    deleted: int = 0
    skipped_outside_root: int = 0
    skipped_noncephfs_uri: int = 0
    errors: int = 0


def _cephfs_uri_to_path(uri: str) -> Optional[Path]:
    u = (uri or "").strip()
    if not u.lower().startswith("cephfs://"):
        return None
    body = u[len("cephfs://") :]
    if not body:
        return None
    try:
        return Path(body).expanduser().resolve()
    except Exception:
        return None


def _path_is_under(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except Exception:
        return False


def reconcile_cephfs_catalog_deleted(
    *,
    cephfs_root: str,
    batch_size: int = 800,
    pg_user: Optional[str] = None,
    pg_password: Optional[str] = None,
    pg_host: Optional[str] = None,
    pg_port: Optional[str] = None,
    pg_db: Optional[str] = None,
) -> CephFsReconcileStats:
    """
    在固定 cephfs_root 下对账：删除 datasets_catalog 中 storage_protocol=cephfs、
    且 s3_path 对应本地路径已不存在于磁盘的行（不监听，由调用方按需触发）。

    仅处理「登记 URI 解析后」落在 cephfs_root 下的记录，避免误删其它前缀数据。
    """
    from robot_crawler.database.import_server import _is_under_allowed

    root = Path((cephfs_root or "").strip()).expanduser()
    try:
        root = root.resolve()
    except Exception:
        pass
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"cephfs_root not found or not a directory: {root}")
    if not _is_under_allowed(root):
        raise PermissionError(f"cephfs_root not allowed by IMPORT_ALLOWED_ROOTS: {root}")

    stats = CephFsReconcileStats()
    root_s = str(root).rstrip("/")
    # 子路径用「根 + /」前缀，避免 /Robotdata 误匹配 /Robotdata2
    like_children = f"cephfs://{root_s}/%"
    uri_exact_root = f"cephfs://{root_s}"
    lim = max(50, min(5000, int(batch_size)))

    mgr = DataLakeManager(
        pg_user=pg_user,
        pg_password=pg_password,
        pg_host=pg_host,
        pg_port=pg_port,
        pg_db=pg_db,
        skip_s3_probe=True,
    )
    engine = mgr.engine
    last_id = 0

    sel = text(
        """
        SELECT id, s3_path
        FROM datasets_catalog
        WHERE lower(storage_protocol) = 'cephfs'
          AND (s3_path LIKE :pfx_sub OR s3_path = :pfx_exact)
          AND id > :last_id
        ORDER BY id
        LIMIT :lim
        """
    )
    delete_sql = text("DELETE FROM datasets_catalog WHERE id = :id")

    while True:
        with engine.begin() as conn:
            rows = cast(
                List[Tuple[Any, str]],
                conn.execute(
                    sel,
                    {"pfx_sub": like_children, "pfx_exact": uri_exact_root, "last_id": last_id, "lim": lim},
                ).fetchall(),
            )
            if not rows:
                break
            for rid, suri in rows:
                stats.examined += 1
                last_id = int(rid)
                p = _cephfs_uri_to_path(suri)
                if p is None:
                    stats.skipped_noncephfs_uri += 1
                    continue
                if not _path_is_under(p, root) or not _is_under_allowed(p):
                    stats.skipped_outside_root += 1
                    continue
                if p.exists():
                    continue
                try:
                    conn.execute(delete_sql, {"id": int(rid)})
                    stats.deleted += 1
                except Exception as e:
                    stats.errors += 1
                    logger.warning("reconcile delete failed id={} uri={}: {}", rid, suri, e)

    return stats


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

