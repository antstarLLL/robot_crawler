from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple, Union
from urllib.parse import urlparse

import gradio as gr

_HERE = Path(__file__).resolve().parent
_PARENT = _HERE.parent
if str(_PARENT) not in sys.path:
    sys.path.insert(0, str(_PARENT))

_proc_lock = threading.Lock()
_current_proc: Optional[subprocess.Popen] = None
_stop_event = threading.Event()

_KNOWN_KV = {
    "OUTPUT_DIR",
    "JSONL",
    "CSV",
    "CATALOG_JSONL",
    "CATALOG_CSV",
    "ENQUEUED",
    "DOWNLOAD_STATS",
    "DOWNLOAD_DATA_DIR",
    "DOWNLOAD_REPORT_JSONL",
    "DOWNLOAD_REPORT_CSV",
}


def _gradio_file_explorer_root() -> str:
    """FileExplorer 起始目录；可用环境变量 ROBOT_CRAWLER_GRADIO_FILE_ROOT 覆盖。"""
    env = (os.getenv("ROBOT_CRAWLER_GRADIO_FILE_ROOT") or "").strip()
    if env:
        try:
            p = Path(env).expanduser()
            if p.is_dir():
                return str(p.resolve())
        except Exception:
            pass
    return str(Path.home().resolve())


def _gradio_allowed_paths() -> list[str]:
    """供 launch(allowed_paths=...) 与目录浏览使用，需包含 FileExplorer 的 root_dir。"""
    candidates = [
        _gradio_file_explorer_root(),
        str(Path.home().resolve()),
        str(_HERE.resolve()),
        str((_HERE / "outputs").resolve()),
        "/tmp",
        (os.getenv("CEPHFS_ROOT") or "").strip(),
    ]
    seen: set[str] = set()
    out: list[str] = []
    for raw in candidates:
        if not raw:
            continue
        try:
            rp = str(Path(raw).resolve())
        except Exception:
            rp = raw
        if rp not in seen:
            seen.add(rp)
            try:
                if Path(rp).exists():
                    out.append(rp)
            except Exception:
                pass
    return out if out else [str(Path.home().resolve())]


def _file_explorer_selection_to_dir(val: Any) -> str:
    """FileExplorer 返回值可能是 str 或 list[str]，统一为目录绝对路径。"""
    if val is None:
        return ""
    if isinstance(val, str):
        p = val.strip()
    elif isinstance(val, (list, tuple)) and val:
        p = str(val[0]).strip()
    else:
        p = str(val).strip()
    if not p:
        return ""
    try:
        path = Path(p).expanduser().resolve()
    except Exception:
        return p
    if path.is_file():
        path = path.parent
    return str(path)


def _apply_explorer_to_download_dir(sel: Any) -> str:
    """供 FileExplorer.change 写入「数据集保存根目录」文本框。"""
    return _file_explorer_selection_to_dir(sel)


def _normalize_text_input(val: Any) -> str:
    """把 Gradio 文本输入统一为去首尾空格字符串（空/None 变成空字符串）。"""
    if val is None:
        return ""
    try:
        return str(val).strip()
    except Exception:
        return ""


def _preflight_check_download_then_ingest(
    download_data_dir: str,
    config_path: str,
    ceph_protocol: str,
) -> str:
    """
    落库前置条件检查（不执行下载、不写入 DB）：
    - 磁盘空间：download_data_dir（或 config.yaml 的 download_data_dir）
    - PG + Ceph：能否初始化 DataLakeManager 并探测可用 RGW 端点（确保表结构存在）
    """
    import shutil
    from robot_crawler.core.config import load_config
    from robot_crawler.core.ceph_ingest import build_dlm_kwargs_from_config
    from robot_crawler.database.datalake_manager import DataLakeManager

    cfg = load_config((config_path or "").strip() or None, base_dir=_HERE)

    raw_dir = (download_data_dir or "").strip() or str(getattr(cfg, "download_data_dir", "") or "").strip()
    if not raw_dir:
        return "未配置下载保存目录：请在前端填写 `download_data_dir`，或确保 config.yaml 里存在 `download_data_dir`。"

    data_dir = Path(raw_dir)
    if not data_dir.is_absolute():
        data_dir = (_HERE / data_dir).resolve()
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return f"无法创建/访问下载目录：`{data_dir}`，错误：{e}"

    try:
        free_gb = shutil.disk_usage(data_dir).free / (1024**3)
    except Exception as e:
        return f"无法读取磁盘空间：{e}"

    min_free = getattr(cfg, "min_free_disk_gb", 50.0)
    try:
        min_free = float(min_free)
    except Exception:
        min_free = 50.0

    disk_msg = f"磁盘可用空间：{free_gb:.2f} GiB（最低要求：{min_free:.2f} GiB）"
    disk_ok = free_gb >= min_free

    # Ceph/PG 探测
    try:
        dlm_kwargs = build_dlm_kwargs_from_config(cfg)
        mgr = DataLakeManager(skip_s3_probe=False, **dlm_kwargs)
        # 简单探测：确保能访问/初始化后至少能执行简单查询
        from sqlalchemy import text as sql_text
        with mgr.engine.connect() as conn:
            conn.execute(sql_text("SELECT 1"))
        ceph_pg_msg = (
            f"已连接：PostgreSQL + RGW（当前 ceph_protocol 选择：{ceph_protocol}；"
            f"bucket= `{mgr.bucket}`；active_endpoint= `{mgr.active_endpoint or ''}`）"
        )
        if not disk_ok:
            return f"[预检结论：可能无法稳定完成下载 + 落库]\n{disk_msg}\n{ceph_pg_msg}"
        return f"[预检结论：可进行下载并自动落库]\n{disk_msg}\n{ceph_pg_msg}"
    except Exception as e:
        return f"[预检结论：落库不可用]\n{disk_msg}\nCeph/PG 初始化失败：{e}"


def _is_step1_listable_url(u: str) -> bool:
    s = (u or "").strip().lower()
    return s.startswith(
        ("http://", "https://", "magnet:", "ed2k:", "thunder:", "ftp://"),
    )


def _is_http_url(u: str) -> bool:
    return (u or "").strip().lower().startswith(("http://", "https://"))


