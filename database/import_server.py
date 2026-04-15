from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from robot_crawler.database.import_service import ImportConfig, get_import_manager


app = FastAPI(title="Local Import Server", version="0.1.0")
_CEPHFS_FIXED_ROOT = "/home/ubuntu/cephfs/Robotdata"
_UPLOAD_META_DIR = Path(_CEPHFS_FIXED_ROOT) / ".uploads"

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=False,
)


class CreateImportTaskRequest(BaseModel):
    dataset_name: str = Field(default="local_import")
    sources: List[str]
    storage_protocol: str = Field(default="auto")
    bucket: str = Field(default="")
    target_prefix: str = Field(default="")
    cephfs_root: str = Field(default="")
    concurrency: int = Field(default=2, ge=1, le=64)
    bytes_per_sec_limit: int = Field(default=0, ge=0)
    retry_limit: int = Field(default=5, ge=0, le=30)
    rollback_on_failure: bool = Field(default=False)
    part_size_bytes: int = Field(default=64 * 1024 * 1024, ge=5 * 1024 * 1024)
    follow_symlinks: bool = Field(default=False)


class ValidatePathRequest(BaseModel):
    path: str
    require_write: bool = Field(default=False)


class ProtocolTestRequest(BaseModel):
    storage_protocol: str = Field(default="auto")
    bucket: str = Field(default="")
    cephfs_root: str = Field(default="")

class CephFsUploadInitRequest(BaseModel):
    filename: str
    total_size: int = Field(ge=0)
    dataset_name: str = Field(default="local_import")
    subdir: str = Field(default="")
    sha256: str = Field(default="")
    last_modified_ms: int = Field(default=0, ge=0)


class CephFsUploadInitResponse(BaseModel):
    upload_id: str
    received_bytes: int
    total_size: int
    part_path: str
    final_path: str


def _safe_relpath(*parts: str) -> str:
    cleaned: List[str] = []
    for raw in parts:
        s = (raw or "").strip().replace("\\", "/")
        if not s:
            continue
        for seg in s.split("/"):
            seg = seg.strip()
            if not seg or seg in (".", ".."):
                continue
            cleaned.append(seg)
    return "/".join(cleaned)


