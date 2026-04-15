import queue
import subprocess
import sys
import threading
import os
import tkinter as tk
from tkinter import filedialog
from tkinter import messagebox
from tkinter.scrolledtext import ScrolledText

from pathlib import Path

# Ensure package import works when running `python ui_app.py` directly.
# We search upward for a folder that contains `robot_crawler/`.
_HERE = Path(__file__).resolve().parent
_search = _HERE
_workspace_root = None
for _ in range(6):
    if (_search / "robot_crawler").is_dir():
        _workspace_root = _search
        break
    _search = _search.parent

# Fallback: common layout is /home/ubuntu/IDE/paqu -> /home/ubuntu
if _workspace_root is None:
    _workspace_root = _HERE.parent.parent

if str(_workspace_root) not in sys.path:
    sys.path.insert(0, str(_workspace_root))

from robot_crawler.utils.url_utils import is_probably_http_url, normalize_url


class CrawlerUI(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Robot Dataset Crawler")
        self.geometry("820x520")

        self._q: "queue.Queue[str]" = queue.Queue()
        self._worker: threading.Thread | None = None

        self.url_var = tk.StringVar()
        self.debug_var = tk.BooleanVar(value=False)
        self.headless_label = tk.Label(self, text="默认 headless=True（后台运行）")
        self.out_dir_var = tk.StringVar(value=str(_HERE / "outputs"))

        self._build()
        self._poll_queue()

    def _build(self) -> None:
        top = tk.Frame(self)
        top.pack(fill="x", padx=12, pady=12)

        tk.Label(top, text="输入网址（URL）:").pack(side="left")
        url_entry = tk.Entry(top, textvariable=self.url_var, width=70)
        url_entry.pack(side="left", padx=8)

        self.start_btn = tk.Button(top, text="开始爬取", command=self.on_start)
        self.start_btn.pack(side="left", padx=8)

        opt = tk.Frame(self)
        opt.pack(fill="x", padx=12, pady=(0, 10))
        tk.Label(opt, text="保存目录:").pack(side="left")
        out_entry = tk.Entry(opt, textvariable=self.out_dir_var, width=62)
        out_entry.pack(side="left", padx=8)
        tk.Button(
            opt, text="浏览...", command=self._choose_out_dir
        ).pack(side="left", padx=8)

        mid = tk.Frame(self)
        mid.pack(fill="x", padx=12, pady=(0, 10))

        self.headless_label.pack(anchor="w")

        tk.Checkbutton(mid, text="Debug（可见浏览器+更多日志）", variable=self.debug_var).pack(
            anchor="w"
        )

        self.log = ScrolledText(self, height=22, wrap="word")
        self.log.pack(fill="both", expand=True, padx=12, pady=0)

        bottom = tk.Frame(self)
        bottom.pack(fill="x", padx=12, pady=12)
        tk.Button(bottom, text="清空日志", command=lambda: self._append("\n--- cleared ---\n")).pack(
            side="left"
        )

    def _append(self, s: str) -> None:
        self.log.insert("end", s)
        self.log.see("end")

    def _choose_out_dir(self) -> None:
        d = filedialog.askdirectory()
        if d:
            self.out_dir_var.set(d)

    def _poll_queue(self) -> None:
        try:
            while True:
                line = self._q.get_nowait()
                self._append(line + "\n")
                self.update_idletasks()
        except queue.Empty:
            pass
        self.after(200, self._poll_queue)

    def on_start(self) -> None:
        url = normalize_url(self.url_var.get())
        if not url or not is_probably_http_url(url):
            messagebox.showerror("输入错误", "请输入一个有效的 http(s) URL。")
            return
        if self._worker and self._worker.is_alive():
            messagebox.showwarning("运行中", "已有爬取任务正在运行，请稍后再试。")
            return

        self.start_btn.configure(state="disabled")
        self._append(f"开始爬取：{url}\n")

        # Run crawler in background thread (so Tk UI stays responsive).
        self._worker = threading.Thread(target=self._run_subprocess, args=(url,), daemon=True)
        self._worker.start()

    def _run_subprocess(self, url: str) -> None:
        try:
            out_dir = self.out_dir_var.get().strip()
            if not out_dir:
                out_dir = str(_HERE / "outputs")
            crawler_root = _workspace_root / "robot_crawler"
            main_py = crawler_root / "main.py"
            if not main_py.exists():
                raise FileNotFoundError(f"未找到爬虫入口：{main_py}")
            cmd = [
                sys.executable,
                "-u",
                str(main_py),
                "--playwright",
                "--targets",
                "none",
                "--url",
                url,
                "--out-dir",
                out_dir,
                "--out-prefix",
                "ui_crawl",
            ]
            # If debug: pass --debug which turns headless=False.
            if self.debug_var.get():
                cmd.append("--debug")
            # Ensure working directory points to robot_crawler so imports/files behave consistently.
            cwd = str(crawler_root)

            self._q.put(f"[cmd] {' '.join(cmd)}")

            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )

            output_dir = None
            jsonl = None
            csv = None

            for line in proc.stdout:  # type: ignore[union-attr]
                s = line.rstrip("\n")
                self._q.put(s)

                if s.startswith("OUTPUT_DIR="):
                    output_dir = s.split("=", 1)[1].strip()
                elif s.startswith("JSONL="):
                    jsonl = s.split("=", 1)[1].strip()
                elif s.startswith("CSV="):
                    csv = s.split("=", 1)[1].strip()

            rc = proc.wait()
            if rc != 0:
                self._q.put(f"[error] crawler exited with code={rc}")
                messagebox.showerror("爬取失败", f"爬虫进程退出码：{rc}（看日志确认原因）")
                return

            # Show save paths.
            if not output_dir:
                output_dir = "（未能从输出中解析到目录，请查看日志）"
            msg = "爬取完成！\n"
            msg += f"保存目录：{output_dir}\n"
            if jsonl:
                msg += f"JSONL：{jsonl}\n"
            if csv:
                msg += f"CSV：{csv}\n"

            messagebox.showinfo("完成", msg)
        except Exception as e:
            messagebox.showerror("异常", f"UI子进程异常：{e}")
        finally:
            self.start_btn.configure(state="normal")


if __name__ == "__main__":
    # Headless server has no DISPLAY, Tkinter can't open a window.
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
        print(
            "检测到当前环境没有图形显示（$DISPLAY 未设置），无法启动 Tkinter 窗口。\n"
            "可选方案：\n"
            "1) 使用 Web 窗口版：python web_app.py （推荐，服务器可用）\n"
            "2) 使用虚拟显示：xvfb-run -a python ui_app.py\n"
        )
        raise SystemExit(2)
    app = CrawlerUI()
    app.mainloop()

