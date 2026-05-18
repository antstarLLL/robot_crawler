from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import delete, select, text, update

from robot_crawler.database.datalake_manager import connect_rgw_from_env
from robot_crawler.db.engine import get_pg_context
from robot_crawler.db.migrations import ensure_schema
from robot_crawler.db.models import DatasetCatalogModel, ImportTaskItemModel, ImportTaskLogModel, ImportTaskModel


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _safe_rel_path(p: str) -> str:
    s = (p or "").replace("\\", "/")
    while s.startswith("/"):
        s = s[1:]
    parts = [x for x in s.split("/") if x not in ("", ".", "..")]
    return "/".join(parts)


def _read_meminfo_kb() -> Dict[str, int]:
    out: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if ":" not in line:
                    continue
                k, rest = line.split(":", 1)
                v = rest.strip().split()
                if not v:
                    continue
                try:
                    out[k.strip()] = int(v[0])
                except Exception:
                    continue
    except Exception:
        return {}
    return out


class TokenBucket:
    def __init__(self, *, bytes_per_sec: int):
        self.bytes_per_sec = int(bytes_per_sec)
        self._lock = threading.Lock()
        self._tokens = float(max(0, self.bytes_per_sec))
        self._last = time.monotonic()

    def wait(self, nbytes: int) -> None:
        if self.bytes_per_sec <= 0:
            return
        need = float(max(0, int(nbytes)))
        if need <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(float(self.bytes_per_sec), self._tokens + elapsed * float(self.bytes_per_sec))
                if self._tokens >= need:
                    self._tokens -= need
                    return
                missing = need - self._tokens
            time.sleep(max(0.01, missing / float(self.bytes_per_sec)))


@dataclass(frozen=True)
class ImportConfig:
    dataset_name: str
    sources: List[str]
    storage_protocol: str = "s3"
    bucket: str = ""
    target_prefix: str = ""
    cephfs_root: str = ""
    concurrency: int = 2
    bytes_per_sec_limit: int = 0
    retry_limit: int = 5
    rollback_on_failure: bool = False
    part_size_bytes: int = 64 * 1024 * 1024
    follow_symlinks: bool = False


@dataclass(frozen=True)
class LocalFileItem:
    local_path: str
    rel_path: str
    size_bytes: int


def collect_local_files(sources: Sequence[str], *, follow_symlinks: bool = False) -> List[LocalFileItem]:
    items: List[LocalFileItem] = []
    for src in sources:
        raw = (src or "").strip()
        if not raw:
            continue
        p = Path(raw).expanduser()
        if not p.exists():
            continue
        if p.is_file():
            st = p.stat()
            items.append(LocalFileItem(local_path=str(p.resolve()), rel_path=_safe_rel_path(p.name), size_bytes=int(st.st_size)))
            continue
        if p.is_dir():
            root = p.resolve()
            for dirpath, dirnames, filenames in os.walk(str(root), followlinks=follow_symlinks):
                if not follow_symlinks:
                    dirnames[:] = [d for d in dirnames if not Path(dirpath, d).is_symlink()]
                for fn in filenames:
                    fp = Path(dirpath) / fn
                    if (not follow_symlinks) and fp.is_symlink():
                        continue
                    try:
                        st = fp.stat()
                    except Exception:
                        continue
                    rel = _safe_rel_path(str(fp.resolve()).replace(str(root) + "/", ""))
                    items.append(LocalFileItem(local_path=str(fp.resolve()), rel_path=rel, size_bytes=int(st.st_size)))
            continue
    uniq: Dict[str, LocalFileItem] = {}
    for it in items:
        uniq[it.local_path] = it
    return list(uniq.values())


def _join_s3_key(prefix: str, rel_path: str) -> str:
    p = _safe_rel_path(prefix)
    r = _safe_rel_path(rel_path)
    if p and r:
        return f"{p}/{r}"
    return p or r


def _retry_sleep(attempt: int) -> None:
    base = min(8.0, 0.25 * (2 ** max(0, attempt)))
    time.sleep(base + (0.05 * float(attempt)))


