from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker


def _env(name: str, default: str = "") -> str:
    v = os.getenv(name, default)
    return v.strip() if isinstance(v, str) else default


def _pick(v: Any) -> str:
    return (str(v).strip() if v is not None else "").strip()


def build_pg_dsn(cfg: Optional[Any] = None) -> str:
    """
    PostgreSQL DSN 优先级：
    1) 环境变量 PG_DSN
    2) cfg.pg_*（若提供）
    3) 环境变量 PG_USER/PG_PASSWORD/PG_HOST/PG_PORT/PG_DB
    """
    dsn = _env("PG_DSN", "")
    if dsn:
        return dsn

    user = _pick(getattr(cfg, "pg_user", "")) if cfg else ""
    password = _pick(getattr(cfg, "pg_password", "")) if cfg else ""
    host = _pick(getattr(cfg, "pg_host", "")) if cfg else ""
    port = _pick(getattr(cfg, "pg_port", "")) if cfg else ""
    db = _pick(getattr(cfg, "pg_db", "")) if cfg else ""

    user = user or _env("PG_USER", "postgres")
    password = password or _env("PG_PASSWORD", "123")
    host = host or _env("PG_HOST", "127.0.0.1")
    port = port or _env("PG_PORT", "5433")
    db = db or _env("PG_DB", "datasets")

    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


@dataclass
class PgContext:
    engine: Engine
    SessionLocal: sessionmaker
    dsn: str


def get_pg_context(cfg: Optional[Any] = None) -> PgContext:
    dsn = build_pg_dsn(cfg)
    engine = create_engine(dsn, future=True, pool_pre_ping=True)
    SessionLocal = sessionmaker(engine, expire_on_commit=False, class_=Session)
    return PgContext(engine=engine, SessionLocal=SessionLocal, dsn=dsn)