def _is_hf_dataset_url(u: str) -> bool:
    s = (u or "").strip()
    if not _is_http_url(s):
        return False
    low = s.lower()
    return "huggingface.co/datasets/" in low or "hf.co/datasets/" in low


def _hf_repo_id_from_url(u: str) -> str:
    """
    支持：
    - https://huggingface.co/datasets/<org>/<repo>
    - https://hf.co/datasets/<org>/<repo>
    """
    s = (u or "").strip()
    if not s:
        return ""
    try:
        p = urlparse(s)
        parts = [x for x in (p.path or "").split("/") if x]
        if len(parts) >= 3 and parts[0] == "datasets":
            return f"{parts[1]}/{parts[2]}"
    except Exception:
        return ""
    return ""


def _fmt_bytes(n: Optional[int]) -> str:
    if n is None:
        return ""
    try:
        x = float(n)
    except Exception:
        return ""
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    i = 0
    while x >= 1024 and i < len(units) - 1:
        x /= 1024.0
        i += 1
    return f"{x:.2f} {units[i]}"


def _hf_enrich_repo(repo_id: str, *, token: Optional[str], hf_endpoint: str = "") -> Dict[str, Any]:
    """
    用 huggingface_hub 获取宏观信息：
    - 标签/作者/下载量/点赞/最后更新时间
    - 文件列表（前 N 个）与总大小（best-effort）
    再用 datasets 尝试读取 schema（features/splits，best-effort）。
    """
    out: Dict[str, Any] = {"repo_id": repo_id}
    hf_endpoint = (hf_endpoint or "").strip().rstrip("/") or "https://hf-mirror.com"
    # 步骤 1 不能卡太久：给 Hub 请求一个更短的 best-effort 超时（秒）。
    # 这些 env 会被 huggingface_hub/datasets 读取。
    os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "8")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "20")

    try:
        from huggingface_hub import HfApi

        api = HfApi(endpoint=hf_endpoint, token=token) if hf_endpoint else (HfApi(token=token) if token else HfApi())
        info = api.dataset_info(repo_id=repo_id)
        out["author"] = getattr(info, "author", "") or repo_id.split("/", 1)[0]
        out["downloads"] = getattr(info, "downloads", None)
        out["likes"] = getattr(info, "likes", None)
        out["tags"] = list(getattr(info, "tags", []) or [])
        out["last_modified"] = str(getattr(info, "last_modified", "") or "")

        total_size = 0
        file_count = 0
        files_preview: List[Dict[str, Any]] = []
        try:
            tree = api.list_repo_tree(repo_id=repo_id, repo_type="dataset", recursive=True)
            for node in tree:
                # huggingface_hub RepoFile / RepoFolder 都可能出现；有 size 的通常是文件
                size = getattr(node, "size", None)
                path = getattr(node, "path", None) or getattr(node, "rfilename", None)
                if path is None:
                    continue
                if size is not None:
                    file_count += 1
                    try:
                        total_size += int(size)
                    except Exception:
                        pass
                    if len(files_preview) < 30:
                        files_preview.append({"path": path, "size": int(size) if str(size).isdigit() else size})
        except Exception:
            # fallback: list_repo_files 不含 size，仅给出路径预览
            try:
                paths = api.list_repo_files(repo_id=repo_id, repo_type="dataset")
                file_count = len(paths)
                files_preview = [{"path": p, "size": None} for p in paths[:30]]
            except Exception:
                pass

        out["file_count"] = file_count
        out["total_size_bytes"] = total_size if total_size > 0 else None
        out["files_preview"] = files_preview
    except Exception as e:
        out["hf_error"] = str(e)

    # datasets：尽量只读元数据，不下载全量文件
    try:
        # datasets 默认也会读 HF_ENDPOINT 环境变量；这里做一次 best-effort 注入
        if hf_endpoint:
            os.environ["HF_ENDPOINT"] = hf_endpoint
        from datasets import load_dataset_builder  # type: ignore

        b = load_dataset_builder(repo_id)
        info = getattr(b, "info", None)
        if info is not None:
            feats = getattr(info, "features", None)
            splits = getattr(info, "splits", None)
            if feats is not None:
                try:
                    out["schema"] = feats.to_dict()  # type: ignore[attr-defined]
                except Exception:
                    out["schema"] = str(feats)
            if splits is not None:
                try:
                    out["splits"] = {k: {"num_examples": v.num_examples} for k, v in splits.items()}
                except Exception:
                    out["splits"] = str(splits)
    except Exception as e2:
        out["datasets_error"] = str(e2)

    # 加一点前端友好字段
    out["total_size_human"] = _fmt_bytes(out.get("total_size_bytes"))
    if isinstance(out.get("tags"), list):
        out["tags_preview"] = ", ".join([str(x) for x in out["tags"][:8]])
    return out


def _request_stop() -> str:
    _stop_event.set()
    with _proc_lock:
        proc = _current_proc
    if proc is not None:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass
    return "[已请求停止]\n"


def _run_cmd_stream(cmd: List[str], extra_env: Optional[Dict[str, str]] = None) -> Iterator[str]:
    global _current_proc
    _stop_event.clear()
    env = os.environ.copy()
    if extra_env:
        for k, v in extra_env.items():
            if v is not None and str(v).strip() != "":
                env[k] = str(v).strip()
    logs: List[str] = [f"[cmd] {' '.join(cmd)}\n"]
    yield "".join(logs)
    proc = subprocess.Popen(
        cmd,
        cwd=str(_HERE),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        env=env,
    )
    with _proc_lock:
        _current_proc = proc
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            logs.append(line)
            if _stop_event.is_set():
                try:
                    proc.terminate()
                except Exception:
                    pass
                break
            yield "".join(logs)
        if _stop_event.is_set():
            logs.append("\n[stopped]\n")
            yield "".join(logs)
            return
        rc = proc.wait()
        logs.append(f"\n[exit {rc}]\n" if rc else "\n[done]\n")
        yield "".join(logs)
    finally:
        with _proc_lock:
            if _current_proc is proc:
                _current_proc = None


