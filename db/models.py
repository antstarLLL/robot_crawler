from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import BigInteger, DateTime, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class DatasetCatalogModel(Base):
    """
    对齐 database/datalake_manager.py 的 datasets_catalog（文件级资产登记）。
    """

    __tablename__ = "datasets_catalog"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    dataset_name: Mapped[str] = mapped_column(String(100), index=True)
    file_name: Mapped[str] = mapped_column(String(255))
    s3_path: Mapped[str] = mapped_column(String(500), unique=True, index=True)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    download_status: Mapped[str] = mapped_column(String(50), default="PENDING")
    # NOTE: 'metadata' is reserved on Declarative API; use 'meta' attribute but keep column name 'metadata'.
    meta: Mapped[Dict[str, Any]] = mapped_column("metadata", JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), default=_utc_now)
    storage_protocol: Mapped[str] = mapped_column(String(20), default="s3", index=True)


class DatasetRegistryModel(Base):
    """
    数据集级元信息（用于 Explorer/Consumption 过滤与展示）。
    - 不替代 datasets_catalog；两者是一对多（dataset -> files）
    """

    __tablename__ = "datasets_registry"

    dataset_name: Mapped[str] = mapped_column(String(120), primary_key=True)
    source_url: Mapped[str] = mapped_column(Text, default="")
    storage_protocol: Mapped[str] = mapped_column(String(20), default="s3", index=True)
    total_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    file_count: Mapped[int] = mapped_column(BigInteger, default=0)
    tags: Mapped[list] = mapped_column(JSONB, default=list)
    hf_downloads: Mapped[int] = mapped_column(BigInteger, default=0)
    hf_likes: Mapped[int] = mapped_column(BigInteger, default=0)
    schema_json: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)
    extra: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), default=_utc_now, onupdate=_utc_now)


class PgDownloadTaskModel(Base):
    """
    下载/入湖任务表（PG 作为唯一事实来源）。
    复用 core/database.py 的字段形状，便于平滑迁移 dispatcher/main/web_app。
    """

    __tablename__ = "download_tasks"

    task_id: Mapped[str] = mapped_column(String(768), primary_key=True)
    source_type: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True, default="PENDING")
    entry_id: Mapped[str] = mapped_column(String(64), default="")
    target_url: Mapped[str] = mapped_column(Text, default="")
    local_path: Mapped[str] = mapped_column(Text, default="")
    total_size: Mapped[int] = mapped_column(BigInteger, default=0)
    downloaded_size: Mapped[int] = mapped_column(BigInteger, default=0)
    retry_count: Mapped[int] = mapped_column(BigInteger, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)

    __table_args__ = (
        UniqueConstraint("source_type", "target_url", name="uq_download_tasks_source_url"),
    )


class ImportTaskModel(Base):
    __tablename__ = "import_tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(32), index=True, default="PENDING")
    source_type: Mapped[str] = mapped_column(String(32), default="local", index=True)
    source_spec: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)
    dataset_name: Mapped[str] = mapped_column(String(120), default="", index=True)
    storage_protocol: Mapped[str] = mapped_column(String(20), default="s3", index=True)
    bucket: Mapped[str] = mapped_column(String(128), default="")
    target_prefix: Mapped[str] = mapped_column(String(512), default="")

    total_items: Mapped[int] = mapped_column(BigInteger, default=0)
    total_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    completed_items: Mapped[int] = mapped_column(BigInteger, default=0)
    completed_bytes: Mapped[int] = mapped_column(BigInteger, default=0)

    concurrency: Mapped[int] = mapped_column(BigInteger, default=2)
    bytes_per_sec_limit: Mapped[int] = mapped_column(BigInteger, default=0)
    retry_limit: Mapped[int] = mapped_column(BigInteger, default=5)
    rollback_on_failure: Mapped[int] = mapped_column(BigInteger, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    meta: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)


class ImportTaskItemModel(Base):
    __tablename__ = "import_task_items"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), index=True, default="PENDING")

    local_path: Mapped[str] = mapped_column(Text, default="")
    rel_path: Mapped[str] = mapped_column(Text, default="")
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    sha256: Mapped[str] = mapped_column(String(64), default="")

    s3_uri: Mapped[str] = mapped_column(Text, default="")
    upload_id: Mapped[str] = mapped_column(Text, default="")
    uploaded_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    parts_json: Mapped[Dict[str, Any]] = mapped_column(JSONB, default=dict)

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    finished_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    last_error: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (
        UniqueConstraint("task_id", "local_path", name="uq_import_task_items_task_local"),
    )


class ImportTaskLogModel(Base):
    __tablename__ = "import_task_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(64), index=True)
    level: Mapped[str] = mapped_column(String(16), default="INFO")
    message: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


class ImportPathEntryModel(Base):
    __tablename__ = "import_path_entries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(64), index=True, default="default")
    kind: Mapped[str] = mapped_column(String(16), index=True, default="history")
    path: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)

    __table_args__ = (UniqueConstraint("user_id", "kind", "path", name="uq_import_path_user_kind_path"),)


class UserModel(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    email: Mapped[Optional[str]] = mapped_column(String(160), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    is_active: Mapped[int] = mapped_column(BigInteger, default=0, index=True)
    is_verified: Mapped[int] = mapped_column(BigInteger, default=0, index=True)
    failed_login_count: Mapped[int] = mapped_column(BigInteger, default=0)
    locked_until: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now, onupdate=_utc_now)


class EmailTokenModel(Base):
    __tablename__ = "email_tokens"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    token: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    purpose: Mapped[str] = mapped_column(String(20), index=True)  # verify, reset
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


class RefreshTokenModel(Base):
    __tablename__ = "refresh_tokens"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    jti: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


class LoginLogModel(Base):
    __tablename__ = "login_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    ip: Mapped[str] = mapped_column(String(64), default="")
    ua: Mapped[str] = mapped_column(Text, default="")
    success: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


class CaptchaModel(Base):
    __tablename__ = "auth_captcha"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    captcha_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    question: Mapped[str] = mapped_column(String(120))
    answer_hash: Mapped[str] = mapped_column(String(120))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


def decode_meta(v: Any) -> Dict[str, Any]:
    if v is None:
        return {}
    if isinstance(v, dict):
        return v
    if isinstance(v, str):
        try:
            return json.loads(v)
        except Exception:
            return {}
    return {}
