from __future__ import annotations

import functools
import mimetypes
import os
import shutil
from pathlib import Path
from typing import Any, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from starlette.concurrency import run_in_threadpool

from robot_crawler.db.engine import build_pg_dsn
from robot_crawler.web import catalog_queries as cq

_TEXT_SUFFIXES = frozenset({".json", ".csv", ".txt", ".md", ".yaml", ".yml", ".xml", ".log", ".tsv"})
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})
_PREVIEW_MAX_BYTES = 256 * 1024

app = FastAPI(title="Midplatform BFF", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)


@app.on_event("startup")
async def _bff_startup_banner() -> None:
    """便于对照终端：若此处 overview 数量为 0 或路径非本仓库，说明跑的不是预期代码。"""
    import logging

    log = logging.getLogger("uvicorn.error")
    paths = [getattr(r, "path", "") for r in app.routes if hasattr(r, "path")]
    n_ov = sum(1 for p in paths if p.startswith("/api/overview"))
    log.info("midplatform-bff: module_file=%s /api/overview* routes=%s", Path(__file__).resolve(), n_ov)


@functools.lru_cache(maxsize=1)
def get_engine():
    return create_engine(build_pg_dsn(), future=True, pool_pre_ping=True)


def _cephfs_root() -> Path:
    raw = (os.getenv("CEPHFS_ROOT") or "").strip() or "/home/ubuntu/cephfs"
    try:
        return Path(raw).expanduser().resolve()
    except Exception:
        return Path(raw).expanduser()


def _default_import_browser_cwd() -> str:
    cands: list[str] = []
    for c in (
        (os.getenv("IMPORT_BROWSER_DEFAULT") or "").strip(),
        "/home/ubuntu/cephfs/Robotdata",
        (os.getenv("CEPHFS_ROOT") or "").strip(),
        str(Path.home()),
    ):
        if c and c not in cands:
            cands.append(c)
    for raw in cands:
        p = Path(raw).expanduser()
        if p.is_dir():
            try:
                return str(p.resolve())
            except Exception:
                return str(p)
    return str(Path.home().expanduser())


def _path_from_cephfs_uri(uri: str) -> Path:
    from urllib.parse import unquote

    u = (uri or "").strip()
    if not u.startswith("cephfs://"):
        raise ValueError("expect cephfs:// URI")
    abs_part = u[len("cephfs://") :]
    abs_part = unquote(abs_part)
    if not abs_part.startswith("/"):
        abs_part = "/" + abs_part
    return Path(abs_part)


def _is_under_root(p: Path, root: Path) -> bool:
    try:
        pr = p.expanduser().resolve()
        rr = root.expanduser().resolve()
    except Exception:
        pr, rr = p.expanduser(), root.expanduser()
    rp = str(rr).rstrip("/") + "/"
    ps = str(pr)
    return ps == str(rr).rstrip("/") or ps.startswith(rp)


def _format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit, div in (("KiB", 1024), ("MiB", 1024**2), ("GiB", 1024**3), ("TiB", 1024**4)):
        if n < div * 1024:
            return f"{n / div:.2f} {unit}"
    return f"{n / 1024**4:.2f} PiB"


def _resolve_catalog_row(asset_id: int) -> dict[str, Any]:
    eng = get_engine()
    with eng.connect() as conn:
        row = conn.execute(
            text(
                """
                SELECT id, dataset_name, file_name, s3_path, file_size_bytes,
                       COALESCE(storage_protocol, 's3') AS storage_protocol
                FROM datasets_catalog
                WHERE id = :id
                """
            ),
            {"id": asset_id},
        ).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="asset not found")
    return dict(row)