def _parse_kv(log_text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in log_text.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if k in _KNOWN_KV:
            out[k] = v
    return out


def _token_manager_from_strings(hf_token: str, github_token: str, cfg_path: Optional[str] = None):
    from robot_crawler.auth.token_manager import TokenManager
    from robot_crawler.core.config import load_config

    cfg = load_config((cfg_path or "").strip() or None, base_dir=_HERE)
    hf = list(cfg.hf_tokens or [])
    gh = list(cfg.github_tokens or [])
    for part in re.split(r"[\s,]+", (hf_token or "").strip()):
        if part and part not in hf:
            hf.append(part)
    for part in re.split(r"[\s,]+", (github_token or "").strip()):
        if part and part not in gh:
            gh.append(part)
    if getattr(cfg, "hf_token_file", None) and str(cfg.hf_token_file).strip():
        p = Path(str(cfg.hf_token_file).strip()).expanduser()
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and s not in hf:
                    hf.append(s)
    if getattr(cfg, "github_token_file", None) and str(cfg.github_token_file).strip():
        p = Path(str(cfg.github_token_file).strip()).expanduser()
        if p.exists():
            for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and s not in gh:
                    gh.append(s)
    return TokenManager(hf_tokens=hf, github_tokens=gh)


def _write_pick_catalog_jsonl(
    selected: List[str],
    url_by_id: Dict[str, str],
    out_dir: Path,
    *,
    prefix: str,
    target_name: str = "web_pick",
) -> str:
    from robot_crawler.core.catalog_io import write_catalog
    from robot_crawler.core.catalog_models import CatalogEntry

    pick_entries: List[CatalogEntry] = []
    for eid in selected:
        u = url_by_id[eid]
        pick_entries.append(
            CatalogEntry(
                entry_id=eid,
                target_name=target_name,
                source_url=u,
                candidate_hosting_urls=[u],
                related_page_urls=[],
            )
        )
    paths = write_catalog(pick_entries, out_dir, prefix=prefix)
    return str(paths[0])


def _download_extra_env(
    hf_token: str,
    github_token: str,
    config_path: str,
    hf_endpoint: str,
    hf_datasets_cache: str,
) -> Dict[str, str]:
    tok = _token_manager_from_strings(hf_token or "", github_token or "", (config_path or "").strip() or None)
    extra: Dict[str, str] = {}
    hf0 = tok.next_hf(False)
    if hf0:
        extra["HF_TOKEN"] = hf0
    gh0 = tok.next_github(False)
    if gh0:
        extra["GITHUB_TOKEN"] = gh0
    ep = (hf_endpoint or "").strip()
    if ep:
        extra["HF_ENDPOINT"] = ep.rstrip("/")
    cache = (hf_datasets_cache or "").strip()
    if cache:
        extra["HF_DATASETS_CACHE"] = cache
    return extra


def _iter_enqueue_run_downloads(
    pick_jsonl: str,
    *,
    banner_line: str,
    config_path: str,
    hf_token: str,
    github_token: str,
    download_data_dir: str,
    hf_endpoint: str,
    hf_datasets_cache: str,
    download_limit: Optional[float],
    ceph_protocol: str,
    ceph_remove_local: bool,
) -> Iterator[Tuple[str, str]]:
    """共用：--enqueue-from-catalog + --run-downloads。"""
    out_dir = (_HERE / "outputs").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-u",
        str(_HERE / "main.py"),
        *_maybe_config_arg(config_path),
        "--enqueue-from-catalog",
        pick_jsonl,
        "--run-downloads",
        "--out-dir",
        str(out_dir),
    ]
    dd = (download_data_dir or "").strip()
    if dd:
        cmd.extend(["--download-data-dir", dd])
    lim = int(download_limit) if download_limit is not None and download_limit > 0 else None
    if lim:
        cmd.extend(["--download-limit", str(lim)])

    # 始终开启入湖落库（由 main.py → DownloadRunner → Dispatcher 负责写入 datasets_catalog）
    cmd.append("--ceph-enable")
    if (ceph_protocol or "").strip():
        cmd.extend(["--ceph-protocol", str(ceph_protocol)])
    if bool(ceph_remove_local):
        cmd.append("--ceph-remove-local")
    extra = _download_extra_env(hf_token, github_token, config_path, hf_endpoint, hf_datasets_cache)
    yield banner_line, ""
    last = ""
    for chunk in _run_cmd_stream(cmd, extra_env=extra):
        last = chunk
        yield chunk, ""
    kv = _parse_kv(last)
    summary_parts = [
        kv.get("DOWNLOAD_DATA_DIR", ""),
        kv.get("DOWNLOAD_REPORT_CSV", ""),
        kv.get("ENQUEUED", ""),
        kv.get("DOWNLOAD_STATS", ""),
    ]
    tail = " | ".join(p for p in summary_parts if p)
    out_line = (last + "\n" + tail).strip()
    yield out_line, kv.get("DOWNLOAD_REPORT_CSV", "") or kv.get("DOWNLOAD_DATA_DIR", "")


def _maybe_config_arg(config_path: str) -> List[str]:
    p = (config_path or "").strip()
    if p:
        cp = Path(p)
        if not cp.is_absolute():
            cp = (_HERE / cp).resolve()
        if cp.exists():
            return ["--config", str(cp)]
    defaultcfg = _HERE / "config.yaml"
    if defaultcfg.exists():
        return ["--config", str(defaultcfg)]
    return []


