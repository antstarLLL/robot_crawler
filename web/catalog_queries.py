"""
从 Streamlit dashboard 抽离的 PG 查询与 SQL 片段（无 Streamlit / 无 pandas 强依赖）。
供 BFF 与测试复用。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Engine


def ensure_storage_protocol_column(engine: Engine) -> None:
    with engine.connect() as conn:
        conn.execute(
            text(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1
                        FROM information_schema.columns
                        WHERE table_name = 'datasets_catalog'
                          AND column_name = 'storage_protocol'
                    ) THEN
                        ALTER TABLE datasets_catalog
                        ADD COLUMN storage_protocol VARCHAR(20) DEFAULT 's3';
                    END IF;
                END$$;
                """
            )
        )
        conn.commit()


def rel_path_sql_for_hierarchy(dataset_anchor: Optional[str]) -> str:
    if not (dataset_anchor or "").strip():
        return "file_name"
    return (
        "CASE "
        "WHEN file_name LIKE 'hf_datasets/' || CAST(:_path_rel_anchor AS text) || '/%' "
        "THEN substring(file_name FROM (length('hf_datasets/' || CAST(:_path_rel_anchor AS text) || '/') + 1)::int) "
        "WHEN file_name = 'hf_datasets/' || CAST(:_path_rel_anchor AS text) THEN '' "
        "ELSE file_name END"
    )


def fetch_path_segment_choices(
    engine: Engine,
    *,
    level: int,
    parents: Sequence[str],
    dataset_anchor: Optional[str],
) -> List[str]:
    ensure_storage_protocol_column(engine)
    rel = rel_path_sql_for_hierarchy(dataset_anchor)
    w = ["file_name IS NOT NULL", "trim(file_name) <> ''"]
    params: Dict[str, Any] = {}
    if dataset_anchor:
        w.append("dataset_name = :_pdn")
        params["_pdn"] = dataset_anchor
        params["_path_rel_anchor"] = dataset_anchor.strip()
    for j, p in enumerate(parents, start=1):
        w.append(f"split_part(({rel}), '/', {j}) = :_pp{j}")
        params[f"_pp{j}"] = p
    w.append(f"NULLIF(trim(split_part(({rel}), '/', {level})), '') IS NOT NULL")
    sql = text(
        f"""
        SELECT DISTINCT trim(split_part(({rel}), '/', {level})) AS seg
        FROM datasets_catalog
        WHERE {" AND ".join(w)}
        ORDER BY 1
        LIMIT 800;
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    return [str(r[0]) for r in rows if r and r[0] is not None and str(r[0]).strip()]


def load_summary(engine: Engine) -> Dict[str, Any]:
    ensure_storage_protocol_column(engine)
    with engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    """
                    SELECT
                        COUNT(*) AS file_count,
                        COALESCE(SUM(file_size_bytes), 0) AS total_bytes,
                        COUNT(DISTINCT dataset_name) AS dataset_count
                    FROM datasets_catalog;
                    """
                )
            )
            .mappings()
            .first()
        )
    return dict(row or {})


def load_dataset_overview_rows(engine: Engine) -> List[Dict[str, Any]]:
    ensure_storage_protocol_column(engine)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT
                    dataset_name,
                    COUNT(*) AS file_count,
                    COALESCE(SUM(file_size_bytes), 0) AS total_size_bytes
                FROM datasets_catalog
                WHERE dataset_name IS NOT NULL AND dataset_name <> ''
                GROUP BY dataset_name
                ORDER BY total_size_bytes DESC;
                """
            )
        ).mappings().all()
    return [dict(r) for r in rows]


def list_distinct_datasets(engine: Engine) -> List[str]:
    ensure_storage_protocol_column(engine)
    with engine.connect() as conn:
        ds_rows = conn.execute(
            text(
                """
                SELECT DISTINCT dataset_name
                FROM datasets_catalog
                WHERE dataset_name IS NOT NULL AND dataset_name <> ''
                ORDER BY dataset_name ASC;
                """
            )
        ).fetchall()
    out = [str(r[0]) for r in ds_rows if r and r[0] is not None]
    return list(dict.fromkeys(out))


