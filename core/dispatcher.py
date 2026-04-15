from __future__ import annotations

import random
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional
import json

import requests
from loguru import logger
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from robot_crawler.auth.token_manager import TokenManager
from robot_crawler.downloaders.base import BaseDownloader
from robot_crawler.downloaders.gcp_downloader import GCPDownloader
from robot_crawler.downloaders.gdrive_downloader import GDriveDownloader
from robot_crawler.downloaders.github_downloader import GitHubDownloader
from robot_crawler.downloaders.hf_downloader import HFDownloader, extract_hf_repo_id
from robot_crawler.downloaders.http_downloader import StreamHTTPDownloader
from robot_crawler.core.database import SourceType, TaskStatus
from robot_crawler.core.ceph_ingest import build_dlm_kwargs_from_config, ingest_local_path_to_datalake
from robot_crawler.db.models import PgDownloadTaskModel


def _is_rate_limit(msg: str) -> bool:
    s = (msg or "").lower()
    return "429" in s or "rate limit" in s or "too many requests" in s or "403" in s


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError, BrokenPipeError)):
        return True
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in {110, 111, 113}:
        return True
    if isinstance(exc, requests.RequestException):
        return True
    return False


@dataclass
class DispatcherConfig:
    concurrency: int = 3
    max_retries: int = 2
    backoff_seconds: int = 2
    network_retry_sleep_seconds: float = 30.0
    min_free_disk_gb: float = 50.0
    hf_max_workers: int = 8

    # DataLake（Ceph RGW / CephFS + PostgreSQL）
    ceph_enable: bool = False
    ceph_protocol: str = "s3"
    ceph_remove_local: bool = False
    # 将 AppConfig 透传进来以构造 DataLakeManager 连接参数（也可依赖环境变量）
    ceph_cfg: Optional[object] = None