def _step1_fetch_links(
    url: str, hf_token: str, github_token: str, hf_endpoint: str, enable_hf_enrich: bool
) -> Tuple[str, Any, Any, Dict[str, Any], str]:
    """
    步骤 1：解析目标 URL（含 HF 组织展开），汇总所有可下载/托管候选链接，生成可选框。
    返回：说明 Markdown、CheckboxGroup 的 gr.update、会话状态、日志。
    """
    url = (url or "").strip()
    empty_state: Dict[str, Any] = {"url_by_id": {}, "catalog_jsonl": "", "info_by_url": {}}
    if not url:
        return "请输入一个 **https://** 网址。", gr.update(choices=[], value=[]), [], empty_state, ""

    try:
        from robot_crawler.core.catalog_io import write_catalog
        from robot_crawler.core.catalog_models import make_entry_id
        from robot_crawler.discovery.api_discover import discover_batch_api
        from robot_crawler.discovery.hf_parser import expand_hf_org_url_to_dataset_urls

        out_dir = _HERE / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)

        tok = _token_manager_from_strings(hf_token or "", github_token or "", None)
        hf = tok.next_hf(False)
        gh = tok.next_github(False)

        expanded = expand_hf_org_url_to_dataset_urls(url, token=hf)
        final_urls = expanded if expanded else [url]
        entries = discover_batch_api(final_urls, hf_token=hf, github_token=gh)

        seen: set[str] = set()
        ordered_links: List[str] = []
        for e in entries:
            cands = [
                x
                for x in (list(e.candidate_hosting_urls or []) + list(e.related_page_urls or []))
                if _is_step1_listable_url(x or "")
            ]
            if cands:
                for u in cands:
                    s = (u or "").strip()
                    if s in seen:
                        continue
                    seen.add(s)
                    ordered_links.append(s)
            else:
                u = (e.source_url or "").strip()
                if u.startswith("http") and u not in seen:
                    seen.add(u)
                    ordered_links.append(u)

        title_for: Dict[str, str] = {}
        for e in entries:
            t = (e.page_title or "").strip()[:48] or "链接"
            for u in list(e.candidate_hosting_urls or []):
                u = (u or "").strip()
                if u and _is_step1_listable_url(u) and u not in title_for:
                    title_for[u] = t

        if not ordered_links:
            msg = (
                f"解析完成（{len(entries)} 条记录），但未发现 **http(s) / 磁力等** 候选链接。\n\n"
                f"- 目录已保存：`{catalog_jsonl}`\n"
                "- 若目标为 Hugging Face / GitHub，可在 **高级** 中填写 Token 后重试。"
            )
            step_log = f"[step1] catalog={catalog_jsonl}\nlinks=0\n"
            return msg, gr.update(choices=[], value=[]), [], {**empty_state, "catalog_jsonl": catalog_jsonl}, step_log

        url_by_id: Dict[str, str] = {}
        choices: List[Tuple[str, str]] = []
        info_rows: List[List[str]] = []
        info_by_url: Dict[str, Any] = {}

        # HF 信息增强（宏观 info + schema）
        # 为避免网络不通时“重试退避”拖慢步骤 1：并发执行 + 每个 repo 硬超时；并把结果写入 entries.extra_metadata 便于落库。
        if enable_hf_enrich:
            entry_by_source: Dict[str, Any] = {(e.source_url or "").strip(): e for e in entries if (e.source_url or "").strip()}
            hf_urls = [u for u in ordered_links if _is_hf_dataset_url(u)]
            per_repo_timeout_s = 10
            max_workers = min(4, max(1, len(hf_urls)))

            def one(u: str) -> tuple[str, Dict[str, Any]]:
                repo_id = _hf_repo_id_from_url(u)
                if not repo_id:
                    return u, {"repo_id": "", "hf_error": "invalid_repo_id_from_url"}
                return u, _hf_enrich_repo(repo_id, token=hf, hf_endpoint=hf_endpoint)

            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                futs = {ex.submit(one, u): u for u in hf_urls}
                for fut in as_completed(futs):
                    u0 = futs[fut]
                    try:
                        u1, inf = fut.result(timeout=per_repo_timeout_s)
                    except FuturesTimeoutError:
                        u1, inf = u0, {"repo_id": _hf_repo_id_from_url(u0), "hf_error": f"timeout>{per_repo_timeout_s}s"}
                    except Exception as e:
                        u1, inf = u0, {"repo_id": _hf_repo_id_from_url(u0), "hf_error": str(e)[:800]}
                    info_by_url[u1] = inf
                    ent = entry_by_source.get(u1)
                    if ent is not None:
                        try:
                            ent.extra_metadata = dict(ent.extra_metadata or {})
                            ent.extra_metadata["hf_info"] = inf
                        except Exception:
                            pass

        # 目录写入放在增强之后，确保 JSONL 带上 extra_metadata.hf_info（后续落库直接用）
        paths = write_catalog(entries, out_dir, prefix="dataset_catalog")
        catalog_jsonl = str(paths[0])

        for u in ordered_links:
            eid = make_entry_id(u)
            url_by_id[eid] = u
            ti = title_for.get(u, "链接")
            short = u if len(u) <= 96 else u[:93] + "…"
            # label 尽量带上 HF 关键信息
            extra = ""
            if _is_hf_dataset_url(u) and u in info_by_url:
                inf = info_by_url[u] or {}
                extra = (
                    f" | HF: {inf.get('repo_id','')} | downloads={inf.get('downloads','')} "
                    f"| size={inf.get('total_size_human','')} | tags={inf.get('tags_preview','')}"
                )
            choices.append((f"{ti} | {short}{extra}", eid))

            # 表格行
            if _is_hf_dataset_url(u) and u in info_by_url:
                inf = info_by_url[u] or {}
                schema_keys = (
                    ", ".join(list((inf.get("schema") or {}).keys())[:12]) if isinstance(inf.get("schema"), dict) else ""
                )
                info_rows.append(
                    [
                        u,
                        "huggingface_dataset",
                        str(inf.get("repo_id", "") or ""),
                        str(inf.get("author", "") or ""),
                        str(inf.get("downloads", "") or ""),
                        str(inf.get("likes", "") or ""),
                        str(inf.get("total_size_human", "") or ""),
                        str(inf.get("file_count", "") or ""),
                        str(inf.get("tags_preview", "") or ""),
                        schema_keys,
                        str(inf.get("hf_error", "") or ""),
                        str(inf.get("datasets_error", "") or ""),
                    ]
                )
            else:
                info_rows.append([u, "web_or_other", "", "", "", "", "", "", "", "", "", ""])

        state = {"url_by_id": url_by_id, "catalog_jsonl": catalog_jsonl, "info_by_url": info_by_url}
        summary = (
            f"共 **{len(ordered_links)}** 个候选链接（解析 **{len(entries)}** 条记录）。"
            f"请勾选后直接点击 **步骤 3：入队并下载到本地**。\n\n"
            f"*目录 JSONL：* `{catalog_jsonl}`"
        )
        log = f"[step1] urls_in={len(final_urls)} entries={len(entries)} links={len(ordered_links)}\n"
        return summary, gr.update(choices=choices, value=[]), info_rows, state, log
    except Exception as e:
        return f"**失败：** `{e}`", gr.update(choices=[], value=[]), [], empty_state, str(e)


