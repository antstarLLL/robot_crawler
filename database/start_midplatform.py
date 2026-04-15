from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional


def _env(name: str, default: str) -> str:
    v = os.getenv(name)
    return (v.strip() if isinstance(v, str) else "") or default


def _detect_local_ip() -> Optional[str]:
    try:
        import socket

        for target in (("8.8.8.8", 80), ("1.1.1.1", 80), ("114.114.114.114", 80)):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(target)
                ip = s.getsockname()[0]
            finally:
                s.close()
            if ip and ip != "0.0.0.0" and not ip.startswith("127."):
                return ip

        res = subprocess.run(["hostname", "-I"], capture_output=True, text=True)
        if res.returncode == 0:
            for cand in (res.stdout or "").strip().split():
                if cand and not cand.startswith("127.") and cand.count(".") == 3:
                    return cand
    except Exception:
        return None
    return None


def _kill_port_process(port: int):
    """检查并关闭占用指定端口的进程"""
    try:
        print(f"[cleanup] Checking port {port}...")
        import socket
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(('127.0.0.1', port)) == 0:
                print(f"[cleanup] Port {port} is active, searching for PIDs...")
                
                # 尝试通过多种方式查找 PID
                # 1. ss (最准确但可能权限受限)
                ss_res = subprocess.run(f"ss -ltnp | grep ':{port} '", shell=True, capture_output=True, text=True)
                import re
                pids = set(re.findall(r'pid=(\d+)', ss_res.stdout))
                
                # 2. lsof (常用)
                lsof_res = subprocess.run(f"lsof -t -i:{port}", shell=True, capture_output=True, text=True)
                pids.update(lsof_res.stdout.strip().split())
                
                # 3. ps (作为兜底，按命令行参数匹配)
                ps_res = subprocess.run(f"ps -ef | grep -E ':{port}|port {port}|uvicorn.*{port}|streamlit.*{port}' | grep -v grep", shell=True, capture_output=True, text=True)
                for line in ps_res.stdout.splitlines():
                    parts = line.split()
                    if len(parts) > 1:
                        pids.add(parts[1])

                if pids:
                    for pid in pids:
                        if pid.isdigit():
                            print(f"[cleanup] Killing PID {pid} occupying port {port}...")
                            # 尝试先正常终止，不行再强制
                            subprocess.run(["kill", pid], check=False)
                            time.sleep(0.5)
                            subprocess.run(["kill", "-9", pid], check=False)
                else:
                    # 如果还是没找到 PID，尝试用 pkill 模糊匹配
                    print(f"[cleanup] No PIDs found for port {port}, trying pkill...")
                    if port == 9000:
                        subprocess.run("pkill -9 -f 'uvicorn.*9000'", shell=True, check=False)
                    elif port == 8501:
                        subprocess.run("pkill -9 -f 'streamlit.*8501'", shell=True, check=False)
                
                time.sleep(1.5)
                
                # 最终验证
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
                    if s2.connect_ex(('127.0.0.1', port)) == 0:
                        print(f"[warning] Port {port} is still active. This might be due to a system service or lack of permissions.")
                    else:
                        print(f"[cleanup] Port {port} released.")
    except Exception as e:
        print(f"[warning] failed to cleanup port {port}: {e}")