def _preview_worker(asset_id: int) -> Response:
    row = _resolve_catalog_row(asset_id)
    proto = str(row.get("storage_protocol") or "").lower()
    s3_path = str(row.get("s3_path") or "")
    if proto != "cephfs":
        raise HTTPException(
            status_code=415,
            detail="preview in P0 only for storage_protocol=cephfs rows",
        )
    try:
        pth = _path_from_cephfs_uri(s3_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    root = _cephfs_root()
    if not _is_under_root(pth, root):
        raise HTTPException(status_code=400, detail="path outside CEPHFS_ROOT")
    if not pth.is_file():
        raise HTTPException(status_code=404, detail="file not found on mount")

    suffix = pth.suffix.lower()
    if suffix in _IMAGE_SUFFIXES:
        mime = mimetypes.guess_type(pth.name)[0] or "application/octet-stream"
        data = pth.read_bytes()[:_PREVIEW_MAX_BYTES]
        return Response(content=data, media_type=mime)

    if suffix in _TEXT_SUFFIXES:
        st_size = pth.stat().st_size
        raw = pth.read_bytes()[:_PREVIEW_MAX_BYTES]
        try:
            txt = raw.decode("utf-8")
            enc = "utf-8"
        except UnicodeDecodeError:
            txt = raw.decode("latin-1", errors="replace")
            enc = "latin-1"
        return JSONResponse(
            {
                "kind": "text",
                "encoding": enc,
                "truncated": st_size > len(raw),
                "preview": txt,
                "file_name": row.get("file_name"),
                "dataset_name": row.get("dataset_name"),
            }
        )

    raise HTTPException(
        status_code=415,
        detail=f"preview not supported for suffix {suffix!r}",
    )


def _cephfs_download_worker(asset_id: int) -> FileResponse:
    """按 catalog 行从本机 CephFS 挂载点流式下载；勿把外链指向 RGW/MinIO（/download 会被当成 bucket）。"""
    row = _resolve_catalog_row(asset_id)
    proto = str(row.get("storage_protocol") or "").lower()
    s3_path = str(row.get("s3_path") or "")
    if proto != "cephfs":
        raise HTTPException(status_code=415, detail="download only for storage_protocol=cephfs")
    try:
        pth = _path_from_cephfs_uri(s3_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    root = _cephfs_root()
    if not _is_under_root(pth, root):
        raise HTTPException(status_code=400, detail="path outside CEPHFS_ROOT")
    if not pth.is_file():
        raise HTTPException(status_code=404, detail="file not found on mount")
    fname = str(row.get("file_name") or pth.name)
    return FileResponse(
        path=str(pth),
        filename=fname,
        media_type="application/octet-stream",
    )


def _cephfs_disk_worker() -> dict[str, Any]:
    ceph_root = (os.getenv("CEPHFS_ROOT") or "").strip() or _default_import_browser_cwd()
    raw = ceph_root.strip()
    if not raw:
        return {"ok": False, "error": "empty path"}
    p = Path(raw).expanduser()
    try:
        rp = p.resolve()
    except Exception:
        rp = p
    if not rp.exists() or not rp.is_dir():
        return {"ok": False, "error": "not a directory", "path": str(rp)}
    try:
        du = shutil.disk_usage(str(rp))
    except OSError as e:
        return {"ok": False, "error": str(e), "path": str(rp)}
    total, used, free = int(du.total), int(du.used), int(du.free)
    pct = float(used) / float(total) if total else 0.0
    return {
        "ok": True,
        "path": str(rp),
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": free,
        "used_ratio": round(pct, 6),
        "total_human": _format_bytes(total),
        "used_human": _format_bytes(used),
        "free_human": _format_bytes(free),
    }


def _scan_cephfs_worker(root: str, prefix: str, override: str) -> Any:
    from robot_crawler.database.cephfs_scanner import scan_cephfs_and_register

    return scan_cephfs_and_register(
        cephfs_root=root,
        prefix=prefix,
        dataset_name_override=override,
        extra_meta={"note": "bff ingestion"},
    )


def _reconcile_worker(root: str) -> Any:
    from robot_crawler.database.cephfs_scanner import reconcile_cephfs_catalog_deleted

    return reconcile_cephfs_catalog_deleted(cephfs_root=root)


def _rgw_head_worker(bucket: str) -> dict[str, Any]:
    from robot_crawler.database.datalake_manager import connect_rgw_from_env, head_bucket_status

    client, endpoint = connect_rgw_from_env()
    bkt = (bucket or os.getenv("CEPH_BUCKET") or "robotics-datasets").strip()
    ok, err = head_bucket_status(client, bkt)
    return {"ok": bool(ok), "endpoint": endpoint, "bucket": bkt, "error": err}


def _rgw_scan_worker(bucket: str, prefix: str, max_objects: int) -> Any:
    from robot_crawler.database.datalake_manager import connect_rgw_from_env, scan_bucket_usage

    client, _endpoint = connect_rgw_from_env()
    bkt = (bucket or os.getenv("CEPH_BUCKET") or "robotics-datasets").strip()
    max_obj = None if max_objects == 0 else int(max_objects)
    return scan_bucket_usage(client, bkt, prefix=prefix.strip(), max_objects=max_obj)


def _presign_worker(asset_id: int, ttl_sec: int) -> dict[str, Any]:
    from robot_crawler.database.datalake_manager import connect_rgw_from_env, parse_s3_uri, presigned_get_object_url

    row = _resolve_catalog_row(asset_id)
    proto = str(row.get("storage_protocol") or "s3").lower()
    s3_path = str(row.get("s3_path") or "")
    if proto != "s3":
        raise HTTPException(status_code=415, detail="presign only for storage_protocol=s3")
    try:
        bkt, obj_key = parse_s3_uri(s3_path)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    client, used_ep = connect_rgw_from_env()
    url = presigned_get_object_url(client, bkt, obj_key, expires_in=int(ttl_sec))
    return {
        "url": url,
        "endpoint": used_ep,
        "ttl_sec": int(ttl_sec),
        "bucket": bkt,
        "key": obj_key,
        "file_name": row.get("file_name"),
    }


# --- Pydantic ---


class CatalogSearchRequest(BaseModel):
    q: str = ""
    dataset: str = ""
    protocol: str = ""
    status: str = ""
    file_kw: str = ""
    min_bytes: int = 0
    max_bytes: int = 0
    path_prefix: str = ""
    path_anchor_ds: Optional[str] = None
    path_parts: List[str] = Field(default_factory=list)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=500)


class PresignRequest(BaseModel):
    ttl_sec: int = Field(default=3600, ge=60, le=86400)


class CephfsScanRequest(BaseModel):
    cephfs_root: str
    prefix: str = ""
    dataset_name_override: str = ""


class ReconcileRequest(BaseModel):
    cephfs_root: str = ""


class BucketScanRequest(BaseModel):
    bucket: str = ""
    prefix: str = ""
    max_objects: int = Field(default=20000, ge=0)


# --- Routes ---


@app.get("/api/health")
def health() -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True, "service": "midplatform-bff"}
    if (os.getenv("MIDPLATFORM_BFF_DEBUG") or "").strip().lower() in ("1", "true", "yes", "on"):
        out["bff_module_file"] = str(Path(__file__).resolve())
        out["overview_route_count"] = sum(
            1 for r in app.routes if getattr(r, "path", "").startswith("/api/overview")
        )
    return out