def _step3_download_to_local(
    selected: List[str],
    state: Dict[str, Any],
    config_path: str,
    hf_token: str,
    github_token: str,
    download_data_dir: str,
    hf_endpoint: str,
    hf_datasets_cache: str,
    download_limit: Optional[float],
    ceph_protocol: str,
    ceph_remove_local: bool,
) -> Iterator[Tuple[str, str]]:
    """
    将勾选条目按《下载指南》思路入队并由 main.py 执行本地下载：
    - Hugging Face：snapshot_download(..., resume_download=True)，等价于 hf download --resume-download
    - 可通过 HF_ENDPOINT（如 https://hf-mirror.com）、HF_DATASETS_CACHE 传入子进程环境
    """
    if not selected:
        yield "请先在步骤 1 勾选至少一项（需为 **Hugging Face / GitHub / http(s) 直链**；磁力链无法由此下载）。", ""
        return
    url_by_id: Dict[str, str] = state.get("url_by_id") or {}
    missing = [e for e in selected if e not in url_by_id]
    if missing:
        yield f"内部状态已过期，请重新执行步骤 1。（缺失 id: {len(missing)}）", ""
        return

    skipped = [
        url_by_id[eid]
        for eid in selected
        if not str(url_by_id.get(eid, "")).strip().lower().startswith("http")
    ]
    dl_selected = [eid for eid in selected if str(url_by_id.get(eid, "")).strip().lower().startswith("http")]
    if not dl_selected:
        yield (
            "勾选项中没有可用的 **http(s)** 下载目标（磁力/ed2k 需用 BT 客户端）。"
            + (f"\n已跳过: {skipped[:3]}…" if skipped else "")
        ), ""
        return

    out_dir = (_HERE / "outputs").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    pick_jsonl = _write_pick_catalog_jsonl(dl_selected, url_by_id, out_dir, prefix="web_dl_pick")

    hint = ""
    if skipped:
        hint = f"\n[提示] 已跳过非 http(s) 项 {len(skipped)} 条（如磁力链）。\n"
    banner = f"{hint}[步骤 3] 入队并下载，目录文件: {pick_jsonl}\n"
    yield from _iter_enqueue_run_downloads(
        pick_jsonl,
        banner_line=banner,
        config_path=config_path,
        hf_token=hf_token,
        github_token=github_token,
        download_data_dir=download_data_dir,
        hf_endpoint=hf_endpoint,
        hf_datasets_cache=hf_datasets_cache,
        download_limit=download_limit,
        ceph_protocol=ceph_protocol,
        ceph_remove_local=ceph_remove_local,
    )


def _oxe_download_subsets(
    subset_configs: Any,
    config_path: str,
    hf_token: str,
    github_token: str,
    download_data_dir: str,
    hf_endpoint: str,
    hf_datasets_cache: str,
    download_limit: Optional[float],
    ceph_protocol: str,
    ceph_remove_local: bool,
) -> Iterator[Tuple[str, str]]:
    """
    Open X-Embodiment：无需步骤 1 网址，经 **Hugging Face** 聚合集按 config 入队下载（便于镜像）。
    **Google 官方原生**分发为 GCS + `gsutil`，见界面内「生成官方 gsutil 命令」与
    [open_x_embodiment](https://github.com/google-deepmind/open_x_embodiment)。
    """
    from robot_crawler.core.catalog_models import make_entry_id
    from robot_crawler.data.open_x_embodiment import oxe_hf_url_for_config

    if subset_configs is None:
        raw_list: List[Any] = []
    elif isinstance(subset_configs, str):
        raw_list = [subset_configs]
    else:
        raw_list = list(subset_configs)
    cleaned = [str(c).strip() for c in raw_list if str(c).strip()]
    if not cleaned:
        yield "请在下方 **Open X-Embodiment** 中至少选择一个机器人/子数据集。", ""
        return

    out_dir = (_HERE / "outputs").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    url_by_id: Dict[str, str] = {}
    for cfg in cleaned:
        u = oxe_hf_url_for_config(cfg)
        eid = make_entry_id(u)
        url_by_id[eid] = u

    pick_jsonl = _write_pick_catalog_jsonl(
        list(url_by_id.keys()),
        url_by_id,
        out_dir,
        prefix="oxe_dl_pick",
        target_name="oxe_open_x_embodiment",
    )
    banner = (
        f"[OXE / Open X-Embodiment] 目录: {pick_jsonl}，子集数={len(url_by_id)} "
        f"（下载器对带 `?config=` 的 HF 链接使用 `datasets.load_dataset` 按子集落盘）。\n"
    )
    yield from _iter_enqueue_run_downloads(
        pick_jsonl,
        banner_line=banner,
        config_path=config_path,
        hf_token=hf_token,
        github_token=github_token,
        download_data_dir=download_data_dir,
        hf_endpoint=hf_endpoint,
        hf_datasets_cache=hf_datasets_cache,
        download_limit=download_limit,
        ceph_protocol=ceph_protocol,
        ceph_remove_local=ceph_remove_local,
    )


def _oxe_gen_gsutil_cmd(subset_configs: Any, dest_dir: str, use_alt_bucket: bool) -> str:
    """按官方习惯生成 `gsutil -m cp -r gs://.../<dataset_name> <本地目录>/`（不经过本工具下载器）。"""
    from robot_crawler.data.open_x_embodiment import oxe_gsutil_script_for_configs

    if subset_configs is None:
        raw_list: List[Any] = []
    elif isinstance(subset_configs, str):
        raw_list = [subset_configs]
    else:
        raw_list = list(subset_configs)
    cleaned = [str(c).strip() for c in raw_list if str(c).strip()]
    return oxe_gsutil_script_for_configs(
        cleaned,
        (dest_dir or "").strip() or "~/tensorflow_datasets",
        use_alt_bucket=bool(use_alt_bucket),
    )


