"""一键启动脚本用：子进程 stdout/stderr 落盘并镜像到终端，以及按会话目录清理旧日志。"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path


def prune_session_logs(log_root: Path, retention_hours: float) -> None:
    """
    删除 log_root 下「会话子目录」中，修改时间早于 (now - retention_hours) 的目录。
    retention_hours <= 0 时不清理。
    """
    if retention_hours <= 0:
        return
    if not log_root.is_dir():
        return
    cutoff = time.time() - retention_hours * 3600.0
    try:
        for p in log_root.iterdir():
            if not p.is_dir():
                continue
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            if m < cutoff:
                shutil.rmtree(p, ignore_errors=True)
    except FileNotFoundError:
        pass


def tee_popen(cmd: list[str], log_file: Path, **popen_kwargs: object) -> subprocess.Popen:
    """
    启动子进程，将其合并后的标准输出逐行写入 log_file，并原样写到当前进程的标准输出。
    popen_kwargs 传给 subprocess.Popen（须勿再包含 stdout/stderr）。
    """
    log_file.parent.mkdir(parents=True, exist_ok=True)
    f = open(log_file, "ab", buffering=0)
    kw: dict[str, object] = dict(popen_kwargs)  # type: ignore[arg-type]
    if "stdout" in kw or "stderr" in kw:
        raise ValueError("tee_popen does not allow stdout/stderr in kwargs")
    kw["stdout"] = subprocess.PIPE
    kw["stderr"] = subprocess.STDOUT
    p = subprocess.Popen(cmd, **kw)  # type: ignore[call-overload]

    def _reader() -> None:
        try:
            out = p.stdout
            if out is None:
                return
            for raw in iter(out.readline, b""):
                try:
                    sys.stdout.buffer.write(raw)
                    sys.stdout.buffer.flush()
                except Exception:
                    pass
                try:
                    f.write(raw)
                except Exception:
                    pass
        finally:
            try:
                f.close()
            except Exception:
                pass
            try:
                if p.stdout:
                    p.stdout.close()
            except Exception:
                pass

    threading.Thread(target=_reader, daemon=True).start()
    return p
