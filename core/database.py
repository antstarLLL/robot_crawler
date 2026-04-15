from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from enum import Enum as PyEnum
from pathlib import Path
from typing import Any, Dict, List, Sequence

from sqlalchemy import BigInteger, DateTime, String, Text, create_engine, select, update
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SourceType(str, PyEnum):
    HUGGINGFACE = "HUGGINGFACE"
    GITHUB = "GITHUB"
    GCP_BUCKET = "GCP_BUCKET"
    GDRIVE = "GDRIVE"
    HTTP_STREAM = "HTTP_STREAM"
    GENERIC = "GENERIC"


class TaskStatus(str, PyEnum):
    PENDING = "PENDING"
    DOWNLOADING = "DOWNLOADING"
    INGESTING = "INGESTING"
    INGESTED = "INGESTED"
    INGEST_FAILED = "INGEST_FAILED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"


class Base(DeclarativeBase):
    pass


class DownloadTaskModel(Base):
    """
    与开发文档 3.2 对齐；task_id 为稳定业务主键。
    """

    __tablename__ = "download_tasks"

    task_id: Mapped[str] = mapped_column(String(768), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True, default=TaskStatus.PENDING.value)
    entry_id: Mapped[str] = mapped_column(String(64), default="")
    target_url: Mapped[str] = mapped_column(Text, default="")
    local_path: Mapped[str] = mapped_column(Text, default="")
    total_size: Mapped[int] = mapped_column(BigInteger, default=0)
    downloaded_size: Mapped[int] = mapped_column(BigInteger, default=0)
    retry_count: Mapped[int] = mapped_column(BigInteger, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    meta_json: Mapped[str] = mapped_column(Text, default="{}")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)


def stable_task_id(source_type: SourceType | str, target_url: str) -> str:
    st = source_type.value if isinstance(source_type, SourceType) else str(source_type)
    raw = f"{st}|{(target_url or '').strip()}"
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{st}:{h}"


def get_engine(db_path: Path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return create_engine(f"sqlite:///{db_path}", echo=False, future=True)


def get_session_factory(engine):
    return sessionmaker(engine, expire_on_commit=False, class_=Session)


def init_db(engine) -> None:
    Base.metadata.create_all(engine)


def migrate_legacy_download_tasks_if_needed(db_path: Path, engine) -> int:
    """
    若存在旧表（integer task_id + source + repo_or_url），迁移至新 ORM 表结构。
    返回迁移行数。
    """
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='download_tasks'")
        if not cur.fetchone():
            return 0
        info = conn.execute("PRAGMA table_info(download_tasks)").fetchall()
        col_names = {row[1] for row in info}
        if "target_url" in col_names and "repo_or_url" not in col_names:
            return 0
        if "repo_or_url" not in col_names:
            return 0
        rows = conn.execute("SELECT * FROM download_tasks").fetchall()
        if not rows:
            conn.execute("DROP TABLE download_tasks")
            conn.commit()
            init_db(engine)
            return 0
        conn.execute("ALTER TABLE download_tasks RENAME TO download_tasks_legacy")
        conn.commit()
    finally:
        conn.close()

    init_db(engine)
    SessionLocal = get_session_factory(engine)
    legacy_conn = sqlite3.connect(db_path)
    try:
        legacy_conn.row_factory = sqlite3.Row
        lrows = legacy_conn.execute("SELECT * FROM download_tasks_legacy").fetchall()
        src_to_type = {
            "huggingface": SourceType.HUGGINGFACE,
            "github": SourceType.GITHUB,
            "generic": SourceType.GENERIC,
        }
        status_map = {
            "pending": TaskStatus.PENDING.value,
            "downloading": TaskStatus.DOWNLOADING.value,
            "completed": TaskStatus.COMPLETED.value,
            "failed": TaskStatus.FAILED.value,
            "skipped": TaskStatus.SKIPPED.value,
        }
        migrated = 0
        with SessionLocal() as session:
            for r in lrows:
                d = dict(r)
                source = (d.get("source") or "generic").lower()
                st = src_to_type.get(source, SourceType.GENERIC)
                url = (d.get("repo_or_url") or "").strip()
                tid = stable_task_id(st, url)
                old_status = (d.get("status") or "pending").lower()
                status = status_map.get(old_status, TaskStatus.PENDING.value)
                meta = {}
                try:
                    meta = json.loads(d.get("meta_json") or "{}")
                except Exception:
                    pass
                meta["legacy_sqlite_id"] = d.get("task_id")
                row = DownloadTaskModel(
                    task_id=tid,
                    source_type=st.value,
                    status=status,
                    entry_id=d.get("entry_id") or "",
                    target_url=url,
                    local_path=d.get("local_path") or "",
                    total_size=0,
                    downloaded_size=int(d.get("bytes_downloaded") or 0),
                    retry_count=int(d.get("attempt_count") or 0),
                    last_error=d.get("last_error") or "",
                    meta_json=json.dumps(meta, ensure_ascii=False),
                    created_at=_parse_iso(d.get("created_at")),
                    updated_at=_parse_iso(d.get("updated_at")),
                )
                session.merge(row)
                migrated += 1
            session.commit()
    finally:
        legacy_conn.close()

    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE IF EXISTS download_tasks_legacy")
        conn.commit()
    finally:
        conn.close()
    return migrated


def _parse_iso(s: Any) -> datetime:
    if s is None:
        return _utc_now()
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    try:
        text = str(s).strip()
        if not text:
            return _utc_now()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text)
    except Exception:
        return _utc_now()


