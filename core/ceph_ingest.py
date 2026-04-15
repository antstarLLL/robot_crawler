from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

from loguru import logger


def _safe_dataset_name(name: str) -> str:
    s = (name or "").strip()
    if not s:
        return "dataset"
    # S3 key prefix 友好
    return (
        s.replace("://", "_")
        .replace("/", "__")
        .replace("\\", "__")
        .replace(" ", "_")
        .replace(":", "_")
    )[:120]


def _iter_files(root: Path) -> Iterable[Path]:
    for p in root.rglob("*"):
        if p.is_file():
            yield p


@dataclass
class CephIngestResult:
    ok: bool
    dataset_name: str
    protocol: str
    file_count: int = 0
    total_bytes: int = 0
    first_uri: str = ""
    error: str = ""


def ingest_local_path_to_datalake(
    local_path: str,
    *,
    dataset_name: str,
    meta: Dict[str, Any],
    protocol: str,
    remove_local: bool,
    dlm_kwargs: Dict[str, Any],
) -> CephIngestResult:
    """
    把已下载的本地路径（文件或目录）上传到 Ceph（RGW S3 / CephFS）并写入 PostgreSQL datasets_catalog。
    - 目录会递归逐文件入库，S3 key 为 <dataset_name>/<relative_path>
    - meta 会写入每个文件的 metadata JSONB（附带相对路径/来源 task 信息）
    """
    from robot_crawler.database.datalake_manager import DataLakeManager

    p = Path(local_path)
    if not p.exists():
        return CephIngestResult(ok=False, dataset_name=dataset_name, protocol=protocol, error="local_path not found")

    ds = _safe_dataset_name(dataset_name)
    try:
        mgr = DataLakeManager(skip_s3_probe=False, **dlm_kwargs)
    except Exception as e:
        return CephIngestResult(ok=False, dataset_name=ds, protocol=protocol, error=f"DataLakeManager init failed: {e}")

    protocol_norm = (protocol or "s3").strip().lower()
    try:
        p_abs = str(p.expanduser().resolve())
    except Exception:
        p_abs = str(p)

    file_count = 0
    total_bytes = 0
    first_uri = ""

    try:
        if p.is_file():
            rel = p.name
            m = dict(meta or {})
            m.update({"dataset_name": ds, "relative_path": rel})
            # 自动入库行为与 CephFS 扫描保持一致：
            # - protocol="cephfs" 时：认为 local_path 已经在最终挂载目录，仅做 register_only 落库，不再复制/上传。
            # - protocol="s3" 时：走原有 upload_and_register_with_key 逻辑。
            if protocol_norm == "cephfs":
                uri = f"cephfs://{p_abs}"
                ok = mgr.register_only(
                    dataset_name=ds,
                    file_name=rel[:255],
                    uri=uri,
                    file_size_bytes=int(p.stat().st_size),
                    meta_dict=m,
                    protocol="cephfs",
                )
            else:
                key = f"{ds}/{rel}".replace(os.sep, "/")
                ok = mgr.upload_and_register_with_key(
                    str(p),
                    dataset_name=ds,
                    object_key=key,
                    meta_dict=m,
                    remove_local=remove_local,
                    protocol=protocol,
                    file_name_override=rel,
                )
            if not ok:
                return CephIngestResult(ok=False, dataset_name=ds, protocol=protocol, error="upload_and_register failed")
            file_count = 1
            total_bytes = p.stat().st_size
            if protocol_norm == "s3":
                first_uri = f"s3://{mgr.bucket}/{key}"
            else:
                first_uri = f"cephfs://{p_abs}"
        else:
            root = p
            for fp in _iter_files(root):
                rel = str(fp.relative_to(root)).replace(os.sep, "/")
                # 可选：跳过 HF cache
                if rel.startswith(".cache/") or "/.cache/" in rel:
                    continue
                m = dict(meta or {})
                m.update({"dataset_name": ds, "relative_path": rel})
                if protocol_norm == "cephfs":
                    try:
                        fp_abs = str(fp.expanduser().resolve())
                    except Exception:
                        fp_abs = str(fp)
                    uri = f"cephfs://{fp_abs}"
                    ok = mgr.register_only(
                        dataset_name=ds,
                        file_name=rel[:255],
                        uri=uri,
                        file_size_bytes=int(fp.stat().st_size),
                        meta_dict=m,
                        protocol="cephfs",
                    )
                else:
                    key = f"{ds}/{rel}"
                    ok = mgr.upload_and_register_with_key(
                        str(fp),
                        dataset_name=ds,
                        object_key=key,
                        meta_dict=m,
                        remove_local=remove_local,
                        protocol=protocol,
                        file_name_override=rel[:255],
                    )
                if not ok:
                    return CephIngestResult(
                        ok=False,
                        dataset_name=ds,
                        protocol=protocol,
                        file_count=file_count,
                        total_bytes=total_bytes,
                        first_uri=first_uri,
                        error=f"failed at {rel}",
                    )
                file_count += 1
                try:
                    total_bytes += fp.stat().st_size
                except OSError:
                    pass
                if not first_uri and protocol_norm == "s3":
                    first_uri = f"s3://{mgr.bucket}/{key}"
                if not first_uri and protocol_norm == "cephfs":
                    try:
                        first_uri = f"cephfs://{str(fp.expanduser().resolve())}"
                    except Exception:
                        first_uri = f"cephfs://{str(fp)}"

            if remove_local:
                try:
                    # 若逐文件删除后目录为空，再清理目录
                    for sub in sorted(root.rglob("*"), reverse=True):
                        if sub.is_file():
                            continue
                        try:
                            sub.rmdir()
                        except OSError:
                            pass
                    try:
                        root.rmdir()
                    except OSError:
                        pass
                except Exception:
                    pass
        return CephIngestResult(
            ok=True,
            dataset_name=ds,
            protocol=protocol,
            file_count=file_count,
            total_bytes=total_bytes,
            first_uri=first_uri,
        )
    except Exception as e:
        logger.exception("Ceph ingest error: {}", e)
        return CephIngestResult(ok=False, dataset_name=ds, protocol=protocol, file_count=file_count, total_bytes=total_bytes, first_uri=first_uri, error=str(e)[:2000])


def build_dlm_kwargs_from_config(cfg: Any) -> Dict[str, Any]:
    """
    把 AppConfig 中的连接字段转换为 DataLakeManager kwargs。
    留空字段会回退到环境变量（与 database/datalake_manager.py 行为一致）。
    """
    def pick(v: str) -> Optional[str]:
        s = (v or "").strip()
        return s or None

    eps = pick(getattr(cfg, "ceph_endpoints", ""))
    endpoints = [x.strip() for x in eps.split(",") if x.strip()] if eps else None
    return {
        "pg_user": pick(getattr(cfg, "pg_user", "")),
        "pg_password": pick(getattr(cfg, "pg_password", "")),
        "pg_host": pick(getattr(cfg, "pg_host", "")),
        "pg_port": pick(getattr(cfg, "pg_port", "")),
        "pg_db": pick(getattr(cfg, "pg_db", "")),
        "ceph_access_key": pick(getattr(cfg, "ceph_access_key", "")),
        "ceph_secret_key": pick(getattr(cfg, "ceph_secret_key", "")),
        "ceph_endpoints": endpoints,
        "bucket": pick(getattr(cfg, "ceph_bucket", "")),
        "region": pick(getattr(cfg, "ceph_region", "")),
    }