@app.get("/api/config/public")
def public_config() -> dict[str, Any]:
    return {
        "cephfs_download_base_url": (os.getenv("CEPHFS_DOWNLOAD_BASE_URL") or "").strip(),
        "ceph_bucket": (os.getenv("CEPH_BUCKET") or "robotics-datasets").strip(),
        "import_server_public_url": (
            os.getenv("IMPORT_SERVER_PUBLIC_URL") or os.getenv("IMPORT_SERVER_BASE_URL") or ""
        ).strip(),
        "import_browser_default": (os.getenv("IMPORT_BROWSER_DEFAULT") or "").strip()
        or "/home/ubuntu/cephfs/Robotdata",
    }


@app.get("/api/overview/summary")
def overview_summary() -> dict[str, Any]:
    eng = get_engine()
    row = cq.load_summary(eng)
    return {
        "file_count": int(row.get("file_count") or 0),
        "dataset_count": int(row.get("dataset_count") or 0),
        "total_bytes": int(row.get("total_bytes") or 0),
        "total_gb": round(float(row.get("total_bytes") or 0) / (1024**3), 6),
    }


@app.get("/api/overview/datasets")
def overview_datasets() -> dict[str, Any]:
    eng = get_engine()
    rows = cq.load_dataset_overview_rows(eng)
    for r in rows:
        r["file_count"] = int(r.get("file_count") or 0)
        tb = int(r.get("total_size_bytes") or 0)
        r["total_size_bytes"] = tb
        r["total_size_gb"] = round(float(tb) / (1024**3), 6)
    return {"items": rows}