def _sha256_stream(chunks: Iterable[bytes]) -> str:
    h = hashlib.sha256()
    for c in chunks:
        if c:
            h.update(c)
    return h.hexdigest()


def _iter_file_chunks(path: str, *, chunk_size: int, start_offset: int = 0) -> Iterable[bytes]:
    with open(path, "rb") as f:
        if start_offset > 0:
            f.seek(start_offset)
        while True:
            b = f.read(chunk_size)
            if not b:
                break
            yield b


def _copy_to_cephfs_resumable(
    *,
    src_path: str,
    dst_path: str,
    limiter: Optional["TokenBucket"],
    retry_limit: int,
    chunk_size: int = 8 * 1024 * 1024,
) -> Tuple[int, str]:
    src = Path(src_path)
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(src_path)

    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(dst) + ".partial")

    if dst.exists() and dst.is_file() and dst.stat().st_size == src.stat().st_size:
        sha = _sha256_stream(_iter_file_chunks(str(src), chunk_size=chunk_size))
        return int(src.stat().st_size), sha

    if tmp.exists() and tmp.is_file() and tmp.stat().st_size > src.stat().st_size:
        tmp.unlink(missing_ok=True)

    attempt = 0
    while True:
        try:
            start = int(tmp.stat().st_size) if tmp.exists() else 0
            mode = "ab" if start > 0 else "wb"
            sha = hashlib.sha256()
            offset = 0
            with open(str(tmp), mode) as out:
                for c in _iter_file_chunks(str(src), chunk_size=chunk_size, start_offset=0):
                    if not c:
                        break
                    sha.update(c)
                    end = offset + len(c)
                    if end <= start:
                        offset = end
                        continue
                    if start > offset:
                        c = c[start - offset :]
                    if limiter:
                        limiter.wait(len(c))
                    out.write(c)
                    offset = end
            os.replace(str(tmp), str(dst))
            return int(dst.stat().st_size), sha.hexdigest()
        except Exception:
            attempt += 1
            if attempt > max(0, int(retry_limit)):
                raise
            _retry_sleep(attempt)


class StorageAdapter:
    protocol: str

    def upload_one(
        self,
        *,
        manager: "ImportManager",
        task_id: str,
        item_id: int,
        dataset_name: str,
        prefix: str,
        limiter: Optional["TokenBucket"],
        retry_limit: int,
    ) -> Tuple[bool, str | None, int, str, str | None]:
        raise NotImplementedError()

    def rollback(self, *, manager: "ImportManager", task_id: str, uris: List[str]) -> None:
        raise NotImplementedError()


class S3StorageAdapter(StorageAdapter):
    def __init__(self, *, client: Any, bucket: str, part_size: int):
        self.protocol = "s3"
        self.client = client
        self.bucket = bucket
        self.part_size = int(part_size)

    def upload_one(
        self,
        *,
        manager: "ImportManager",
        task_id: str,
        item_id: int,
        dataset_name: str,
        prefix: str,
        limiter: Optional["TokenBucket"],
        retry_limit: int,
    ) -> Tuple[bool, str | None, int, str, str | None]:
        return manager._upload_one(
            task_id=task_id,
            item_id=item_id,
            dataset_name=dataset_name,
            protocol="s3",
            s3_client=self.client,
            bucket=self.bucket,
            prefix=prefix,
            part_size=self.part_size,
            limiter=limiter,
            retry_limit=retry_limit,
        )

    def rollback(self, *, manager: "ImportManager", task_id: str, uris: List[str]) -> None:
        manager._rollback_uploaded(task_id, "s3", self.client, uris)


class CephfsStorageAdapter(StorageAdapter):
    def __init__(self):
        self.protocol = "cephfs"

    def upload_one(
        self,
        *,
        manager: "ImportManager",
        task_id: str,
        item_id: int,
        dataset_name: str,
        prefix: str,
        limiter: Optional["TokenBucket"],
        retry_limit: int,
    ) -> Tuple[bool, str | None, int, str, str | None]:
        return manager._upload_one(
            task_id=task_id,
            item_id=item_id,
            dataset_name=dataset_name,
            protocol="cephfs",
            s3_client=None,
            bucket="",
            prefix=prefix,
            part_size=0,
            limiter=limiter,
            retry_limit=retry_limit,
        )

    def rollback(self, *, manager: "ImportManager", task_id: str, uris: List[str]) -> None:
        manager._rollback_uploaded(task_id, "cephfs", None, uris)


