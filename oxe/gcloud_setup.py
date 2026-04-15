"""
Google Cloud SDK / gsutil 环境检测与（可选）在 Debian/Ubuntu 上通过 apt 安装。
"""

from __future__ import annotations

import os
import shutil
import subprocess

from robot_crawler.oxe.gsutil_ops import find_gcloud, find_gsutil


def environment_report() -> str:
    gs = find_gsutil()
    gc = find_gcloud()
    lines = [
        f"PATH 中的 gsutil: {gs or '（无）'}",
        f"PATH 中的 gcloud: {gc or '（无）'}",
        "",
        "若尚未鉴权，请在终端执行：",
        "  gcloud auth login",
        "  gcloud config set project <你的项目ID>   # 如需",
        "",
        "Ubuntu/Debian 安装示例：",
        "  sudo apt-get update && sudo apt-get install -y google-cloud-cli",
        "",
        "安装后请确认 `gsutil version` 可用。",
    ]
    return "\n".join(lines)


def try_apt_install_google_cloud_cli() -> str:
    """
    仅在 root 且存在 apt-get 时尝试非交互安装；否则返回手动命令说明。
    """
    apt = shutil.which("apt-get")
    if not apt:
        return "未找到 apt-get。请按 environment_report() 中的链接用官方安装器安装 SDK。"

    if os.geteuid() != 0:
        return (
            "当前非 root，无法在程序内直接 apt 安装。请手动执行：\n"
            "  sudo apt-get update && sudo apt-get install -y google-cloud-cli\n"
        )
    try:
        subprocess.run([apt, "update"], check=True, timeout=600)
        subprocess.run(
            [apt, "install", "-y", "google-cloud-cli"],
            check=True,
            timeout=3600,
        )
        return "apt 安装 google-cloud-cli 已完成。请重新检查 gsutil。"
    except Exception as e:
        return f"apt 安装失败：{e}"