class Dispatcher:
    """
    从 DB 拉取 PENDING，校验磁盘空间，派发到下载器；429 轮换 token，网络失败可回到 PENDING。
    """

    def __init__(
        self,
        SessionLocal: sessionmaker,
        *,
        data_dir: Path,
        tokens: TokenManager,
        config: DispatcherConfig,
    ) -> None:
        self.SessionLocal = SessionLocal
        self.data_dir = Path(data_dir)
        self.tokens = tokens
        self.cfg = config
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._datalake_lock = None
        self._dlm_kwargs: Optional[Dict[str, Any]] = None

        if getattr(self.cfg, "ceph_enable", False):
            try:
                self._dlm_kwargs = build_dlm_kwargs_from_config(self.cfg.ceph_cfg) if self.cfg.ceph_cfg else {}
            except Exception:
                self._dlm_kwargs = {}

    def _free_disk_gb(self, path: Path) -> float:
        try:
            usage = shutil.disk_usage(path.resolve())
            return usage.free / (1024**3)
        except Exception:
            return float("inf")

    def _check_disk(self) -> bool:
        free = self._free_disk_gb(self.data_dir)
        ok = free >= self.cfg.min_free_disk_gb
        if not ok:
            logger.warning(
                "Insufficient free disk: {:.2f} GiB < min_free_disk_gb={} (暂停调度)",
                free,
                self.cfg.min_free_disk_gb,
            )
        return ok

    def _build_downloader(
        self,
        source: str,
        target_url: str,
        *,
        rotate_hf: bool,
        rotate_gh: bool,
    ) -> tuple[Optional[BaseDownloader], Path]:
        st = source.upper()
        if st == SourceType.HUGGINGFACE.value:
            sub = self.data_dir / "hf_datasets"
            return (
                HFDownloader(
                    token=self.tokens.next_hf(rotate=rotate_hf),
                    base_dir=sub,
                    max_workers=self.cfg.hf_max_workers,
                ),
                sub,
            )
        if st == SourceType.GITHUB.value:
            sub = self.data_dir / "github_datasets"
            return (
                GitHubDownloader(token=self.tokens.next_github(rotate=rotate_gh), base_dir=sub),
                sub,
            )
        if st == SourceType.GCP_BUCKET.value:
            sub = self.data_dir / "gcp"
            return GCPDownloader(), sub
        if st == SourceType.GDRIVE.value:
            sub = self.data_dir / "gdrive"
            return GDriveDownloader(), sub
        if st == SourceType.HTTP_STREAM.value:
            sub = self.data_dir / "http"
            return StreamHTTPDownloader(), sub
        if st == SourceType.GENERIC.value:
            tu = (target_url or "").strip()
            if tu.startswith("http://") or tu.startswith("https://"):
                sub = self.data_dir / "http"
                return StreamHTTPDownloader(), sub
            return None, self.data_dir / "skipped"
        return None, self.data_dir / "skipped"

    def _process_one(self, task_id: str) -> str:
        SessionLocal = self.SessionLocal
        with SessionLocal() as session:
            task = session.get(PgDownloadTaskModel, task_id)
            if not task or task.status not in (
                TaskStatus.PENDING.value,
                TaskStatus.FAILED.value,
            ):
                return "skipped"
            src_type = task.source_type
            target_url = task.target_url
            task.status = TaskStatus.DOWNLOADING.value
            task.retry_count = int(task.retry_count or 0) + 1
            session.commit()

        last_err = ""
        rotate_hf = False
        rotate_gh = False
        for attempt in range(self.cfg.max_retries + 1):
            if not self._check_disk():
                with SessionLocal() as session:
                    t = session.get(PgDownloadTaskModel, task_id)
                    if t:
                        t.status = TaskStatus.PENDING.value
                        t.last_error = "Paused: insufficient disk space"
                        session.commit()
                return "pending"

            dl, dest_root = self._build_downloader(
                src_type,
                target_url,
                rotate_hf=rotate_hf,
                rotate_gh=rotate_gh,
            )
            if dl is None:
                with SessionLocal() as session:
                    t = session.get(PgDownloadTaskModel, task_id)
                    if t:
                        t.status = TaskStatus.SKIPPED.value
                        t.last_error = f"Unsupported source_type: {t.source_type}"
                        session.commit()
                return "skipped"
            try:
                start_ts = time.time()
                outcome = dl.run(target_url, dest_root, progress=None)
                elapsed = max(1e-6, time.time() - start_ts)
                # 仅在成功或有实际字节数时打印平均速度（GiB/s）
                if outcome.bytes_downloaded and elapsed > 0:
                    speed_gib_per_s = (outcome.bytes_downloaded / (1024**3)) / elapsed
                    logger.info(
                        "download task={} source_type={} bytes={} elapsed={:.2f}s speed={:.3f} GiB/s",
                        task_id,
                        src_type,
                        outcome.bytes_downloaded,
                        elapsed,
                        speed_gib_per_s,
                    )
                    print(
                        f"[speed] task={task_id} type={src_type} "
                        f"bytes={outcome.bytes_downloaded} elapsed={elapsed:.2f}s "
                        f"≈ {speed_gib_per_s:.3f} GiB/s"
                    )
            except Exception as e:
                last_err = str(e)[:4000]
                if _is_transient(e):
                    with SessionLocal() as session:
                        t = session.get(PgDownloadTaskModel, task_id)
                        if t:
                            t.status = TaskStatus.PENDING.value
                            t.last_error = last_err
                            session.commit()
                    time.sleep(self.cfg.network_retry_sleep_seconds + random.uniform(0, 3))
                    continue
                with SessionLocal() as session:
                    t = session.get(PgDownloadTaskModel, task_id)
                    if t:
                        t.status = TaskStatus.FAILED.value
                        t.last_error = last_err
                        session.commit()
                return "failed"
            last_err = outcome.error or ""

            if outcome.ok:
                with SessionLocal() as session:
                    t = session.get(PgDownloadTaskModel, task_id)
                    if t:
                        t.local_path = outcome.local_path
                        t.downloaded_size = outcome.bytes_downloaded
                        t.total_size = outcome.total_size or outcome.bytes_downloaded
                        t.last_error = ""

                        # 可选：上传到 Ceph 并写 PG 元数据（落库）
                        if getattr(self.cfg, "ceph_enable", False) and outcome.local_path:
                            t.status = TaskStatus.INGESTING.value
                            session.commit()

                            try:
                                try:
                                    meta = t.meta or {}
                                except Exception:
                                    meta = {}
                                dataset_name = ""
                                if meta.get("extra_metadata", {}).get("hf_info", {}).get("repo_id"):
                                    dataset_name = str(meta["extra_metadata"]["hf_info"]["repo_id"])
                                # 与《入湖字段说明》一致：HF 任务优先用 repo_id（jxu124/OpenX-Embodiment），
                                # _safe_dataset_name 会变为 jxu124__OpenX-Embodiment，和手动 cephfs-scan --cephfs-dataset-name 对齐。
                                if not dataset_name and t.source_type == SourceType.HUGGINGFACE.value:
                                    rid = extract_hf_repo_id(t.target_url or "")
                                    if rid:
                                        dataset_name = rid
                                if not dataset_name:
                                    dataset_name = (meta.get("target_name") or "") or (t.entry_id or "") or t.source_type
                                res = ingest_local_path_to_datalake(
                                    outcome.local_path,
                                    dataset_name=dataset_name,
                                    meta={
                                        "download_task_id": t.task_id,
                                        "entry_id": t.entry_id,
                                        "target_url": t.target_url,
                                        "source_type": t.source_type,
                                        "meta": meta,
                                    },
                                    protocol=str(getattr(self.cfg, "ceph_protocol", "s3")),
                                    remove_local=bool(getattr(self.cfg, "ceph_remove_local", False)),
                                    dlm_kwargs=self._dlm_kwargs or {},
                                )
                                meta.setdefault("datalake", {})
                                meta["datalake"].update(
                                    {
                                        "ok": res.ok,
                                        "dataset_name": res.dataset_name,
                                        "protocol": res.protocol,
                                        "file_count": res.file_count,
                                        "total_bytes": res.total_bytes,
                                        "first_uri": res.first_uri,
                                        "error": res.error,
                                    }
                                )
                                t.meta = meta
                                if res.ok:
                                    t.status = TaskStatus.INGESTED.value
                                    if getattr(self.cfg, "ceph_remove_local", False):
                                        t.local_path = ""
                                    session.commit()
                                    return "completed"
                                else:
                                    t.status = TaskStatus.INGEST_FAILED.value
                                    t.last_error = (res.error or "Ceph ingest failed")[:4000]
                                    session.commit()
                                    return "failed"
                            except Exception as e:
                                t.status = TaskStatus.INGEST_FAILED.value
                                t.last_error = f"Ceph ingest exception: {e}"[:4000]
                                session.commit()
                                return "failed"
                        else:
                            t.status = TaskStatus.COMPLETED.value
                            session.commit()
                return "completed"

            if _is_rate_limit(last_err):
                rotate_hf = True
                rotate_gh = True
            if attempt < self.cfg.max_retries:
                time.sleep(max(1, self.cfg.backoff_seconds * (2**attempt)))
                continue

            with SessionLocal() as session:
                t = session.get(PgDownloadTaskModel, task_id)
                if t:
                    t.status = TaskStatus.FAILED.value
                    t.last_error = last_err
                    session.commit()
            return "failed"

        return "failed"

    def _fetch_pending_ids(self, session: Session, limit: Optional[int], *, include_failed: bool) -> list[str]:
        statuses = [TaskStatus.PENDING.value]
        if include_failed:
            statuses.append(TaskStatus.FAILED.value)
        q = (
            select(PgDownloadTaskModel.task_id)
            .where(PgDownloadTaskModel.status.in_(statuses))
            .order_by(PgDownloadTaskModel.updated_at.asc())
        )
        if limit and limit > 0:
            q = q.limit(limit)
        return list(session.scalars(q).all())

    def run(self, *, limit: Optional[int] = None, include_failed: bool = False) -> Dict[str, int]:
        if not self._check_disk():
            return {"picked": 0, "completed": 0, "failed": 0, "skipped": 0, "pending": 0}
        with self.SessionLocal() as session:
            ids = self._fetch_pending_ids(session, limit, include_failed=include_failed)
        if not ids:
            return {"picked": 0, "completed": 0, "failed": 0, "skipped": 0}
        stats = {"picked": len(ids), "completed": 0, "failed": 0, "skipped": 0}
        with ThreadPoolExecutor(max_workers=max(1, self.cfg.concurrency)) as ex:
            futures = {ex.submit(self._process_one, tid): tid for tid in ids}
            for f in as_completed(futures):
                try:
                    key = f.result()
                    if key in stats:
                        stats[key] += 1
                    elif key == "pending":
                        stats.setdefault("pending", 0)
                        stats["pending"] += 1
                except Exception as e:
                    logger.exception("dispatcher worker: {}", e)
                    stats["failed"] += 1
        return stats