@app.get("/api/overview/cephfs-disk")
async def overview_cephfs_disk() -> dict[str, Any]:
    return await run_in_threadpool(_cephfs_disk_worker)


@app.get("/api/catalog/dataset-names")
def catalog_dataset_names() -> dict[str, Any]:
    eng = get_engine()
    return {"names": cq.list_distinct_datasets(eng)}


@app.get("/api/catalog/path-segments")
def catalog_path_segments(
    level: int,
    parents: str = "",
    path_anchor_ds: Optional[str] = None,
) -> dict[str, Any]:
    if level < 1 or level > 6:
        raise HTTPException(status_code=400, detail="level must be 1..6")
    plist = [p for p in (parents or "").split(",") if p.strip()] if parents else []
    eng = get_engine()
    anchor = (path_anchor_ds or "").strip() or None
    segs = cq.fetch_path_segment_choices(eng, level=level, parents=plist, dataset_anchor=anchor)
    return {"segments": segs}


@app.post("/api/catalog/search")
def catalog_search(req: CatalogSearchRequest) -> dict[str, Any]:
    eng = get_engine()
    ps = cq.CatalogSearchParams(
        q=req.q,
        dataset=req.dataset,
        protocol=req.protocol,
        status=req.status,
        file_kw=req.file_kw,
        min_bytes=req.min_bytes,
        max_bytes=req.max_bytes,
        path_prefix=req.path_prefix,
        path_anchor_ds=(req.path_anchor_ds or "").strip() or None,
        path_parts=tuple(req.path_parts or ()),
    )
    total = cq.count_catalog_search(eng, ps)
    off = (req.page - 1) * req.page_size
    items = cq.search_catalog_page(eng, ps, limit=req.page_size, offset=off)
    return {"total": total, "page": req.page, "page_size": req.page_size, "items": items}


@app.post("/api/assets/{asset_id}/presign")
async def presign_asset(asset_id: int, body: PresignRequest) -> dict[str, Any]:
    return await run_in_threadpool(_presign_worker, asset_id, body.ttl_sec)


@app.get("/api/assets/{asset_id}/cephfs-download")
async def cephfs_asset_download(asset_id: int) -> FileResponse:
    """与 presign 同前缀，便于反代与白名单；逻辑同 `/api/catalog/assets/{id}/download`。"""
    return await run_in_threadpool(_cephfs_download_worker, asset_id)


@app.get("/api/catalog/assets/{asset_id}/preview")
async def preview_asset(asset_id: int) -> Response:
    return await run_in_threadpool(_preview_worker, asset_id)


@app.get("/api/catalog/assets/{asset_id}/download")
async def catalog_asset_download(asset_id: int) -> FileResponse:
    return await run_in_threadpool(_cephfs_download_worker, asset_id)


@app.post("/api/ingest/cephfs-scan")
async def ingest_cephfs_scan(req: CephfsScanRequest) -> Any:
    root = (req.cephfs_root or "").strip()
    if not root:
        raise HTTPException(status_code=400, detail="cephfs_root required")
    return await run_in_threadpool(_scan_cephfs_worker, root, req.prefix or "", req.dataset_name_override or "")


@app.post("/api/ingest/reconcile-cephfs")
async def ingest_reconcile(req: ReconcileRequest) -> Any:
    root = (req.cephfs_root or "").strip() or (os.getenv("DASHBOARD_RECONCILE_ROOT") or "").strip() or _default_import_browser_cwd()
    return await run_in_threadpool(_reconcile_worker, root)


@app.get("/api/storage/rgw/head")
async def storage_rgw_head(bucket: str = "") -> dict[str, Any]:
    return await run_in_threadpool(_rgw_head_worker, bucket)


@app.post("/api/storage/rgw/bucket-scan")
async def storage_bucket_scan(req: BucketScanRequest) -> Any:
    return await run_in_threadpool(_rgw_scan_worker, req.bucket, req.prefix, req.max_objects)


@app.get("/api/storage/rgw/ping")
async def storage_rgw_ping() -> dict[str, Any]:
    def _ping() -> dict[str, Any]:
        try:
            from robot_crawler.database.datalake_manager import connect_rgw_from_env

            _c, ep = connect_rgw_from_env()
            return {"ok": True, "endpoint": ep}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    return await run_in_threadpool(_ping)