def _oxe_normalize_config_list(subset_configs: Any) -> List[str]:
    if subset_configs is None:
        raw_list: List[Any] = []
    elif isinstance(subset_configs, str):
        raw_list = [subset_configs]
    else:
        raw_list = list(subset_configs)
    return [str(c).strip() for c in raw_list if str(c).strip()]


def _oxe_sync_google_sheet() -> Tuple[str, Any, str]:
    """从 Google Sheet 的 CSV 导出同步对照表并刷新下拉选项。"""
    from robot_crawler.oxe import sheet_sync

    try:
        _, msg = sheet_sync.sync_sheet_to_cache()
        choices = sheet_sync.get_oxe_dropdown_choices()
        log = f"{msg}\n下拉框已刷新为 {len(choices)} 项。\n"
        return log, gr.update(choices=choices, value=[]), sheet_sync.cache_status_line()
    except Exception as e:
        return (
            f"同步失败：{e}\n（请确认网络可访问 Google，或手动下载 CSV 后再试）",
            gr.update(),
            sheet_sync.cache_status_line(),
        )


def _oxe_check_gsutil_env() -> str:
    from robot_crawler.oxe.gcloud_setup import environment_report
    from robot_crawler.oxe.gsutil_ops import gsutil_version

    return environment_report() + "\n" + gsutil_version()


def _oxe_try_apt_install_sdk() -> str:
    from robot_crawler.oxe.gcloud_setup import try_apt_install_google_cloud_cli

    return try_apt_install_google_cloud_cli()


def _oxe_gsutil_ls_bucket(use_alt_bucket: bool) -> str:
    from robot_crawler.oxe.gsutil_ops import gcs_base_uri, gsutil_ls

    uri = gcs_base_uri(use_alt_bucket=bool(use_alt_bucket)).rstrip("/") + "/"
    code, out = gsutil_ls(uri)
    return f"$ gsutil ls {uri}\nexit={code}\n{out[:100000]}"


def _oxe_gsutil_ls_vs_sheet_mapping(
    use_alt_bucket: bool,
) -> Tuple[str, List[List[str]], Any]:
    """
    用 gsutil 列出 GCS 下直接子目录，并与 Google Sheet（缓存/内置）中的
    `Registered Dataset Name` 进行对照，输出是否存在表格。
    """
    from robot_crawler.oxe import sheet_sync
    from robot_crawler.oxe.gsutil_ops import gcs_base_uri, gsutil_ls

    uri_prefix = gcs_base_uri(use_alt_bucket=bool(use_alt_bucket)).rstrip("/") + "/"
    code, out = gsutil_ls(uri_prefix)
    log = f"$ gsutil ls {uri_prefix}\nexit={code}\n{out[:200000]}"
    if code != 0:
        # 失败时不改变下拉框选择范围
        all_choices = sheet_sync.get_oxe_dropdown_choices()
        return log, [], gr.update(choices=all_choices, value=[])

    names_in_gsutil: set[str] = set()
    for raw_line in (out or "").splitlines():
        line = (raw_line or "").strip().strip('"').strip("'")
        if not line:
            continue
        if not line.startswith(uri_prefix):
            continue
        suffix = line[len(uri_prefix) :].strip().strip("/")
        if not suffix:
            continue
        # 只取第一段目录名：<prefix>/<dataset_name>/...
        names_in_gsutil.add(suffix.split("/", 1)[0])

    sheet_choices = sheet_sync.get_oxe_dropdown_choices()
    sheet_names = [cfg for _, cfg in sheet_choices]
    rows = [[n, "是" if n in names_in_gsutil else "否"] for n in sheet_names]
    rows.sort(key=lambda r: r[0].lower())
    available_choices = [(label, cfg) for (label, cfg) in sheet_choices if cfg in names_in_gsutil]
    return log, rows, gr.update(choices=available_choices, value=[])


def _oxe_run_gsutil_download(
    subset_configs: Any, dest_dir: str, use_alt_bucket: bool
) -> Iterator[Tuple[str, str]]:
    """在工具内直接调用 gsutil 子进程下载（需本机已安装并完成鉴权）。"""
    from pathlib import Path

    from robot_crawler.oxe.gsutil_ops import download_registered_names, find_gsutil

    cleaned = _oxe_normalize_config_list(subset_configs)
    if not cleaned:
        yield "请先在下拉框中选择至少一个子数据集。", ""
        return
    if not find_gsutil():
        yield "未找到 gsutil。请先安装 `google-cloud-cli`（或 Google Cloud SDK）并配置 PATH。", ""
        return
    dest = (dest_dir or "").strip() or "~/tensorflow_datasets"
    yield (
        f"开始对 {len(cleaned)} 个子集执行 gsutil -m cp -r …\n"
        f"目标目录：{dest}\n（单个子集可能极大，请耐心等待）\n\n",
        "",
    )
    try:
        log = download_registered_names(cleaned, dest, use_alt_bucket=bool(use_alt_bucket))
        yield log, str(Path(dest).expanduser())
    except Exception as e:
        yield f"执行失败：{e}", ""


def _optional_web_trace(
    selected: List[str],
    state: Dict[str, Any],
    debug: bool,
    config_path: str,
) -> Iterator[Tuple[str, str]]:
    """
    可选：用 Playwright 对“网页”进行深度追链，输出 web_trace_*.csv/jsonl 报表。
    说明：这一步不负责真正下载大文件，只是帮助从页面/跳转中找出最终直链/网盘页。
    """
    if not selected:
        yield "请先在步骤 1 勾选至少一个链接。", ""
        return
    url_by_id: Dict[str, str] = state.get("url_by_id") or {}
    missing = [e for e in selected if e not in url_by_id]
    if missing:
        yield f"内部状态已过期，请重新执行步骤 1。（缺失 id: {len(missing)}）", ""
        return

    out_dir = (_HERE / "outputs").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 仅对 http(s) 进行浏览器导航；磁力等会在 main.py 内被标记为 NonWebResource（但不做 goto）
    # 这里仍写入 pick catalog，便于复用 main.py 的选择逻辑。
    pick_jsonl = _write_pick_catalog_jsonl(selected, url_by_id, out_dir, prefix="web_trace_pick")

    cmd = [
        sys.executable,
        "-u",
        str(_HERE / "main.py"),
        *_maybe_config_arg(config_path),
        "--phase",
        "deep",
        "--playwright",
        "--from-catalog",
        pick_jsonl,
        "--select-entry-ids",
        ",".join(selected),
        "--out-dir",
        str(out_dir),
        "--out-prefix",
        "web_trace",
    ]
    if debug:
        cmd.append("--debug")

    last = ""
    for chunk in _run_cmd_stream(cmd):
        last = chunk
        yield chunk, ""
    kv = _parse_kv(last)
    out_csv = kv.get("CSV", "") or kv.get("JSONL", "")
    yield last, out_csv


