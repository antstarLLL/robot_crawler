"""
本机调用 `gsutil` 子进程（需已安装 Google Cloud SDK 并完成 `gcloud auth login` 等鉴权）。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import List, Tuple

from robot_crawler.data.open_x_embodiment import OXE_GCS_URI_PREFIX, OXE_GCS_URI_PREFIX_ALT


def find_gsutil() -> str | None:
    return shutil.which("gsutil")


def find_gcloud() -> str | None:
    return shutil.which("gcloud")


def run_cmd_capture(argv: List[str], *, timeout_s: float = 3600.0) -> Tuple[int, str]:
    p = subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )
    out = (p.stdout or "") + (p.stderr or "")
    return p.returncode, out


def gsutil_version() -> str:
    exe = find_gsutil()
    if not exe:
        return "未找到 gsutil：请先安装 Google Cloud SDK（如 apt 包 google-cloud-cli）。"
    code, out = run_cmd_capture([exe, "version"], timeout_s=30.0)
    return f"{exe}\nexit={code}\n{out[:8000]}"


def gsutil_ls(uri: str, *, timeout_s: float = 300.0) -> Tuple[int, str]:
    exe = find_gsutil()
    if not exe:
        return 127, "gsutil 未安装"
    return run_cmd_capture([exe, "ls", uri], timeout_s=timeout_s)


def gsutil_cp_recursive(
    src_uri: str,
    dest_dir: Path,
    *,
    timeout_s: float = 86400.0,
) -> Tuple[int, str]:
    exe = find_gsutil()
    if not exe:
        return 127, "gsutil 未安装"
    dest_dir = Path(dest_dir).expanduser()
    dest_dir.mkdir(parents=True, exist_ok=True)
    # 与官方示例一致：目标为目录，末尾 /
    dest_str = str(dest_dir).rstrip("/") + "/"
    return run_cmd_capture(
        [exe, "-m", "cp", "-r", src_uri, dest_str],
        timeout_s=timeout_s,
    )


def gcs_base_uri(*, use_alt_bucket: bool) -> str:
    return OXE_GCS_URI_PREFIX_ALT if use_alt_bucket else OXE_GCS_URI_PREFIX


def download_registered_names(
    names: List[str],
    dest_dir: str,
    *,
    use_alt_bucket: bool = False,
) -> str:
    """
    顺序下载多个子目录，返回合并日志（失败仍继续后续项）。
    """
    base = gcs_base_uri(use_alt_bucket=use_alt_bucket)
    root = Path(dest_dir).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    logs: List[str] = []
    for n in names:
        n = (n or "").strip()
        if not n:
            continue
        src = f"{base.rstrip('/')}/{n}"
        logs.append(f"\n### {src} -> {root}/\n")
        code, out = gsutil_cp_recursive(src, root)
        logs.append(out[:200000])
        if code != 0:
            logs.append(f"\n[exit={code}]\n")
    return "".join(logs)
