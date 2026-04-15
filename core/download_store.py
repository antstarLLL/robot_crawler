from __future__ import annotations

"""
已弃用：请使用 `core/database.py`（SQLAlchemy ORM）与自动迁移。
保留此文件仅为向后兼容或手动查阅旧 sqlite3 写入逻辑。
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence
from urllib.parse import urlparse


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower()
    except Exception:
        return ""


def infer_source_from_url(url: str) -> str:
    h = _host(url)
    if "huggingface.co" in h:
        return "huggingface"
    if "github.com" in h or "githubusercontent.com" in h or "githubassets.com" in h:
        return "github"
    return "generic"


@dataclass
class DownloadTask:
    task_id: int
    entry_id: str
    source: str
    repo_or_url: str
    status: str
    attempt_count: int
    last_error: str
    local_path: str
    bytes_downloaded: int
    meta_json: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "DownloadTask":
        return cls(
            task_id=row["task_id"],
            entry_id=row["entry_id"] or "",
            source=row["source"] or "",
            repo_or_url=row["repo_or_url"] or "",
            status=row["status"] or "pending",
            attempt_count=int(row["attempt_count"] or 0),
            last_error=row["last_error"] or "",
            local_path=row["local_path"] or "",
            bytes_downloaded=int(row["bytes_downloaded"] or 0),
            meta_json=row["meta_json"] or "{}",
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


class DownloadStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS download_tasks (
                    task_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    repo_or_url TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    local_path TEXT NOT NULL DEFAULT '',
                    bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(source, repo_or_url)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_download_tasks_status ON download_tasks(status)")

    def upsert_task(
        self,
        *,
        entry_id: str,
        source: str,
        repo_or_url: str,
        meta: Optional[Dict[str, Any]] = None,
    ) -> int:
        now = _utc_now()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO download_tasks(
                    entry_id, source, repo_or_url, status, attempt_count,
                    last_error, local_path, bytes_downloaded, meta_json, created_at, updated_at
                )
                VALUES (?, ?, ?, 'pending', 0, '', '', 0, ?, ?, ?)
                ON CONFLICT(source, repo_or_url)
                DO UPDATE SET
                    entry_id=excluded.entry_id,
                    meta_json=excluded.meta_json,
                    updated_at=excluded.updated_at
                """,
                (entry_id, source, repo_or_url, meta_json, now, now),
            )
            row = conn.execute(
                "SELECT task_id FROM download_tasks WHERE source = ? AND repo_or_url = ?",
                (source, repo_or_url),
            ).fetchone()
            return int(row["task_id"])

    def enqueue_from_catalog_rows(self, rows: Sequence[Dict[str, Any]]) -> int:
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

            preferred = sorted(urls, key=lambda u: (0 if infer_source_from_url(u) != "generic" else 1))
            chosen = preferred[0]
            source = infer_source_from_url(chosen)
            meta = {
                "target_name": row.get("target_name", ""),
                "page_title": row.get("page_title", ""),
                "source_url": source_url,
                "candidate_hosting_urls": urls,
            }
            self.upsert_task(entry_id=entry_id, source=source, repo_or_url=chosen, meta=meta)
            enqueued += 1
        return enqueued

    def list_tasks(self, statuses: Optional[Iterable[str]] = None, limit: Optional[int] = None) -> List[DownloadTask]:
        sql = "SELECT * FROM download_tasks"
        params: List[Any] = []
        if statuses:
            ss = list(statuses)
            placeholders = ",".join(["?"] * len(ss))
            sql += f" WHERE status IN ({placeholders})"
            params.extend(ss)
        sql += " ORDER BY updated_at ASC"
        if limit and limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [DownloadTask.from_row(r) for r in rows]

    def set_status(
        self,
        task_id: int,
        status: str,
        *,
        last_error: Optional[str] = None,
        local_path: Optional[str] = None,
        bytes_downloaded: Optional[int] = None,
        increment_attempt: bool = False,
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            task = conn.execute("SELECT * FROM download_tasks WHERE task_id=?", (task_id,)).fetchone()
            if not task:
                return
            attempt = int(task["attempt_count"] or 0) + (1 if increment_attempt else 0)
            err = (last_error if last_error is not None else (task["last_error"] or ""))[:4000]
            path = local_path if local_path is not None else (task["local_path"] or "")
            b = int(bytes_downloaded if bytes_downloaded is not None else (task["bytes_downloaded"] or 0))
            conn.execute(
                """
                UPDATE download_tasks
                SET status=?, attempt_count=?, last_error=?, local_path=?, bytes_downloaded=?, updated_at=?
                WHERE task_id=?
                """,
                (status, attempt, err, path, b, now, task_id),
            )

    def retry_failed(self) -> int:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE download_tasks SET status='pending', updated_at=? WHERE status='failed'",
                (now,),
            )
            return int(cur.rowcount)

    def count_by_status(self) -> Dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS c FROM download_tasks GROUP BY status ORDER BY status"
            ).fetchall()
        return {str(r["status"]): int(r["c"]) for r in rows}

    def all_task_dicts(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM download_tasks ORDER BY updated_at DESC").fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta_json") or "{}")
            except Exception:
                d["meta"] = {}
            out.append(d)
        return out