class ImportManager:
    def __init__(self):
        self.pg = get_pg_context(None)
        ensure_schema(self.pg.engine)
        self._lock = threading.Lock()
        self._threads: Dict[str, threading.Thread] = {}

    def _log(self, task_id: str, level: str, message: str) -> None:
        msg = (message or "").strip()
        if not msg:
            return
        with self.pg.SessionLocal() as session:
            session.add(ImportTaskLogModel(task_id=task_id, level=level[:16], message=msg))
            session.commit()

    def create_task(self, cfg: ImportConfig) -> str:
        task_id = f"imp_{uuid.uuid4().hex[:16]}"
        files = collect_local_files(cfg.sources, follow_symlinks=cfg.follow_symlinks)
        total_items = len(files)
        total_bytes = sum(int(x.size_bytes) for x in files)

        bucket = cfg.bucket.strip()
        proto = cfg.storage_protocol.strip().lower()
        if proto == "s3" and not bucket:
            bucket = (os.getenv("CEPH_BUCKET") or "robotics-datasets").strip() or "robotics-datasets"
        if proto != "s3":
            bucket = ""
        if proto == "s3":
            target_prefix = _safe_rel_path(cfg.target_prefix or (cfg.dataset_name or ""))
        else:
            target_prefix = _safe_rel_path(cfg.target_prefix or "")

        with self.pg.SessionLocal() as session:
            session.add(
                ImportTaskModel(
                    task_id=task_id,
                    status="PENDING",
                    source_type="local",
                    source_spec={"sources": list(cfg.sources)},
                    dataset_name=(cfg.dataset_name or "").strip(),
                    storage_protocol=cfg.storage_protocol.strip().lower(),
                    bucket=bucket,
                    target_prefix=target_prefix,
                    total_items=total_items,
                    total_bytes=total_bytes,
                    concurrency=max(1, int(cfg.concurrency)),
                    bytes_per_sec_limit=max(0, int(cfg.bytes_per_sec_limit)),
                    retry_limit=max(0, int(cfg.retry_limit)),
                    rollback_on_failure=1 if cfg.rollback_on_failure else 0,
                    meta={
                        "part_size_bytes": int(cfg.part_size_bytes),
                        "follow_symlinks": bool(cfg.follow_symlinks),
                        "cephfs_root": (cfg.cephfs_root or "").strip(),
                    },
                )
            )
            for f in files:
                session.add(
                    ImportTaskItemModel(
                        task_id=task_id,
                        status="PENDING",
                        local_path=f.local_path,
                        rel_path=_safe_rel_path(f.rel_path),
                        file_size_bytes=int(f.size_bytes),
                        uploaded_bytes=0,
                        parts_json={},
                    )
                )
            session.commit()

        self._log(task_id, "INFO", f"任务创建：items={total_items}, bytes={total_bytes}")
        return task_id

    def start_task(self, task_id: str) -> None:
        with self._lock:
            if task_id in self._threads and self._threads[task_id].is_alive():
                return
            t = threading.Thread(target=self._run_task, args=(task_id,), daemon=True)
            self._threads[task_id] = t
            t.start()

    def cancel_task(self, task_id: str) -> None:
        with self.pg.SessionLocal() as session:
            session.execute(
                update(ImportTaskModel)
                .where(ImportTaskModel.task_id == task_id)
                .values(status="CANCELED", last_error="canceled by user")
            )
            session.execute(
                update(ImportTaskItemModel)
                .where(ImportTaskItemModel.task_id == task_id)
                .where(ImportTaskItemModel.status.in_(["PENDING", "RUNNING"]))
                .values(status="CANCELED", last_error="canceled by user")
            )
            session.commit()
        self._log(task_id, "WARNING", "任务已标记为取消")

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self.pg.SessionLocal() as session:
            t = session.get(ImportTaskModel, task_id)
            if not t:
                return None
            return {
                "task_id": t.task_id,
                "status": t.status,
                "storage_protocol": t.storage_protocol,
                "bucket": t.bucket,
                "target_prefix": t.target_prefix,
                "total_items": int(t.total_items or 0),
                "total_bytes": int(t.total_bytes or 0),
                "completed_items": int(t.completed_items or 0),
                "completed_bytes": int(t.completed_bytes or 0),
                "concurrency": int(t.concurrency or 0),
                "bytes_per_sec_limit": int(t.bytes_per_sec_limit or 0),
                "retry_limit": int(t.retry_limit or 0),
                "rollback_on_failure": bool(int(t.rollback_on_failure or 0)),
                "last_error": t.last_error,
                "meta": t.meta or {},
                "created_at": t.created_at.isoformat() if t.created_at else "",
                "updated_at": t.updated_at.isoformat() if t.updated_at else "",
            }

    def list_tasks(self, *, limit: int = 50) -> List[Dict[str, Any]]:
        lim = max(1, min(200, int(limit)))
        with self.pg.SessionLocal() as session:
            rows = session.scalars(select(ImportTaskModel).order_by(ImportTaskModel.updated_at.desc()).limit(lim)).all()
            out: List[Dict[str, Any]] = []
            for t in rows:
                out.append(
                    {
                        "task_id": t.task_id,
                        "status": t.status,
                        "storage_protocol": t.storage_protocol,
                        "bucket": t.bucket,
                        "target_prefix": t.target_prefix,
                        "total_items": int(t.total_items or 0),
                        "total_bytes": int(t.total_bytes or 0),
                        "completed_items": int(t.completed_items or 0),
                        "completed_bytes": int(t.completed_bytes or 0),
                        "last_error": t.last_error,
                        "updated_at": t.updated_at.isoformat() if t.updated_at else "",
                    }
                )
            return out

    def list_logs(self, task_id: str, *, limit: int = 200) -> List[Dict[str, Any]]:
        lim = max(1, min(2000, int(limit)))
        with self.pg.SessionLocal() as session:
            rows = (
                session.scalars(
                    select(ImportTaskLogModel)
                    .where(ImportTaskLogModel.task_id == task_id)
                    .order_by(ImportTaskLogModel.id.desc())
                    .limit(lim)
                )
                .all()
            )
            rows = list(reversed(rows))
            return [
                {
                    "id": int(r.id),
                    "level": r.level,
                    "message": r.message,
                    "created_at": r.created_at.isoformat() if r.created_at else "",
                }
                for r in rows
            ]

    def list_logs_incremental(self, task_id: str, *, after_id: int = 0, limit: int = 500) -> List[Dict[str, Any]]:
        """返回 id > after_id 的日志行，按 id 升序，供 SSE / 轮询增量拉取。"""
        lim = max(1, min(2000, int(limit)))
        aid = max(0, int(after_id))
        with self.pg.SessionLocal() as session:
            rows = (
                session.scalars(
                    select(ImportTaskLogModel)
                    .where(ImportTaskLogModel.task_id == task_id, ImportTaskLogModel.id > aid)
                    .order_by(ImportTaskLogModel.id.asc())
                    .limit(lim)
                )
                .all()
            )
            return [
                {
                    "id": int(r.id),
                    "level": r.level,
                    "message": r.message,
                    "created_at": r.created_at.isoformat() if r.created_at else "",
                }
                for r in rows
            ]

    def _should_throttle(self) -> bool:
        try:
            load1 = os.getloadavg()[0]
            cpu_count = max(1, os.cpu_count() or 1)
            if load1 > float(cpu_count) * 1.5:
                return True
        except Exception:
            pass
        mem = _read_meminfo_kb()
        if mem:
            avail_kb = int(mem.get("MemAvailable", 0))
            if 0 < avail_kb < 512 * 1024:
                return True
        return False

    def _run_task(self, task_id: str) -> None:
        try:
            with self.pg.SessionLocal() as session:
                task = session.get(ImportTaskModel, task_id)
                if not task:
                    return
                # 仅终态任务不再调度；FAILED/RUNNING/PENDING 允许再次进入（断点续跑 / 恢复）
                if task.status in ("COMPLETED", "CANCELED"):
                    return
                # 新 worker 接管时，清理上次异常退出留在 RUNNING 的条目，避免永远不被轮询
                session.execute(
                    update(ImportTaskItemModel)
                    .where(ImportTaskItemModel.task_id == task_id, ImportTaskItemModel.status == "RUNNING")
                    .values(status="PENDING", last_error="", started_at=None)
                )
                session.execute(
                    update(ImportTaskModel)
                    .where(ImportTaskModel.task_id == task_id)
                    .values(status="RUNNING", last_error="")
                )
                session.commit()

            self._log(task_id, "INFO", "任务开始执行")

            with self.pg.SessionLocal() as session:
                task = session.get(ImportTaskModel, task_id)
                if not task:
                    return
                protocol = (task.storage_protocol or "s3").strip().lower()
                dataset_name = (task.dataset_name or "").strip() or task_id
                bucket = (task.bucket or "").strip()
                prefix = _safe_rel_path(task.target_prefix or "")
                part_size = int((task.meta or {}).get("part_size_bytes") or 64 * 1024 * 1024)
                cephfs_root = (
                    (str((task.meta or {}).get("cephfs_root") or "")).strip()
                    or (os.getenv("CEPHFS_ROOT") or "").strip()
                    or "/home/ubuntu/cephfs/Robotdata"
                )
                retry_limit = int(task.retry_limit or 0)
                rollback = bool(int(task.rollback_on_failure or 0))
                bytes_limit = int(task.bytes_per_sec_limit or 0)
                concurrency = max(1, int(task.concurrency or 1))

            limiter = TokenBucket(bytes_per_sec=bytes_limit) if bytes_limit > 0 else None

            s3_client = None
            endpoint = None
            adapter: StorageAdapter
            if protocol == "s3":
                s3_client, endpoint = connect_rgw_from_env()
                if bucket:
                    try:
                        s3_client.head_bucket(Bucket=bucket)
                    except Exception:
                        s3_client.create_bucket(Bucket=bucket)
                self._log(task_id, "INFO", f"RGW endpoint={endpoint}, bucket={bucket}")
                adapter = S3StorageAdapter(client=s3_client, bucket=bucket, part_size=part_size)
            elif protocol == "cephfs":
                if not cephfs_root:
                    raise RuntimeError("CEPHFS_ROOT is required for cephfs import")
                r = Path(cephfs_root).expanduser().resolve()
                if not r.exists() or not r.is_dir():
                    raise RuntimeError(f"invalid CEPHFS_ROOT: {r}")
                if not os.access(str(r), os.W_OK):
                    raise RuntimeError(f"CEPHFS_ROOT not writable: {r}")
                os.environ["CEPHFS_ROOT"] = str(r)
                self._log(task_id, "INFO", f"CEPHFS_ROOT={r}")
                adapter = CephfsStorageAdapter()
            else:
                raise RuntimeError(f"unsupported storage_protocol: {protocol}")

            uploaded_uris: List[str] = []

            while True:
                with self.pg.SessionLocal() as session:
                    task = session.get(ImportTaskModel, task_id)
                    if not task:
                        return
                    if task.status == "CANCELED":
                        self._log(task_id, "WARNING", "任务已取消，退出执行循环")
                        return

                    items = (
                        session.scalars(
                            select(ImportTaskItemModel)
                            .where(ImportTaskItemModel.task_id == task_id)
                            .where(ImportTaskItemModel.status.in_(["PENDING", "FAILED"]))
                            .order_by(ImportTaskItemModel.id.asc())
                            .limit(concurrency)
                        )
                        .all()
                    )
                    if not items:
                        break

                    for it in items:
                        session.execute(
                            update(ImportTaskItemModel)
                            .where(ImportTaskItemModel.id == it.id)
                            .values(status="RUNNING", last_error="", started_at=_utc_now())
                        )
                    session.commit()

                if self._should_throttle():
                    self._log(task_id, "WARNING", "系统负载偏高或可用内存偏低，自动限流：sleep 1s")
                    time.sleep(1.0)

                futures = {}
                with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
                    for it in items:
                        fut = ex.submit(
                            adapter.upload_one,
                            manager=self,
                            task_id=task_id,
                            item_id=int(it.id),
                            dataset_name=dataset_name,
                            prefix=prefix,
                            limiter=limiter,
                            retry_limit=retry_limit,
                        )
                        futures[fut] = it

                    for fut in as_completed(list(futures.keys())):
                        it = futures[fut]
                        try:
                            ok, uri, uploaded_bytes, sha256, err = fut.result()
                        except Exception as e:
                            ok, uri, uploaded_bytes, sha256, err = False, None, 0, "", str(e)

                        with self.pg.SessionLocal() as session:
                            if ok and uri:
                                uploaded_uris.append(uri)
                                session.execute(
                                    update(ImportTaskItemModel)
                                    .where(ImportTaskItemModel.id == int(it.id))
                                    .values(
                                        status="COMPLETED",
                                        s3_uri=uri,
                                        uploaded_bytes=int(uploaded_bytes or 0),
                                        sha256=sha256 or "",
                                        finished_at=_utc_now(),
                                        last_error="",
                                    )
                                )
                                session.execute(
                                    update(ImportTaskModel)
                                    .where(ImportTaskModel.task_id == task_id)
                                    .values(
                                        completed_items=ImportTaskModel.completed_items + 1,
                                        completed_bytes=ImportTaskModel.completed_bytes + int(uploaded_bytes or 0),
                                        updated_at=_utc_now(),
                                    )
                                )
                                session.commit()
                            else:
                                session.execute(
                                    update(ImportTaskItemModel)
                                    .where(ImportTaskItemModel.id == int(it.id))
                                    .values(status="FAILED", last_error=(err or "unknown error"), finished_at=_utc_now())
                                )
                                session.execute(
                                    update(ImportTaskModel)
                                    .where(ImportTaskModel.task_id == task_id)
                                    .values(last_error=(err or "unknown error"), updated_at=_utc_now())
                                )
                                session.commit()
                                self._log(task_id, "ERROR", f"单文件失败：{it.local_path} :: {err}")
                                if rollback:
                                    adapter.rollback(manager=self, task_id=task_id, uris=uploaded_uris)
                                    with self.pg.SessionLocal() as s2:
                                        s2.execute(
                                            update(ImportTaskModel)
                                            .where(ImportTaskModel.task_id == task_id)
                                            .values(status="FAILED", last_error=(err or "unknown error"))
                                        )
                                        s2.commit()
                                    return

            with self.pg.SessionLocal() as session:
                session.execute(
                    update(ImportTaskModel).where(ImportTaskModel.task_id == task_id).values(status="COMPLETED")
                )
                session.commit()
            self._log(task_id, "INFO", "任务完成")
        except Exception as e:
            self._log(task_id, "ERROR", f"任务异常退出：{e}")
            with self.pg.SessionLocal() as session:
                session.execute(update(ImportTaskModel).where(ImportTaskModel.task_id == task_id).values(status="FAILED", last_error=str(e)))
                session.commit()

    def _rollback_uploaded(self, task_id: str, protocol: str, s3_client: Any, uris: List[str]) -> None:
        if not uris:
            return
        self._log(task_id, "WARNING", f"回滚开始：将删除已写入对象数={len(uris)}")
        for uri in uris:
            try:
                if protocol == "s3":
                    if not uri.lower().startswith("s3://"):
                        continue
                    rest = uri[5:].lstrip("/")
                    if "/" not in rest:
                        continue
                    bucket, key = rest.split("/", 1)
                    s3_client.delete_object(Bucket=bucket, Key=key)
                elif protocol == "cephfs":
                    if not uri.lower().startswith("cephfs://"):
                        continue
                    root = (os.getenv("CEPHFS_ROOT") or "").strip()
                    if not root:
                        continue
                    p = Path(uri[len("cephfs://") :]).expanduser().resolve()
                    r = Path(root).expanduser().resolve()
                    rp = str(r).rstrip("/") + "/"
                    if not str(p).startswith(rp):
                        continue
                    if p.exists() and p.is_file():
                        p.unlink(missing_ok=True)
                with self.pg.SessionLocal() as session:
                    session.execute(delete(DatasetCatalogModel).where(DatasetCatalogModel.s3_path == uri))
                    session.commit()
            except Exception as e:
                self._log(task_id, "ERROR", f"回滚删除失败：{uri} :: {e}")

    def _upload_one(
        self,
        *,
        task_id: str,
        item_id: int,
        dataset_name: str,
        protocol: str,
        s3_client: Any,
        bucket: str,
        prefix: str,
        part_size: int,
        limiter: Optional[TokenBucket],
        retry_limit: int,
    ) -> Tuple[bool, str | None, int, str, str | None]:
        with self.pg.SessionLocal() as session:
            it = session.get(ImportTaskItemModel, item_id)
            if not it:
                return False, None, 0, "", "item not found"
            local_path = str(it.local_path or "")
            rel_path = _safe_rel_path(str(it.rel_path or Path(local_path).name))
            size_bytes = int(it.file_size_bytes or 0)
            upload_id = str(it.upload_id or "")
            parts_state = dict(it.parts_json or {})

        p = Path(local_path)
        if not p.exists() or not p.is_file():
            return False, None, 0, "", f"local file missing: {local_path}"

        if protocol == "cephfs":
            root = (os.getenv("CEPHFS_ROOT") or "").strip()
            if not root:
                return False, None, 0, "", "CEPHFS_ROOT is empty"
            r = Path(root).expanduser().resolve()
            dst = (r / _safe_rel_path(prefix) / _safe_rel_path(rel_path)).resolve()
            rp = str(r).rstrip("/") + "/"
            if not str(dst).startswith(rp):
                return False, None, 0, "", "dst path outside CEPHFS_ROOT"
            try:
                nbytes, sha = _copy_to_cephfs_resumable(
                    src_path=local_path,
                    dst_path=str(dst),
                    limiter=limiter,
                    retry_limit=retry_limit,
                )
            except Exception as e:
                return False, None, 0, "", f"cephfs copy failed: {e}"
            uri = f"cephfs://{str(dst)}"
            try:
                with self.pg.SessionLocal() as session:
                    session.merge(
                        DatasetCatalogModel(
                            dataset_name=(dataset_name or "").strip() or ("local:" + (task_id or "")),
                            file_name=str(Path(rel_path).name),
                            s3_path=uri,
                            file_size_bytes=int(nbytes),
                            download_status="COMPLETED",
                            storage_protocol="cephfs",
                            meta={
                                "import_task_id": task_id,
                                "local_path": local_path,
                                "rel_path": rel_path,
                                "sha256": sha,
                            },
                        )
                    )
                    session.commit()
            except Exception as e:
                try:
                    dst.unlink(missing_ok=True)
                except Exception:
                    pass
                return False, None, int(nbytes), sha, f"register catalog failed: {e}"
            return True, uri, int(nbytes), sha, None

        if protocol != "s3":
            return False, None, 0, "", f"unsupported protocol: {protocol}"

        key = _join_s3_key(prefix, rel_path)
        s3_uri = f"s3://{bucket}/{key}"

        def ensure_upload_id() -> str:
            nonlocal upload_id
            if upload_id:
                return upload_id
            resp = s3_client.create_multipart_upload(Bucket=bucket, Key=key)
            upload_id = str(resp["UploadId"])
            with self.pg.SessionLocal() as session:
                session.execute(update(ImportTaskItemModel).where(ImportTaskItemModel.id == item_id).values(upload_id=upload_id))
                session.commit()
            return upload_id

        part_size_eff = max(5 * 1024 * 1024, int(part_size or 64 * 1024 * 1024))
        uploaded_map: Dict[str, str] = {}
        if isinstance(parts_state.get("parts"), dict):
            uploaded_map = {str(k): str(v) for k, v in parts_state.get("parts", {}).items()}

        try:
            uid = ensure_upload_id()
        except Exception as e:
            return False, None, 0, "", f"create multipart upload failed: {e}"

        if uid and not uploaded_map:
            try:
                marker = 0
                while True:
                    resp = s3_client.list_parts(
                        Bucket=bucket,
                        Key=key,
                        UploadId=uid,
                        PartNumberMarker=marker,
                        MaxParts=1000,
                    )
                    for pinfo in resp.get("Parts") or []:
                        pn = str(int(pinfo.get("PartNumber") or 0))
                        et = str(pinfo.get("ETag") or "")
                        if pn and et:
                            uploaded_map[pn] = et
                    if resp.get("IsTruncated"):
                        marker = int(resp.get("NextPartNumberMarker") or 0)
                        if marker <= 0:
                            break
                    else:
                        break
            except Exception:
                pass

        hasher = hashlib.sha256()
        uploaded_bytes = 0
        parts: List[Dict[str, Any]] = []
        total_parts = (size_bytes + part_size_eff - 1) // part_size_eff
        with open(local_path, "rb") as f:
            for part_number in range(1, total_parts + 1):
                pn = str(part_number)
                offset = (part_number - 1) * part_size_eff
                need = min(part_size_eff, size_bytes - offset)
                f.seek(offset)
                chunk = f.read(need)
                if len(chunk) != need:
                    try:
                        s3_client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=uid)
                    except Exception:
                        pass
                    return False, None, int(uploaded_bytes), "", f"short read: expect={need}, got={len(chunk)}"
                hasher.update(chunk)

                if pn in uploaded_map:
                    parts.append({"PartNumber": part_number, "ETag": uploaded_map[pn]})
                    uploaded_bytes += int(need)
                    continue

                attempt = 0
                while True:
                    if limiter:
                        limiter.wait(need)
                    try:
                        resp = s3_client.upload_part(
                            Bucket=bucket,
                            Key=key,
                            UploadId=uid,
                            PartNumber=part_number,
                            Body=chunk,
                        )
                        etag = str(resp.get("ETag") or "")
                        if not etag:
                            raise RuntimeError("missing ETag")
                        uploaded_map[pn] = etag
                        parts.append({"PartNumber": part_number, "ETag": etag})
                        uploaded_bytes += int(need)
                        with self.pg.SessionLocal() as session:
                            session.execute(
                                update(ImportTaskItemModel)
                                .where(ImportTaskItemModel.id == item_id)
                                .values(
                                    uploaded_bytes=int(uploaded_bytes),
                                    parts_json={"parts": uploaded_map, "part_size_bytes": part_size_eff},
                                )
                            )
                            session.commit()
                        break
                    except Exception as e:
                        attempt += 1
                        if attempt > max(0, retry_limit):
                            try:
                                s3_client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=uid)
                            except Exception:
                                pass
                            return False, None, int(uploaded_bytes), "", f"upload part failed: {e}"
                        _retry_sleep(attempt)

        try:
            s3_client.complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=uid,
                MultipartUpload={"Parts": parts},
            )
        except Exception as e:
            try:
                s3_client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=uid)
            except Exception:
                pass
            return False, None, int(uploaded_bytes), "", f"complete upload failed: {e}"

        sha256 = hasher.hexdigest()

        try:
            with self.pg.SessionLocal() as session:
                session.merge(
                    DatasetCatalogModel(
                        dataset_name=(dataset_name or "").strip() or ("local:" + (task_id or "")),
                        file_name=str(Path(rel_path).name),
                        s3_path=s3_uri,
                        file_size_bytes=int(size_bytes),
                        download_status="COMPLETED",
                        storage_protocol="s3",
                        meta={
                            "import_task_id": task_id,
                            "local_path": local_path,
                            "rel_path": rel_path,
                            "sha256": sha256,
                        },
                    )
                )
                session.commit()
        except Exception as e:
            try:
                s3_client.delete_object(Bucket=bucket, Key=key)
            except Exception:
                pass
            return False, None, int(uploaded_bytes), sha256, f"register catalog failed: {e}"

        return True, s3_uri, int(size_bytes), sha256, None


_MANAGER: Optional[ImportManager] = None
_MANAGER_LOCK = threading.Lock()


def get_import_manager() -> ImportManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = ImportManager()
        return _MANAGER