def _gradio_theme() -> gr.themes.Soft:
    return gr.themes.Soft(
        primary_hue="slate",
        neutral_hue="gray",
        font=[gr.themes.GoogleFont("Inter"), "system-ui", "sans-serif"],
    )


_GRADIO_APP_CSS = """
    .gradio-container { max-width: 880px !important; margin: auto !important; }
    footer { display: none !important; }
    """


def build_app() -> gr.Blocks:
    # Gradio 6+：theme/css 应传给 launch()，勿放在 Blocks 构造函数中
    with gr.Blocks(title="数据集链接发现") as demo:
        gr.Markdown(
            "# 数据集链接发现与本地下载\n\n"
            "- **Open X-Embodiment（OXE）**：无需输入网址，展开下方 **「Open X-Embodiment」** 多选机器人子集后直接下载（见 "
            "[Open X-Embodiment 项目页](https://robotics-transformer-x.github.io/)）。  \n"
            "- **步骤 1**：解析网址，列出候选链接（http、磁力等）。  \n"
            "- **步骤 3**（本地下载）：对勾选中 **`https://` 的 Hugging Face 数据集 / GitHub / 直链** 入队，"
            "由内置下载器落盘（无 `?config=` 时 HF 侧为 `snapshot_download`；**OXE 子集**为 `datasets.load_dataset` 按 config 落盘）。"
            "磁力链无法用此步骤下载，请用 BT 客户端。\n\n"
            "示例 HF 数据集：`https://huggingface.co/datasets/RealSourceData/RealSource-World`（步骤 1 输入该页 URL 后勾选，再执行步骤 3）。"
        )

        page_url = gr.Textbox(
            label="网址",
            placeholder="https://…",
            lines=1,
        )

        with gr.Accordion("高级（可选 Token）", open=False):
            hf_token = gr.Textbox(label="Hugging Face Token", type="password", placeholder="可空，读取 config.yaml 中配置")
            github_token = gr.Textbox(label="GitHub Token", type="password", placeholder="可空")
            config_path = gr.Textbox(label="自定义 config.yaml 路径", value="", placeholder="留空则用项目内 config.yaml")
            hf_endpoint_quick = gr.Textbox(
                label="HF_ENDPOINT（可选，镜像；用于步骤 1 信息增强与步骤 3 下载）",
                value="https://hf-mirror.com",
                placeholder="例如 https://hf-mirror.com",
            )
            enable_hf_enrich = gr.Checkbox(label="步骤 1：启用 Hugging Face 信息增强（可能较慢）", value=False)

        with gr.Accordion("高级：网页深度追链（可选，输出报表，不下载文件）", open=False):
            debug = gr.Checkbox(label="调试（浏览器可见 + 详细日志）", value=False)
            trace_btn = gr.Button("可选：网页深度追链（Playwright）", variant="secondary")

        with gr.Accordion("步骤 3：本地下载（对照 下载指南.md）", open=False):
            gr.Markdown(
                "与指南一致：**磁盘空间**要充足；国内可对 **HF 镜像** 填 `https://hf-mirror.com`；"
                "**HF_DATASETS_CACHE** 可选，用于缓存目录（路径含空格时请用引号，此处直接粘贴路径即可）。\n\n"
                "**保存目录**：在下方「浏览本机目录」中点选文件夹（或选中文件则取其所在目录），会自动填入「保存根目录」；"
                "也可直接手输路径。浏览起始目录可用环境变量 `ROBOT_CRAWLER_GRADIO_FILE_ROOT` 指定。"
            )
            download_dir_explorer = None
            if hasattr(gr, "FileExplorer"):
                download_dir_explorer = gr.FileExplorer(
                    label="浏览本机目录（服务器上 Gradio 所在机器的路径）",
                    root_dir=_gradio_file_explorer_root(),
                    file_count="single",
                    glob="**/*",
                    height=260,
                )
            download_data_dir = gr.Textbox(
                label="数据集保存根目录（可选，留空则用 config.yaml 的 download_data_dir）",
                value="",
                placeholder="例如 /home/ubuntu/data/hf_datasets（或由上方目录树点选填入）",
            )
            if download_dir_explorer is not None:
                download_dir_explorer.change(
                    fn=_apply_explorer_to_download_dir,
                    inputs=[download_dir_explorer],
                    outputs=[download_data_dir],
                )
            hf_endpoint = gr.Textbox(
                label="HF_ENDPOINT（可选，镜像）",
                value="https://hf-mirror.com",
                placeholder="https://hf-mirror.com",
            )
            hf_datasets_cache = gr.Textbox(
                label="HF_DATASETS_CACHE（可选）",
                value="",
                placeholder="自定义 Hugging Face 缓存目录",
            )
            download_limit = gr.Number(label="本次最多执行多少个下载任务（0=不限制）", value=0, precision=0)

            gr.Markdown("---")
            ceph_protocol = gr.Radio(
                choices=["s3", "cephfs"],
                value="s3",
                label="入湖存储协议（ceph_enable=true 时生效）",
            )
            ceph_remove_local = gr.Checkbox(
                label="入湖成功后删除本地文件（节省磁盘；可能导致排障困难）",
                value=False,
            )

            ingest_precheck_btn = gr.Button("检查：下载完成后能否自动落库", variant="secondary")
            ingest_precheck_log = gr.Textbox(label="落库检查结果", lines=5, max_lines=12)

        with gr.Accordion("Open X-Embodiment（OXE）— 仅经 Hugging Face 镜像下载", open=False):
            gr.Markdown(
                "**保存目录（本地落盘）**：OXE 与步骤 3 共用同一个 `download_data_dir` 参数。\n"
                "- **本页 OXE 下载**：统一走 Hugging Face 上的聚合数据集 "
                "[`jxu124/OpenX-Embodiment`](https://huggingface.co/datasets/jxu124/OpenX-Embodiment)，"
                "通过 `datasets.load_dataset` 按子数据集（config）落盘，便于结合 **HF_ENDPOINT 镜像** 与国内网络环境。\n"
                "- 本工具不再提供官方 GCS / `gsutil` 下载入口，如需使用官方管线，请参考 "
                "[google-deepmind/open_x_embodiment](https://github.com/google-deepmind/open_x_embodiment) 自行在终端执行。\n\n"
                "在下方按 **机构分类 + 数据集全名** 选择子集（值为与 TFDS/HF 一致的 `dataset_name` / `config`）。"
            )

            oxe_dir_explorer = None
            if hasattr(gr, "FileExplorer"):
                oxe_dir_explorer = gr.FileExplorer(
                    label="（可选）浏览本机目录（服务器上 Gradio 所在机器路径）",
                    root_dir=_gradio_file_explorer_root(),
                    file_count="single",
                    glob="**/*",
                    height=200,
                )
            oxe_download_data_dir = gr.Textbox(
                label="（可选）OXE 保存目录：覆盖步骤 3 的 `download_data_dir`；留空则用 config.yaml",
                value="",
                placeholder="例如 /home/ubuntu/data/hf_datasets",
            )

            if oxe_dir_explorer is not None:
                oxe_dir_explorer.change(
                    fn=_apply_explorer_to_download_dir,
                    inputs=[oxe_dir_explorer],
                    outputs=[download_data_dir],
                )
            oxe_download_data_dir.change(
                fn=_normalize_text_input,
                inputs=[oxe_download_data_dir],
                outputs=[download_data_dir],
            )

            from robot_crawler.oxe import sheet_sync

            # Gradio 6 已移除 gr.Multiselect；选项为 (展示标签, registered_name)，按「机构分类 + 全名」排序
            oxe_subsets = gr.Dropdown(
                choices=sheet_sync.get_oxe_dropdown_choices(),
                label="子数据集（按分类与全名浏览，可多选；值为 GCS <dataset_name>）",
                multiselect=True,
                value=[],
            )
            oxe_sheet_status = gr.Markdown(sheet_sync.cache_status_line())
            oxe_sheet_sync_btn = gr.Button("同步 Google Sheet（CSV）并刷新下拉框", variant="secondary")

            oxe_tool_log = gr.Textbox(label="OXE 工具日志", lines=10, max_lines=24)

            oxe_download_btn = gr.Button("入队并下载选中的 OXE 子数据集（经 Hugging Face 镜像）", variant="primary")

        step1_btn = gr.Button("步骤 1：获取下载链接", variant="primary")
        summary_md = gr.Markdown("填写网址后点击上方按钮。")

        link_pick = gr.CheckboxGroup(
            label="候选链接（勾选后执行步骤 3 下载；或可选网页追链）",
            choices=[],
            value=[],
        )

        info_table = gr.Dataframe(
            label="候选链接信息（HF 宏观信息 + schema，best-effort）",
            headers=[
                "url",
                "type",
                "repo_id",
                "author",
                "downloads",
                "likes",
                "total_size",
                "file_count",
                "tags",
                "schema_keys",
                "hf_error",
                "datasets_error",
            ],
            datatype=["str"] * 12,
            row_count=(5, "dynamic"),
            col_count=(12, "fixed"),
            wrap=True,
        )

        step3_btn = gr.Button("步骤 3：入队并下载到本地", variant="primary")
        stop_btn = gr.Button("停止当前任务", variant="stop")

        result_path = gr.Textbox(label="结果路径（爬取报表 / 下载报表或数据目录）", lines=1)
        log = gr.Textbox(label="日志", lines=12, max_lines=24)

        session = gr.State({"url_by_id": {}, "catalog_jsonl": "", "info_by_url": {}})

        step1_btn.click(
            fn=_step1_fetch_links,
            inputs=[page_url, hf_token, github_token, hf_endpoint_quick, enable_hf_enrich],
            outputs=[summary_md, link_pick, info_table, session, log],
        )
        step3_btn.click(
            fn=_step3_download_to_local,
            inputs=[
                link_pick,
                session,
                config_path,
                hf_token,
                github_token,
                download_data_dir,
                hf_endpoint,
                hf_datasets_cache,
                download_limit,
                ceph_protocol,
                ceph_remove_local,
            ],
            outputs=[log, result_path],
        )
        oxe_download_btn.click(
            fn=_oxe_download_subsets,
            inputs=[
                oxe_subsets,
                config_path,
                hf_token,
                github_token,
                download_data_dir,
                hf_endpoint,
                hf_datasets_cache,
                download_limit,
                ceph_protocol,
                ceph_remove_local,
            ],
            outputs=[log, result_path],
        )
        ingest_precheck_btn.click(
            fn=_preflight_check_download_then_ingest,
            inputs=[download_data_dir, config_path, ceph_protocol],
            outputs=[ingest_precheck_log],
        )
        oxe_sheet_sync_btn.click(
            fn=_oxe_sync_google_sheet,
            inputs=[],
            outputs=[oxe_tool_log, oxe_subsets, oxe_sheet_status],
        )
        trace_btn.click(
            fn=_optional_web_trace,
            inputs=[link_pick, session, debug, config_path],
            outputs=[log, result_path],
        )
        stop_btn.click(fn=_request_stop, inputs=[], outputs=log)

    return demo


if __name__ == "__main__":
    _app = build_app()
    _launch_kw: Dict[str, Any] = {
        "server_name": "0.0.0.0",
        "server_port": 7860,
        "share": False,
        "theme": _gradio_theme(),
        "css": _GRADIO_APP_CSS,
    }
    try:
        _app.launch(**_launch_kw, allowed_paths=_gradio_allowed_paths())
    except TypeError:
        try:
            _app.launch(**_launch_kw)
        except TypeError:
            # 更旧版本：launch 不支持 theme/css 时再降级
            _app.launch(
                server_name="0.0.0.0",
                server_port=7860,
                share=False,
            )