def infer_source_type_from_url(url: str) -> SourceType:
    u = (url or "").lower()
    if "huggingface.co" in u:
        return SourceType.HUGGINGFACE
    if "github.com" in u or "githubusercontent.com" in u:
        return SourceType.GITHUB
    if "drive.google.com" in u or "docs.google.com" in u:
        return SourceType.GDRIVE
    if u.startswith("gs://"):
        return SourceType.GCP_BUCKET
    if u.startswith("http://") or u.startswith("https://"):
        return SourceType.HTTP_STREAM
    return SourceType.GENERIC


def enqueue_from_catalog_rows(session: Session, rows: Sequence[Dict[str, Any]]) -> int:
    enqueued = 0
    for row in rows:
        entry_id = str(row.get("entry_id") or "")
        source_url = str(row.get("source_url") or "").strip()
        candidates = row.get("candidate_hosting_urls") or []
        if isinstance(candidates, str):
            try:
                candidates = json.loads(candidates)
            except Exception:
                candidates = []
        urls: List[str] = []
        for u in list(candidates) + ([source_url] if source_url else []):
            s = str(u or "").strip()
            if s and s.startswith("http") and s not in urls:
                urls.append(s)
        if not urls:
            continue

        def _prio(u: str) -> int:
            st = infer_source_type_from_url(u)
            if st == SourceType.HUGGINGFACE:
                return 0
            if st == SourceType.GITHUB:
                return 1
            if st == SourceType.GDRIVE:
                return 2
            if st == SourceType.GCP_BUCKET:
                return 3
            if st == SourceType.HTTP_STREAM:
                return 4
            return 5

        preferred = sorted(urls, key=_prio)
        chosen = preferred[0]
        st = infer_source_type_from_url(chosen)
        tid = stable_task_id(st, chosen)
        meta = {
            "target_name": row.get("target_name", ""),
            "page_title": row.get("page_title", ""),
            "source_url": source_url,
            "candidate_hosting_urls": urls,
            "extra_metadata": row.get("extra_metadata") or {},
        }
        session.merge(
            DownloadTaskModel(
                task_id=tid,
                source_type=st.value,
                status=TaskStatus.PENDING.value,
                entry_id=entry_id,
                target_url=chosen,
                meta_json=json.dumps(meta, ensure_ascii=False),
            )
        )
        enqueued += 1
    return enqueued


def tasks_to_report_rows(session: Session) -> List[Dict[str, Any]]:
    rows = session.scalars(select(DownloadTaskModel).order_by(DownloadTaskModel.updated_at.desc())).all()
    out: List[Dict[str, Any]] = []
    for t in rows:
        try:
            meta = json.loads(t.meta_json or "{}")
        except Exception:
            meta = {}
        out.append(
            {
                "task_id": t.task_id,
                "source_type": t.source_type,
                "status": t.status,
                "entry_id": t.entry_id,
                "target_url": t.target_url,
                "local_path": t.local_path,
                "total_size": t.total_size,
                "downloaded_size": t.downloaded_size,
                "retry_count": t.retry_count,
                "last_error": t.last_error,
                "meta": meta,
                "created_at": t.created_at.isoformat() if t.created_at else "",
                "updated_at": t.updated_at.isoformat() if t.updated_at else "",
            }
        )
    return out


def retry_failed_tasks(session: Session) -> int:
    r = session.execute(
        update(DownloadTaskModel)
        .where(DownloadTaskModel.status == TaskStatus.FAILED.value)
        .values(status=TaskStatus.PENDING.value, updated_at=_utc_now())
    )
    session.commit()
    return int(r.rowcount or 0)


def get_engine_and_session(db_path: Path):
    engine = get_engine(db_path)
    migrate_legacy_download_tasks_if_needed(db_path, engine)
    init_db(engine)
    return engine, get_session_factory(engine)
