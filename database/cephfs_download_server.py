from __future__ import annotations

from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

app = FastAPI(title="CephFS Download Server")


def _cephfs_root() -> Path:
    """
    CephFS 挂载根目录（用于越权防护）。
    优先读取环境变量 CEPHFS_ROOT；为空则回退到 /home/ubuntu/cephfs（与本项目默认部署一致）。
    """
    raw = (str((__import__("os").getenv("CEPHFS_ROOT") or "")).strip()) or "/home/ubuntu/cephfs"
    try:
        return Path(raw).expanduser().resolve()
    except Exception:
        return Path(raw)


def _resolve_under_root(abs_path: Path, root: Path) -> Path:
    try:
        p = abs_path.expanduser().resolve()
    except Exception:
        p = abs_path
    try:
        r = root.expanduser().resolve()
    except Exception:
        r = root
    # 必须在 root 目录下
    rp = str(r).rstrip("/") + "/"
    pp = str(p)
    if not pp.startswith(rp):
        raise HTTPException(status_code=400, detail="path outside CEPHFS_ROOT")
    return p


def _abs_path_from_cephfs_uri(uri: str) -> Path:
    u = (uri or "").strip()
    if not u.startswith("cephfs://"):
        raise HTTPException(status_code=400, detail="expect cephfs:// URI")
    # 允许带 urlencode；同时允许 cephfs:///abs/path
    abs_part = u[len("cephfs://") :]
    abs_part = unquote(abs_part)
    if not abs_part.startswith("/"):
        abs_part = "/" + abs_part
    return Path(abs_part)


@app.get("/download")
def download(*, uri: str) -> FileResponse:
    """
    流式下载 CephFS 文件。
    - uri: datasets_catalog.s3_path 字段（cephfs://...）
    """
    root = _cephfs_root()
    abs_path = _abs_path_from_cephfs_uri(uri)
    p = _resolve_under_root(abs_path, root)
    if not p.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(
        path=str(p),
        filename=p.name,
        media_type="application/octet-stream",
    )


@app.get("/healthz")
def healthz() -> dict:
    r = _cephfs_root()
    ok = False
    try:
        ok = r.exists()
    except Exception:
        ok = False
    return {"ok": bool(ok), "cephfs_root": str(r)}

