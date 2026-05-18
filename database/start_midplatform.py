from __future__ import annotations

import importlib.util
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path


def _env(name: str, default: str) -> str:
    v = os.getenv(name)
    return (v.strip() if isinstance(v, str) else "") or default


def _auto_pip_enabled() -> bool:
    return _env("MIDPLATFORM_AUTO_PIP", "1").lower() not in ("0", "false", "no", "off")


def _missing_midplatform_imports() -> list[str]:
    """一键启动各子进程常用依赖；名称用于提示。"""
    probes = (
        ("uvicorn", "uvicorn"),
        ("fastapi", "fastapi"),
        ("streamlit", "streamlit"),
        ("boto3", "boto3"),
        ("sqlalchemy", "sqlalchemy"),
        ("psycopg2", "psycopg2"),
    )
    out: list[str] = []
    for label, mod in probes:
        try:
            __import__(mod)
        except ImportError:
            out.append(label)
    return out


def _ensure_midplatform_deps(pkg_root: Path) -> int:
    """
    若当前解释器（含已激活的 venv）缺少关键包，则用其自带的 pip 安装 database/requirements.txt。
    返回 0 表示依赖已就绪；非 0 表示仍缺包或 pip 失败。
    """
    missing = _missing_midplatform_imports()
    if not missing:
        return 0
    req = pkg_root / "database" / "requirements.txt"
    if not req.is_file():
        print(f"[fatal] 缺少依赖 {missing}，且未找到 {req}", file=sys.stderr)
        return 2
    if not _auto_pip_enabled():
        print(
            f"[fatal] 缺少依赖: {', '.join(missing)}。请执行:\n"
            f"  {sys.executable} -m pip install -r {req}\n"
            "（已设置 MIDPLATFORM_AUTO_PIP=0 跳过自动安装；若需自动安装请 unset 该变量或设为 1。）",
            file=sys.stderr,
        )
        return 2
    print(
        f"[info] 当前 Python: {sys.executable}\n"
        f"[info] 检测到缺少: {', '.join(missing)}，正在安装 {req.name} …",
        flush=True,
    )
    r = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", str(req)],
        cwd=str(pkg_root),
    )
    if r.returncode != 0:
        print(f"[fatal] pip install 失败 (exit={r.returncode})，请检查网络与权限后手动安装。", file=sys.stderr)
        return 2
    still = _missing_midplatform_imports()
    if still:
        print(f"[fatal] 安装后仍缺少: {', '.join(still)}。请查看 pip 输出或升级 pip。", file=sys.stderr)
        return 2
    print("[info] 依赖已就绪。", flush=True)
    return 0


