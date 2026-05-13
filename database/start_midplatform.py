from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def _env(name: str, default: str) -> str:
    v = os.getenv(name)
    return (v.strip() if isinstance(v, str) else "") or default


def main() -> int:
    """
    一键启动：
    - CephFS 下载服务（FastAPI/uvicorn）
    - 本地导入服务 Import Server（FastAPI/uvicorn，供看板「本地路径导入」）
    - 数据中台（Streamlit dashboard）

    用法（任意当前工作目录均可）：
      python database/start_midplatform.py
      或 cd database && python start_midplatform.py
    可选环境变量：
      MIDPLATFORM_HOST=0.0.0.0
      DASHBOARD_PORT=8501
      CEPHFS_DL_PORT=9000
      IMPORT_SERVER_PORT=9002
      CEPHFS_ROOT=/home/ubuntu/cephfs
      IMPORT_SERVER_PUBLIC_URL=http://<浏览器可访问的主机>:9002
        （远程访问看板时「直传 CephFS」内嵌页需能连到 Import Server；本机可省略）
      （默认已设 STREAMLIT_SERVER_SHOW_EMAIL_PROMPT=false，避免终端邮箱欢迎提示）
    """
    host = _env("MIDPLATFORM_HOST", "0.0.0.0")
    dash_port = int(_env("DASHBOARD_PORT", "8501"))
    dl_port = int(_env("CEPHFS_DL_PORT", "9000"))
    import_port = int(_env("IMPORT_SERVER_PORT", "9002"))

    pkg_root = Path(__file__).resolve().parent.parent  # .../robot_crawler
    ide_root = pkg_root.parent  # .../IDE — 包根，须作为 cwd / PYTHONPATH 才能 import robot_crawler
    dash_py = pkg_root / "database" / "dashboard.py"
    if not dash_py.exists():
        print(f"[fatal] dashboard not found: {dash_py}", file=sys.stderr)
        return 2

    # 让 dashboard 里的下载按钮默认可用
    os.environ.setdefault("CEPHFS_DOWNLOAD_BASE_URL", f"http://127.0.0.1:{dl_port}")

    child_env = os.environ.copy()
    _pp = str(ide_root)
    if child_env.get("PYTHONPATH"):
        child_env["PYTHONPATH"] = _pp + os.pathsep + child_env["PYTHONPATH"]
    else:
        child_env["PYTHONPATH"] = _pp
    # 非交互一键启动时不要卡在「Welcome to Streamlit / Email」终端提示
    child_env.setdefault("STREAMLIT_SERVER_SHOW_EMAIL_PROMPT", "false")
    # 看板与 Import Server 同机时用 127.0.0.1；若已手动设置 IMPORT_SERVER_BASE_URL 则保留
    child_env.setdefault("IMPORT_SERVER_BASE_URL", f"http://127.0.0.1:{import_port}")
    # 浏览器内嵌直传组件默认与 BASE 相同；远程看板请改为可访问的 http(s)://主机:端口
    child_env.setdefault("IMPORT_SERVER_PUBLIC_URL", child_env.get("IMPORT_SERVER_BASE_URL", f"http://127.0.0.1:{import_port}"))

    uvicorn_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "robot_crawler.database.cephfs_download_server:app",
        "--host",
        host,
        "--port",
        str(dl_port),
    ]
    # 与看板同网卡监听，便于浏览器「直传 CephFS」从其它机器访问（若仅本机可改 MIDPLATFORM_HOST=127.0.0.1）
    import_uvicorn_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "robot_crawler.database.import_server:app",
        "--host",
        host,
        "--port",
        str(import_port),
    ]
    streamlit_cmd = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(dash_py),
        "--server.address",
        host,
        "--server.port",
        str(dash_port),
    ]

    popen_kw = {"cwd": str(ide_root), "env": child_env}
    print(f"[start] cephfs download server: {' '.join(uvicorn_cmd)}")
    dl_proc = subprocess.Popen(uvicorn_cmd, **popen_kw)
    time.sleep(0.6)

    print(f"[start] import server: {' '.join(import_uvicorn_cmd)}")
    import_proc = subprocess.Popen(import_uvicorn_cmd, **popen_kw)
    time.sleep(0.6)

    print(f"[start] dashboard: {' '.join(streamlit_cmd)}")
    dash_proc = subprocess.Popen(streamlit_cmd, **popen_kw)

    def _terminate_children() -> None:
        for p in (dash_proc, import_proc, dl_proc):
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        # 再等一会，不行就 kill
        time.sleep(1.0)
        for p in (dash_proc, import_proc, dl_proc):
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass

    def _handle(sig, _frame):
        print(f"\n[signal] {sig} received, stopping...")
        _terminate_children()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    try:
        # 任一子进程退出就整体退出
        while True:
            rc_dash = dash_proc.poll()
            rc_dl = dl_proc.poll()
            rc_im = import_proc.poll()
            if rc_dash is not None:
                print(f"[exit] dashboard rc={rc_dash}")
                _terminate_children()
                return int(rc_dash)
            if rc_im is not None:
                print(f"[exit] import server rc={rc_im}")
                _terminate_children()
                return int(rc_im)
            if rc_dl is not None:
                print(f"[exit] download server rc={rc_dl}")
                _terminate_children()
                return int(rc_dl)
            time.sleep(1.0)
    finally:
        _terminate_children()


if __name__ == "__main__":
    raise SystemExit(main())

