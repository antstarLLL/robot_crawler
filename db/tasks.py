from __future__ import annotations

import hashlib
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from robot_crawler.core.database import SourceType, TaskStatus, infer_source_type_from_url
from robot_crawler.db.models import PgDownloadTaskModel


def stable_task_id(source_type: SourceType | str, target_url: str) -> str:
    st = source_type.value if isinstance(source_type, SourceType) else str(source_type)
    raw = f"{st}|{(target_url or '').strip()}"
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{st}:{h}"


def enqueue_from_catalog_rows(session: Session, rows: Sequence[Dict[str, Any]]) -> int:
    """
    从 catalog JSONL rows 入队到 PG download_tasks。
    """
    enqueued = 0
    for row in rows:
        entry_id = str(row.get("entry_id") or "")
        source_url = str(row.get("source_url") or "").strip()
        candidates = row.get("candidate_hosting_urls") or []
        if isinstance(candidates, str):
            # 兼容旧 CSV/JSON 序列化
            import json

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

        def prio(u: str) -> int:
            st = infer_source_type_from_url(u)
            order = {
                SourceType.HUGGINGFACE: 0,
                SourceType.GITHUB: 1,
                SourceType.GDRIVE: 2,
                SourceType.GCP_BUCKET: 3,
                SourceType.HTTP_STREAM: 4,
                SourceType.GENERIC: 5,
            }
            return order.get(st, 99)

        chosen = sorted(urls, key=prio)[0]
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
            PgDownloadTaskModel(
                task_id=tid,
                source_type=st.value,
                status=TaskStatus.PENDING.value,
                entry_id=entry_id,
                target_url=chosen,
                meta=meta,
            )
        )
        enqueued += 1
    return enqueued


def retry_failed_tasks(session: Session) -> int:
    r = session.execute(
        update(PgDownloadTaskModel)
        .where(PgDownloadTaskModel.status == TaskStatus.FAILED.value)
        .values(status=TaskStatus.PENDING.value)
    )
    session.commit()
    return int(r.rowcount or 0)


def tasks_to_report_rows(session: Session, *, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    q = select(PgDownloadTaskModel).order_by(PgDownloadTaskModel.updated_at.desc())
    if limit and limit > 0:
        q = q.limit(limit)
    rows = session.scalars(q).all()
    out: List[Dict[str, Any]] = []
    for t in rows:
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
                "meta": t.meta or {},
                "created_at": t.created_at.isoformat() if t.created_at else "",
                "updated_at": t.updated_at.isoformat() if t.updated_at else "",
            }
        )
    return out


def selection_from_file_text(lines: Iterable[str]) -> Set[str]:
    s: Set[str] = set()
    for line in lines:
        t = (line or "").strip()
        if not t or t.startswith("#"):
            continue
        s.add(t)
    return s