def main() -> int:
    """
    一键启动：
    - CephFS 下载服务（FastAPI/uvicorn）
    - 本地导入服务 Import Server（FastAPI/uvicorn，供看板「本地路径导入」）
    - 数据中台 BFF（FastAPI/uvicorn，资产预览等，供 React 前端）
    - React 前端（Vite `npm run dev`，与 MIDPLATFORM_HOST 同网卡监听；无 Node/npm 时自动跳过）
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
      BFF_PORT=9003
        （React 数据中台 BFF：资产预览等；前端 Vite 默认将 /api 代理到此端口）
      MIDPLATFORM_VITE=1
        （默认启用：同进程内再拉起 `frontend` 的 Vite；设为 0/false/no 则不启动）
      MIDPLATFORM_VITE_PORT=5173
        （Vite 监听端口；与 MIDPLATFORM_HOST 一致时加 `--host` 便于局域网访问）
      MIDPLATFORM_RUN_LOG=1
        （默认启用：将各子进程标准输出写入 <项目根>/logs/midplatform_run/<会话时间>/ 下多个 .log，并镜像到终端；
         设为 0/false/no/off 关闭落盘）
      MIDPLATFORM_RUN_LOG_DIR
        （可选：运行日志根目录，默认 <项目根>/logs/midplatform_run）
      MIDPLATFORM_RUN_LOG_RETENTION_HOURS=24
        （启动前按目录修改时间删除更早的会话目录；设为 0 则不做按时间清理）
      MIDPLATFORM_AUTO_PIP=1
        （默认开启：若当前解释器缺少一键启动常用依赖，则自动执行
         pip install -r database/requirements.txt；设为 0/false/no/off 则只报错提示手动安装）
      （默认已设 STREAMLIT_SERVER_SHOW_EMAIL_PROMPT=false，避免终端邮箱欢迎提示）
    """
    host = _env("MIDPLATFORM_HOST", "0.0.0.0")
    dash_port = int(_env("DASHBOARD_PORT", "8501"))
    dl_port = int(_env("CEPHFS_DL_PORT", "9000"))
    import_port = int(_env("IMPORT_SERVER_PORT", "9002"))
    bff_port = int(_env("BFF_PORT", "9003"))

    if bff_port == import_port:
        print(
            f"[fatal] BFF_PORT 与 IMPORT_SERVER_PORT 不能相同（当前均为 {bff_port}），"
            "否则 Vite 将 /api 与 /import 打到同一进程，出现大量 404。",
            file=sys.stderr,
        )
        return 2

    pkg_root = Path(__file__).resolve().parent.parent  # .../robot_crawler
    ide_root = pkg_root.parent  # .../IDE — 包根，须作为 cwd / PYTHONPATH 才能 import robot_crawler

    run_log_on = _env("MIDPLATFORM_RUN_LOG", "1").lower() not in ("0", "false", "no", "off")
    log_root = Path(_env("MIDPLATFORM_RUN_LOG_DIR", str(pkg_root / "logs" / "midplatform_run")))
    try:
        log_retention_h = float(_env("MIDPLATFORM_RUN_LOG_RETENTION_HOURS", "24") or "24")
    except ValueError:
        log_retention_h = 24.0

    dash_py = pkg_root / "database" / "dashboard.py"
    if not dash_py.exists():
        print(f"[fatal] dashboard not found: {dash_py}", file=sys.stderr)
        return 2

    dep_rc = _ensure_midplatform_deps(pkg_root)
    if dep_rc != 0:
        return dep_rc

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
    # 供 Vite 子进程读取 proxy 目标端口（与下方 uvicorn 实际监听端口一致，避免硬编码 9002/9003 与脚本不一致导致 404）
    child_env["BFF_PORT"] = str(bff_port)
    child_env["IMPORT_SERVER_PORT"] = str(import_port)
    child_env["CEPHFS_DL_PORT"] = str(dl_port)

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
    bff_uvicorn_cmd = [
        sys.executable,
        "-m",
        "uvicorn",
        "robot_crawler.web.bff_app:app",
        "--host",
        host,
        "--port",
        str(bff_port),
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

    session_log_dir: Path | None = None
    tee_popen_fn = None
    if run_log_on:
        child_env.setdefault("PYTHONUNBUFFERED", "1")
        _spec = importlib.util.spec_from_file_location(
            "_midplatform_run_process_log",
            Path(__file__).resolve().parent / "run_process_log.py",
        )
        if _spec is None or _spec.loader is None:
            print("[fatal] cannot load run_process_log.py", file=sys.stderr)
            return 2
        _rpl = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_rpl)
        _rpl.prune_session_logs(log_root, log_retention_h)
        session_log_dir = log_root / time.strftime("%Y%m%d_%H%M%S")
        session_log_dir.mkdir(parents=True, exist_ok=True)
        tee_popen_fn = _rpl.tee_popen
        print(f"[info] run logs → {session_log_dir} (retention {log_retention_h}h)", flush=True)

    def _spawn(cmd: list[str], log_filename: str, **kw_override: object) -> subprocess.Popen:
        kw = {**popen_kw, **kw_override}
        if tee_popen_fn is not None and session_log_dir is not None:
            return tee_popen_fn(cmd, session_log_dir / log_filename, **kw)
        return subprocess.Popen(cmd, **kw)

    print(f"[start] cephfs download server: {' '.join(uvicorn_cmd)}")
    dl_proc = _spawn(uvicorn_cmd, "cephfs-download.log")
    time.sleep(0.6)

    print(f"[start] import server: {' '.join(import_uvicorn_cmd)}")
    import_proc = _spawn(import_uvicorn_cmd, "import-server.log")
    time.sleep(0.6)

    print(f"[start] midplatform bff: {' '.join(bff_uvicorn_cmd)}")
    bff_proc = _spawn(bff_uvicorn_cmd, "bff.log")
    time.sleep(0.4)

    print(f"[start] dashboard: {' '.join(streamlit_cmd)}")
    dash_proc = _spawn(streamlit_cmd, "streamlit.log")

    vite_proc: subprocess.Popen | None = None
    vite_fe_dir = pkg_root / "frontend"
    vite_on = _env("MIDPLATFORM_VITE", "1").lower() not in ("0", "false", "no", "off")
    vite_port = int(_env("MIDPLATFORM_VITE_PORT", "5173"))
    npm_exe = shutil.which("npm")
    if vite_on and npm_exe and (vite_fe_dir / "package.json").is_file():
        vite_cmd = [
            npm_exe,
            "run",
            "dev",
            "--",
            "--host",
            host,
            "--port",
            str(vite_port),
            "--strictPort",
        ]
        print(f"[start] vite (react): {' '.join(vite_cmd)}  cwd={vite_fe_dir}")
        vite_proc = _spawn(vite_cmd, "vite.log", cwd=str(vite_fe_dir), env=child_env)
        time.sleep(1.2)
        print(f"[info] React 数据中台: http://127.0.0.1:{vite_port}/  （代理 /import → :{import_port}，/api → :{bff_port}）")
    elif vite_on:
        print(
            "[skip] Vite：未找到 npm 或缺少 frontend/package.json；仅启动后端与 Streamlit。"
            " 安装 Node 后重试，或设置 MIDPLATFORM_VITE=0 关闭本提示逻辑。",
            file=sys.stderr,
        )

    managed: list[subprocess.Popen] = [dl_proc, import_proc, bff_proc, dash_proc]
    if vite_proc is not None:
        managed.append(vite_proc)

    def _terminate_children() -> None:
        for p in managed:
            try:
                if p.poll() is None:
                    p.terminate()
            except Exception:
                pass
        # 再等一会，不行就 kill
        time.sleep(1.0)
        for p in managed:
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass

    log_hint = str(session_log_dir) if session_log_dir else "（未启用落盘日志时仅看终端输出；可设置 MIDPLATFORM_RUN_LOG=1）"
    time.sleep(1.2)
    for label, proc in (
        ("cephfs-download", dl_proc),
        ("import-server", import_proc),
        ("bff", bff_proc),
        ("streamlit", dash_proc),
        *((("vite", vite_proc),) if vite_proc is not None else ()),
    ):
        rc = proc.poll()
        if rc is not None:
            print(
                f"[fatal] 子进程「{label}」启动后很快退出 (exit={rc})。\n"
                f"  运行日志目录: {log_hint}\n"
                "  常见原因: 未安装依赖（pip install -r database/requirements.txt）、"
                "端口已被占用（换 BFF_PORT / MIDPLATFORM_VITE_PORT 或结束旧进程）、PostgreSQL 不可达。",
                file=sys.stderr,
            )
            _terminate_children()
            return 1

    def _handle(sig, _frame):
        print(f"\n[signal] {sig} received, stopping...")
        _terminate_children()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _handle)
    signal.signal(signal.SIGTERM, _handle)

    try:
        # 任一子进程退出就整体退出
        while True:
            r = dash_proc.poll()
            if r is not None:
                print(f"[exit] dashboard rc={r}")
                _terminate_children()
                return int(r)
            r = import_proc.poll()
            if r is not None:
                print(f"[exit] import server rc={r}")
                _terminate_children()
                return int(r)
            r = bff_proc.poll()
            if r is not None:
                print(f"[exit] midplatform bff rc={r}")
                _terminate_children()
                return int(r)
            r = dl_proc.poll()
            if r is not None:
                print(f"[exit] download server rc={r}")
                _terminate_children()
                return int(r)
            if vite_proc is not None:
                r = vite_proc.poll()
                if r is not None:
                    print(f"[exit] vite dev rc={r}")
                    _terminate_children()
                    return int(r)
            time.sleep(1.0)
    finally:
        _terminate_children()


if __name__ == "__main__":
    raise SystemExit(main())