def main() -> int:
    """
    一键启动：
    - CephFS 下载服务（FastAPI/uvicorn）
    - 数据中台（Streamlit dashboard）

    用法：
      python database/start_midplatform.py
    可选环境变量：
      MIDPLATFORM_HOST=0.0.0.0
      DASHBOARD_PORT=8501
      CEPHFS_DL_PORT=9000
      IMPORT_SERVER_PORT=9002
      AUTH_SERVER_PORT=9003
      CEPHFS_ROOT=/home/ubuntu/cephfs
    """
    host = _env("MIDPLATFORM_HOST", "0.0.0.0")
    dash_port = int(_env("DASHBOARD_PORT", "8501"))
    dl_port = int(_env("CEPHFS_DL_PORT", "9000"))
    import_port = int(_env("IMPORT_SERVER_PORT", "9002"))
    auth_port = int(_env("AUTH_SERVER_PORT", "9003"))

    # 启动前清理端口
    _kill_port_process(dash_port)
    _kill_port_process(dl_port)
    _kill_port_process(import_port)
    _kill_port_process(auth_port)

    os.environ["MIDPLATFORM_HOST"] = str(host)
    os.environ["DASHBOARD_PORT"] = str(dash_port)
    os.environ["CEPHFS_DL_PORT"] = str(dl_port)
    os.environ["IMPORT_SERVER_PORT"] = str(import_port)
    os.environ["AUTH_SERVER_PORT"] = str(auth_port)

    ws_root = Path(__file__).resolve().parent.parent  # .../robot_crawler
    dash_py = ws_root / "database" / "dashboard.py"
    if not dash_py.exists():
        print(f"[fatal] dashboard not found: {dash_py}", file=sys.stderr)
        return 2

    os.environ.setdefault("CEPHFS_ROOT", "/home/ubuntu/cephfs/Robotdata")
    try:
        max_upload_mb = int(_env("STREAMLIT_SERVER_MAX_UPLOAD_SIZE", "51200"))
    except Exception:
        max_upload_mb = 51200
    if max_upload_mb <= 0:
        max_upload_mb = 51200
    os.environ["STREAMLIT_SERVER_MAX_UPLOAD_SIZE"] = str(max_upload_mb)

    # 让 dashboard 里的下载按钮默认可用
    base = (os.getenv("CEPHFS_DOWNLOAD_BASE_URL") or "").strip()
    public_host = (_env("MIDPLATFORM_PUBLIC_HOST", "") or "").strip()
    if not public_host:
        public_host = host if host and host != "0.0.0.0" else (_detect_local_ip() or "172.16.0.20")
    computed_base = f"http://{public_host}:{dl_port}"
    if (not base) or ("127.0.0.1" in base) or ("localhost" in base):
        os.environ["CEPHFS_DOWNLOAD_BASE_URL"] = computed_base
    print(f"[env] CEPHFS_DOWNLOAD_BASE_URL={os.environ.get('CEPHFS_DOWNLOAD_BASE_URL')}")
    os.environ.setdefault("IMPORT_SERVER_BASE_URL", f"http://{public_host}:{import_port}")
    print(f"[env] IMPORT_SERVER_BASE_URL={os.environ.get('IMPORT_SERVER_BASE_URL')}")
    os.environ.setdefault("AUTH_BASE_URL", f"http://{public_host}:{auth_port}")
    print(f"[env] AUTH_BASE_URL={os.environ.get('AUTH_BASE_URL')}")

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
        "--server.maxUploadSize",
        str(max_upload_mb),
    ]
    import_server_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "robot_crawler.database.import_server:app",
        "--host",
        host,
        "--port",
        str(import_port),
    ]
    auth_server_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "robot_crawler.database.auth_server:app",
        "--host",
        host,
        "--port",
        str(auth_port),
    ]

    print(f"[start] cephfs download server: {' '.join(uvicorn_cmd)}")
    dl_proc = subprocess.Popen(uvicorn_cmd, cwd=str(ws_root.parent))
    time.sleep(0.6)

    print(f"[start] import server: {' '.join(import_server_cmd)}")
    imp_proc = subprocess.Popen(import_server_cmd, cwd=str(ws_root.parent))
    time.sleep(0.6)

    print(f"[start] auth server: {' '.join(auth_server_cmd)}")
    auth_proc = subprocess.Popen(auth_server_cmd, cwd=str(ws_root.parent))
    time.sleep(0.6)

    print(f"[start] dashboard: {' '.join(streamlit_cmd)}")
    dash_proc = subprocess.Popen(streamlit_cmd, cwd=str(ws_root))

    def _terminate_children() -> None:
        for p in (dash_proc, imp_proc, auth_proc, dl_proc):
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        # 再等一会，不行就 kill
        time.sleep(1.0)
        for p in (dash_proc, imp_proc, auth_proc, dl_proc):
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
            rc_imp = imp_proc.poll()
            if rc_dash is not None:
                print(f"[exit] dashboard rc={rc_dash}")
                _terminate_children()
                return int(rc_dash)
            if rc_dl is not None:
                print(f"[exit] download server rc={rc_dl}")
                _terminate_children()
                return int(rc_dl)
            if rc_imp is not None:
                print(f"[exit] import server rc={rc_imp}")
                _terminate_children()
                return int(rc_imp)
            if auth_proc.poll() is not None:
                print(f"[exit] auth server rc={auth_proc.poll()}")
                _terminate_children()
                return int(auth_proc.returncode or 0)
            time.sleep(1.0)
    finally:
        _terminate_children()


if __name__ == "__main__":
    raise SystemExit(main())
