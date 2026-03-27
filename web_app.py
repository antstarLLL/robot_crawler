import subprocess
import sys
import threading
import json
from pathlib import Path
from typing import Iterator, Optional, Dict, List, Tuple

import gradio as gr


_HERE = Path(__file__).resolve().parent


_proc_lock = threading.Lock()
_current_proc: Optional[subprocess.Popen] = None
_stop_event = threading.Event()


def _request_stop() -> str:
    """
    Stop currently running crawler subprocess (best-effort).
    """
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
    return "[stop requested]\n"


def _run_cmd_stream(cmd: List[str]) -> Iterator[str]:
    global _current_proc

    # Reset stop state for this run.
    _stop_event.clear()

    logs = [f"[cmd] {' '.join(cmd)}\n"]
    yield "".join(logs)

    proc = subprocess.Popen(
        cmd,
        cwd=str(_HERE),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    with _proc_lock:
        _current_proc = proc

    try:
        assert proc.stdout is not None
        for line in proc.stdout:  # type: ignore[union-attr]
            logs.append(line)
            if _stop_event.is_set():
                # Stop requested; terminate subprocess and exit.
                try:
                    proc.terminate()
                except Exception:
                    pass
                break
            yield "".join(logs)

        # If stopped, we don't treat non-zero rc as "error".
        if _stop_event.is_set():
            logs.append("\n[stopped] crawler terminated by user.\n")
            yield "".join(logs)
            return

        rc = proc.wait()
        if rc != 0:
            logs.append(f"\n[error] crawler exited with code={rc}\n")
        else:
            # In normal case, stdout already contains final paths; ensure final yield.
            logs.append("\n[crawler finished]\n")
        yield "".join(logs)
    finally:
        with _proc_lock:
            if _current_proc is proc:
                _current_proc = None


def _parse_kv_lines(log_text: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for line in log_text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k in {"OUTPUT_DIR", "JSONL", "CSV", "CATALOG_JSONL", "CATALOG_CSV"}:
                out[k] = v
    return out


def _load_catalog_rows(catalog_jsonl: str) -> List[Dict]:
    p = Path(catalog_jsonl)
    rows: List[Dict] = []
    if not p.exists():
        return rows
    text = p.read_text(encoding="utf-8", errors="ignore")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def _fmt_size_hint(r: Dict) -> str:
    meta = r.get("extra_metadata") or {}
    if isinstance(meta, dict):
        for k in ["dataset_size", "size", "downloads_last_month", "num_files", "num_records"]:
            if meta.get(k):
                return str(meta.get(k))
    return "未知"


def _build_catalog_table(rows: List[Dict]) -> Tuple[str, List[Tuple[str, str]]]:
    if not rows:
        return "未发现目录条目。", []
    lines = [
        "| 选择ID | 来源URL | 标题 | 规模/大小(估计) | 候选托管链接数 |",
        "|---|---|---|---|---|",
    ]
    choices: List[Tuple[str, str]] = []
    for r in rows:
        eid = (r.get("entry_id") or "").strip()
        src = (r.get("source_url") or "").strip()
        title = (r.get("page_title") or "").strip().replace("\n", " ")[:80]
        if not title:
            title = "(无标题)"
        size_hint = _fmt_size_hint(r)
        cands = r.get("candidate_hosting_urls") or []
        cand_n = len(cands) if isinstance(cands, list) else 0
        lines.append(f"| `{eid}` | `{src}` | {title} | {size_hint} | {cand_n} |")
        label = f"{eid} | {title} | {src}"
        choices.append((label, eid))
    return "\n".join(lines), choices


def _discover_catalog(url: str, out_dir: str, debug: bool, discover_expand: int):
    url = (url or "").strip()
    out_dir = (out_dir or "").strip() or str(_HERE / "outputs")
    cmd = [
        sys.executable,
        "-u",
        str(_HERE / "main.py"),
        "--phase",
        "discover",
        "--targets",
        "none",
        "--url",
        url,
        "--out-dir",
        out_dir,
        "--discover-expand",
        str(max(0, int(discover_expand))),
    ]
    if debug:
        cmd.append("--debug")

    logs = ""
    for chunk in _run_cmd_stream(cmd):
        logs = chunk
    kv = _parse_kv_lines(logs)
    catalog_jsonl = kv.get("CATALOG_JSONL", "")
    rows = _load_catalog_rows(catalog_jsonl) if catalog_jsonl else []
    table_md, choices = _build_catalog_table(rows)
    return logs, table_md, gr.update(choices=choices, value=[]), catalog_jsonl


def _run_selected_deep(selected_ids: List[str], catalog_jsonl: str, out_dir: str, debug: bool) -> Iterator[Tuple[str, str]]:
    out_dir = (out_dir or "").strip() or str(_HERE / "outputs")
    if not catalog_jsonl:
        yield "[error] 请先执行目录发现。\n", ""
        return
    if not selected_ids:
        yield "[error] 请先在目录里选择至少一个条目。\n", ""
        return

    cmd = [
        sys.executable,
        "-u",
        str(_HERE / "main.py"),
        "--phase",
        "deep",
        "--from-catalog",
        catalog_jsonl,
        "--select-entry-ids",
        ",".join(selected_ids),
        "--out-dir",
        out_dir,
        "--out-prefix",
        "web_crawl",
    ]
    if debug:
        cmd.append("--debug")

    last_log = ""
    for chunk in _run_cmd_stream(cmd):
        last_log = chunk
        yield chunk, ""
    kv = _parse_kv_lines(last_log)
    result = kv.get("CSV", "") or kv.get("JSONL", "")
    yield last_log, result


def build_app() -> gr.Blocks:
    with gr.Blocks(title="Robot Dataset Crawler") as demo:
        gr.Markdown("## Robot Dataset Crawler（先目录，再选择性深度爬取）")

        with gr.Row():
            url = gr.Textbox(label="输入入口网址（URL）", placeholder="https://...", scale=3)
            debug = gr.Checkbox(label="Debug（可见浏览器+更多日志）", value=False, scale=1)

        out_dir = gr.Textbox(
            label="保存目录（服务器路径）",
            value=str(_HERE / "outputs"),
            placeholder="/home/ubuntu/IDE/robot_crawler/outputs",
        )
        discover_expand = gr.Slider(minimum=0, maximum=10, step=1, value=2, label="目录扩展抓取数量（同源相关页）")

        discover_btn = gr.Button("1) 先抓目录（Metadata + README）", variant="primary")
        run_btn = gr.Button("2) 对选中条目深度爬取", variant="primary")
        stop_btn = gr.Button("停止", variant="stop")
        catalog_md = gr.Markdown("目录尚未生成。")
        selected_ids = gr.CheckboxGroup(
            label="选择要深度爬取的数据集条目（按 entry_id）",
            choices=[],
            value=[],
        )
        catalog_jsonl = gr.Textbox(label="目录文件（自动生成）", interactive=False)
        result_path = gr.Textbox(label="深度爬取结果文件", interactive=False)
        log = gr.Textbox(label="运行日志", lines=18)

        discover_btn.click(
            fn=_discover_catalog,
            inputs=[url, out_dir, debug, discover_expand],
            outputs=[log, catalog_md, selected_ids, catalog_jsonl],
        )
        run_btn.click(
            fn=_run_selected_deep,
            inputs=[selected_ids, catalog_jsonl, out_dir, debug],
            outputs=[log, result_path],
        )
        stop_btn.click(fn=_request_stop, inputs=[], outputs=log)

        gr.Markdown(
            "说明：\n"
            "- 第一步只抓元数据与 README，帮助你先看来源、标题、候选托管链接等信息。\n"
            "- 第二步对你勾选的条目执行深度爬取并输出最终下载路径。\n"
        )
    return demo


if __name__ == "__main__":
    app = build_app()
    # 默认监听 7860；如果是远程服务器通常需要 --host 0.0.0.0
    app.launch(server_name="0.0.0.0", server_port=7860, share=False)

