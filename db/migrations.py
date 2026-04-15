from __future__ import annotations

from sqlalchemy import text

from robot_crawler.db.models import Base


def ensure_schema(engine) -> None:
    """
    轻量迁移：创建表 + 索引 + 兼容旧列（与 database/datalake_manager.py / dashboard.py 风格一致）。
    不引入 Alembic，保持可部署性。
    """
    Base.metadata.create_all(engine)

    # datasets_catalog: metadata JSONB 的 GIN 索引
    with engine.connect() as conn:
        conn.execute(
            text(
                """
                CREATE INDEX IF NOT EXISTS idx_datasets_catalog_metadata_gin
                ON datasets_catalog USING GIN (metadata);
                """
            )
        )
        # 旧环境兜底：storage_protocol 列
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name='datasets_catalog' AND column_name='storage_protocol'
                    ) THEN
                        ALTER TABLE datasets_catalog ADD COLUMN storage_protocol VARCHAR(20) DEFAULT 's3';
                    END IF;
                END$$;
                """
            )
        )
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.tables
                        WHERE table_name='import_tasks'
                    ) AND NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name='import_tasks' AND column_name='dataset_name'
                    ) THEN
                        ALTER TABLE import_tasks ADD COLUMN dataset_name VARCHAR(120) DEFAULT '';
                    END IF;
                END$$;
                """
            )
        )
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema=current_schema() AND table_name='users' AND column_name='email'
                        AND is_nullable='NO'
                    ) THEN
                        ALTER TABLE users ALTER COLUMN email DROP NOT NULL;
                    END IF;
                END$$;
                """
            )
        )
        conn.execute(text("UPDATE users SET email = NULL WHERE email = '' OR email IS NOT NULL AND length(email)=0;"))
        # ensure import_path_entries exists (for path favorites/history)
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS import_path_entries(
                    id BIGSERIAL PRIMARY KEY,
                    user_id VARCHAR(64) NOT NULL DEFAULT 'default',
                    kind VARCHAR(16) NOT NULL,
                    path TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                """
            )
        )
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema=current_schema() AND table_name='import_path_entries' AND column_name='user_id'
                    ) THEN
                        ALTER TABLE import_path_entries ADD COLUMN user_id VARCHAR(64) NOT NULL DEFAULT 'default';
                    END IF;
                END$$;
                """
            )
        )
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1
                        FROM information_schema.table_constraints
                        WHERE constraint_name='uq_import_path_kind_path'
                        AND table_name='import_path_entries'
                    ) THEN
                        ALTER TABLE import_path_entries DROP CONSTRAINT uq_import_path_kind_path;
                    END IF;
                END$$;
                """
            )
        )
        conn.execute(text("DROP INDEX IF EXISTS uq_import_path_kind_path;"))
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1
                        FROM pg_indexes
                        WHERE indexname = 'uq_import_path_user_kind_path'
                    ) THEN
                        CREATE UNIQUE INDEX uq_import_path_user_kind_path
                        ON import_path_entries(user_id, kind, path);
                    END IF;
                END$$;
                """
            )
        )
        conn.commit()