def _write_json_atomic(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _read_upload_meta(upload_id: str) -> Dict[str, Any]:
    meta_path = _UPLOAD_META_DIR / f"{upload_id}.json"
    if not meta_path.exists():
        raise HTTPException(status_code=404, detail="upload not found")
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        raise HTTPException(status_code=500, detail="upload meta corrupted")


def _upload_meta_path(upload_id: str) -> Path:
    return _UPLOAD_META_DIR / f"{upload_id}.json"


def _allowed_roots() -> List[Path]:
    raw = (os.getenv("IMPORT_ALLOWED_ROOTS") or "/home/ubuntu").strip()
    roots = []
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        roots.append(Path(s).expanduser())
    return roots or [Path("/home/ubuntu")]


def _is_under_allowed(p: Path) -> bool:
    try:
        rp = p.expanduser().resolve()
    except Exception:
        rp = p
    for r in _allowed_roots():
        try:
            rr = r.expanduser().resolve()
        except Exception:
            rr = r
        base = str(rr).rstrip("/") + "/"
        if str(rp) == str(rr) or str(rp).startswith(base):
            return True
    return False


def _detect_protocol(storage_protocol: str, *, cephfs_root: str) -> str:
    p = (storage_protocol or "").strip().lower()
    if p and p != "auto":
        return p
    ak = (os.getenv("CEPH_ACCESS_KEY") or "").strip()
    sk = (os.getenv("CEPH_SECRET_KEY") or "").strip()
    if ak and sk:
        return "s3"
    root = (cephfs_root or "").strip() or (os.getenv("CEPHFS_ROOT") or "").strip()
    if root:
        return "cephfs"
    return "s3"


@app.get("/healthz")
def healthz() -> Dict[str, Any]:
    mgr = get_import_manager()
    return {"ok": True, "pg_dsn": mgr.pg.dsn}


@app.post("/import/tasks")
def create_task(req: CreateImportTaskRequest) -> Dict[str, Any]:
    mgr = get_import_manager()
    proto = _detect_protocol(req.storage_protocol, cephfs_root=req.cephfs_root)
    fixed_root = _CEPHFS_FIXED_ROOT
    cephfs_root = fixed_root if proto == "cephfs" else req.cephfs_root
    task_id = mgr.create_task(
        ImportConfig(
            dataset_name=req.dataset_name,
            sources=req.sources,
            storage_protocol=proto,
            bucket=req.bucket,
            target_prefix=req.target_prefix,
            cephfs_root=cephfs_root,
            concurrency=req.concurrency,
            bytes_per_sec_limit=req.bytes_per_sec_limit,
            retry_limit=req.retry_limit,
            rollback_on_failure=req.rollback_on_failure,
            part_size_bytes=req.part_size_bytes,
            follow_symlinks=req.follow_symlinks,
        )
    )
    mgr.start_task(task_id)
    return {"task_id": task_id}


@app.get("/import/tasks")
def list_tasks(limit: int = 50) -> List[Dict[str, Any]]:
    mgr = get_import_manager()
    return mgr.list_tasks(limit=limit)


@app.get("/import/tasks/{task_id}")
def get_task(task_id: str) -> Dict[str, Any]:
    mgr = get_import_manager()
    t = mgr.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    return t


@app.post("/import/tasks/{task_id}/cancel")
def cancel(task_id: str) -> Dict[str, Any]:
    mgr = get_import_manager()
    t = mgr.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    mgr.cancel_task(task_id)
    return {"ok": True}


@app.post("/import/tasks/{task_id}/resume")
def resume(task_id: str) -> Dict[str, Any]:
    mgr = get_import_manager()
    t = mgr.get_task(task_id)
    if not t:
        raise HTTPException(status_code=404, detail="task not found")
    mgr.start_task(task_id)
    return {"ok": True}


@app.get("/import/tasks/{task_id}/logs")
def logs(task_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    mgr = get_import_manager()
    return mgr.list_logs(task_id, limit=limit)


@app.get("/import/protocols")
def list_protocols() -> List[str]:
    return ["auto", "s3", "cephfs"]


@app.post("/import/protocols/test")
def test_protocol(req: ProtocolTestRequest) -> Dict[str, Any]:
    proto = _detect_protocol(req.storage_protocol, cephfs_root=req.cephfs_root)
    if proto == "s3":
        try:
            from robot_crawler.database.datalake_manager import connect_rgw_from_env, head_bucket_status

            client, endpoint = connect_rgw_from_env()
            bucket = (req.bucket or os.getenv("CEPH_BUCKET") or "robotics-datasets").strip()
            ok, err = head_bucket_status(client, bucket)
            return {"ok": bool(ok), "protocol": "s3", "endpoint": endpoint, "bucket": bucket, "error": err}
        except Exception as e:
            return {"ok": False, "protocol": "s3", "error": str(e)}
    if proto == "cephfs":
        root = (_CEPHFS_FIXED_ROOT if req.storage_protocol.strip().lower() == "cephfs" else "") or (
            (req.cephfs_root or os.getenv("CEPHFS_ROOT") or "").strip()
        )
        if not root:
            return {"ok": False, "protocol": "cephfs", "error": "CEPHFS_ROOT is empty"}
        p = Path(root).expanduser()
        try:
            rp = p.resolve()
        except Exception:
            rp = p
        if not rp.exists() or not rp.is_dir():
            return {"ok": False, "protocol": "cephfs", "error": f"invalid root: {rp}"}
        writable = os.access(str(rp), os.W_OK)
        readable = os.access(str(rp), os.R_OK)
        return {"ok": bool(readable and writable), "protocol": "cephfs", "root": str(rp), "readable": readable, "writable": writable}
    return {"ok": False, "protocol": proto, "error": "unknown protocol"}


@app.post("/import/paths/validate")
def validate_path(req: ValidatePathRequest) -> Dict[str, Any]:
    raw = (req.path or "").strip()
    if not raw:
        return {"ok": False, "error": "empty path"}
    p = Path(raw).expanduser()
    try:
        rp = p.resolve()
    except Exception:
        rp = p
    if not _is_under_allowed(rp):
        return {"ok": False, "error": "path not allowed", "path": str(rp), "allowed_roots": [str(x) for x in _allowed_roots()]}
    if not rp.exists():
        return {"ok": False, "error": "not exists", "path": str(rp)}
    readable = os.access(str(rp), os.R_OK)
    writable = os.access(str(rp), os.W_OK)
    if bool(req.require_write) and not writable:
        return {"ok": False, "error": "not writable", "path": str(rp), "readable": readable, "writable": writable}
    return {"ok": bool(readable), "path": str(rp), "is_dir": rp.is_dir(), "is_file": rp.is_file(), "readable": readable, "writable": writable}


@app.get("/import/paths/list")
def list_path(path: str) -> Dict[str, Any]:
    raw = (path or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="empty path")
    p = Path(raw).expanduser()
    try:
        rp = p.resolve()
    except Exception:
        rp = p
    if not _is_under_allowed(rp):
        raise HTTPException(status_code=403, detail="path not allowed")
    if not rp.exists() or not rp.is_dir():
        raise HTTPException(status_code=404, detail="not a directory")
    items: List[Dict[str, Any]] = []
    try:
        for child in sorted(rp.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            try:
                st = child.stat()
                size = int(st.st_size)
                mtime = int(st.st_mtime)
            except Exception:
                size = 0
                mtime = 0
            items.append({"name": child.name, "path": str(child), "is_dir": child.is_dir(), "size": size, "mtime": mtime})
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"path": str(rp), "items": items, "allowed_roots": [str(x) for x in _allowed_roots()]}


@app.post("/upload/cephfs/init", response_model=CephFsUploadInitResponse)
def cephfs_upload_init(req: CephFsUploadInitRequest) -> CephFsUploadInitResponse:
    root = Path(_CEPHFS_FIXED_ROOT).expanduser()
    if not root.exists() or not root.is_dir():
        raise HTTPException(status_code=500, detail=f"invalid cephfs root: {root}")
    if not os.access(str(root), os.W_OK):
        raise HTTPException(status_code=500, detail=f"cephfs root not writable: {root}")

    filename = Path((req.filename or "").strip()).name
    if not filename:
        raise HTTPException(status_code=400, detail="empty filename")
    rel = _safe_relpath(req.subdir, filename)
    if not rel:
        raise HTTPException(status_code=400, detail="invalid path")

    final_path = (root / rel).resolve()
    if not str(final_path).startswith(str(root.resolve()).rstrip("/") + "/"):
        raise HTTPException(status_code=400, detail="path traversal blocked")

    final_path.parent.mkdir(parents=True, exist_ok=True)

    upload_id = os.urandom(16).hex()
    part_path = final_path.parent / f".{final_path.name}.part.{upload_id}"
    received = int(part_path.stat().st_size) if part_path.exists() else 0
    meta = {
        "upload_id": upload_id,
        "dataset_name": (req.dataset_name or "local_import").strip()[:120] or "local_import",
        "subdir": (req.subdir or "").strip(),
        "filename": filename,
        "relative_path": rel,
        "total_size": int(req.total_size or 0),
        "sha256": (req.sha256 or "").strip().lower(),
        "last_modified_ms": int(req.last_modified_ms or 0),
        "received_bytes": received,
        "part_path": str(part_path),
        "final_path": str(final_path),
        "done": False,
        "created_at_unix": int(time.time()),
        "updated_at_unix": int(time.time()),
    }
    _write_json_atomic(_upload_meta_path(upload_id), meta)
    return CephFsUploadInitResponse(
        upload_id=upload_id,
        received_bytes=received,
        total_size=int(meta["total_size"]),
        part_path=str(part_path),
        final_path=str(final_path),
    )


@app.get("/upload/cephfs/{upload_id}/status")
def cephfs_upload_status(upload_id: str) -> Dict[str, Any]:
    meta = _read_upload_meta(upload_id)
    part_path = Path(meta.get("part_path") or "")
    received = int(part_path.stat().st_size) if part_path.exists() else 0
    meta["received_bytes"] = received
    meta["updated_at_unix"] = int(time.time())
    _write_json_atomic(_upload_meta_path(upload_id), meta)
    return {
        "upload_id": upload_id,
        "received_bytes": received,
        "total_size": int(meta.get("total_size") or 0),
        "done": bool(meta.get("done")),
        "final_path": meta.get("final_path"),
        "relative_path": meta.get("relative_path"),
        "dataset_name": meta.get("dataset_name"),
    }


@app.put("/upload/cephfs/{upload_id}/chunk")
async def cephfs_upload_chunk(upload_id: str, request: Request, offset: int) -> Dict[str, Any]:
    meta = _read_upload_meta(upload_id)
    if bool(meta.get("done")):
        raise HTTPException(status_code=409, detail="upload already completed")

    part_path = Path(meta.get("part_path") or "")
    total_size = int(meta.get("total_size") or 0)
    part_path.parent.mkdir(parents=True, exist_ok=True)
    current = int(part_path.stat().st_size) if part_path.exists() else 0
    if int(offset) != current:
        raise HTTPException(status_code=409, detail={"current_size": current, "total_size": total_size})

    bytes_written = 0
    with open(part_path, "ab") as f:
        async for chunk in request.stream():
            if not chunk:
                continue
            f.write(chunk)
            bytes_written += len(chunk)

    received = current + bytes_written
    if total_size and received > total_size:
        raise HTTPException(status_code=400, detail="received bytes exceed total_size")

    meta["received_bytes"] = received
    meta["updated_at_unix"] = int(time.time())
    _write_json_atomic(_upload_meta_path(upload_id), meta)
    return {"ok": True, "received_bytes": received, "total_size": total_size}


@app.post("/upload/cephfs/{upload_id}/complete")
def cephfs_upload_complete(upload_id: str, body: Dict[str, Any] = Body(default_factory=dict)) -> Dict[str, Any]:
    meta = _read_upload_meta(upload_id)
    if bool(meta.get("done")):
        return {"ok": True, "already_done": True, "final_path": meta.get("final_path")}

    part_path = Path(meta.get("part_path") or "")
    final_path = Path(meta.get("final_path") or "")
    total_size = int(meta.get("total_size") or 0)
    received = int(part_path.stat().st_size) if part_path.exists() else 0
    if total_size and received != total_size:
        raise HTTPException(status_code=409, detail={"received_bytes": received, "total_size": total_size})

    sha256 = (str(body.get("sha256") or "") or meta.get("sha256") or "").strip().lower()
    if sha256:
        h = hashlib.sha256()
        with open(part_path, "rb") as f:
            for b in iter(lambda: f.read(8 * 1024 * 1024), b""):
                h.update(b)
        got = h.hexdigest()
        if got != sha256:
            raise HTTPException(status_code=409, detail={"error": "sha256 mismatch", "expected": sha256, "got": got})

    final_path.parent.mkdir(parents=True, exist_ok=True)
    part_path.replace(final_path)

    meta["done"] = True
    meta["received_bytes"] = received
    meta["updated_at_unix"] = int(time.time())
    _write_json_atomic(_upload_meta_path(upload_id), meta)

    try:
        from robot_crawler.database.datalake_manager import DataLakeManager

        mgr = DataLakeManager(skip_s3_probe=True)
        rel = str(meta.get("relative_path") or final_path.name)
        ds = (meta.get("dataset_name") or "local_import").strip() or "local_import"
        uri = f"cephfs://{str(final_path)}"
        mgr.register_only(
            dataset_name=ds,
            file_name=rel[:255],
            uri=uri,
            file_size_bytes=int(received),
            meta_dict={
                "source": "browser_resumable_upload",
                "upload_id": upload_id,
                "relative_path": rel,
                "final_path": str(final_path),
                "total_size": int(total_size),
            },
            protocol="cephfs",
        )
    except Exception:
        pass

    return {"ok": True, "final_path": str(final_path), "received_bytes": received, "total_size": total_size}


@app.post("/upload/cephfs/{upload_id}/abort")
def cephfs_upload_abort(upload_id: str) -> Dict[str, Any]:
    meta_path = _upload_meta_path(upload_id)
    meta = _read_upload_meta(upload_id)
    part_path = Path(meta.get("part_path") or "")
    try:
        if part_path.exists():
            part_path.unlink()
    except Exception:
        pass
    try:
        if meta_path.exists():
            meta_path.unlink()
    except Exception:
        pass
    return {"ok": True}