@dataclass
class CatalogSearchParams:
    q: str = ""
    dataset: str = ""
    protocol: str = ""
    status: str = ""
    file_kw: str = ""
    min_bytes: int = 0
    max_bytes: int = 0
    path_prefix: str = ""
    path_anchor_ds: Optional[str] = None
    path_parts: Tuple[str, ...] = ()


def _build_catalog_where(params_in: CatalogSearchParams) -> Tuple[str, Dict[str, Any]]:
    where: List[str] = []
    params: Dict[str, Any] = {}
    anchor = (params_in.path_anchor_ds or "").strip() or None
    if anchor:
        where.append("dataset_name = :path_anchor_ds")
        params["path_anchor_ds"] = anchor
    _prel = rel_path_sql_for_hierarchy(anchor)
    if anchor:
        params["_path_rel_anchor"] = anchor
    for idx, seg in enumerate(params_in.path_parts, start=1):
        if not seg:
            continue
        where.append(f"split_part(({_prel}), '/', {idx}) = :pathpart{idx}")
        params[f"pathpart{idx}"] = seg
    ds = (params_in.dataset or "").strip()
    if ds and ds != "全部":
        where.append("dataset_name = :dataset")
        params["dataset"] = ds
    proto = (params_in.protocol or "").strip()
    if proto and proto != "全部":
        where.append("COALESCE(storage_protocol,'s3') = :protocol")
        params["protocol"] = proto
    st = (params_in.status or "").strip()
    if st and st != "全部":
        where.append("download_status = :status")
        params["status"] = st
    q = (params_in.q or "").strip()
    if q:
        where.append("(file_name ILIKE :q OR s3_path ILIKE :q OR CAST(metadata AS TEXT) ILIKE :q)")
        params["q"] = f"%{q}%"
    fk = (params_in.file_kw or "").strip()
    if fk:
        where.append("file_name ILIKE :fk")
        params["fk"] = f"%{fk}%"
    if params_in.min_bytes and int(params_in.min_bytes) > 0:
        where.append("(file_size_bytes >= :min_bytes)")
        params["min_bytes"] = int(params_in.min_bytes)
    if params_in.max_bytes and int(params_in.max_bytes) > 0:
        where.append("(file_size_bytes <= :max_bytes)")
        params["max_bytes"] = int(params_in.max_bytes)
    ppfx = (params_in.path_prefix or "").strip()
    if ppfx:
        where.append("file_name LIKE :path_prefix_like")
        params["path_prefix_like"] = ppfx.rstrip("/") + "%"
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    return clause, params


def count_catalog_search(engine: Engine, p: CatalogSearchParams) -> int:
    ensure_storage_protocol_column(engine)
    clause, params = _build_catalog_where(p)
    sql = text(f"SELECT COUNT(*) AS c FROM datasets_catalog {clause}")
    with engine.connect() as conn:
        row = conn.execute(sql, params).scalar()
    return int(row or 0)


def search_catalog_page(
    engine: Engine,
    p: CatalogSearchParams,
    *,
    limit: int,
    offset: int,
) -> List[Dict[str, Any]]:
    ensure_storage_protocol_column(engine)
    clause, params = _build_catalog_where(p)
    lim = max(1, min(5000, int(limit)))
    off = max(0, int(offset))
    params["_lim"] = lim
    params["_off"] = off
    sql = text(
        f"""
        SELECT id, dataset_name, file_name, s3_path, file_size_bytes, download_status,
               COALESCE(storage_protocol,'s3') AS storage_protocol, metadata, created_at
        FROM datasets_catalog
        {clause}
        ORDER BY created_at DESC
        LIMIT :_lim OFFSET :_off;
        """
    )
    with engine.connect() as conn:
        rows = conn.execute(sql, params).mappings().all()
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        b = int(d.get("file_size_bytes") or 0)
        d["file_size_gb"] = round(float(b) / (1024**3), 6)
        if d.get("created_at") is not None and hasattr(d["created_at"], "isoformat"):
            d["created_at"] = d["created_at"].isoformat()
        d["metadata"] = d.get("metadata")
        out.append(d)
    return out

