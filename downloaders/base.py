from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional


@dataclass
class DownloadOutcome:
    ok: bool
    local_path: str = ""
    bytes_downloaded: int = 0
    total_size: Optional[int] = None
    error: str = ""

ProgressCallback = Optional[Callable[[int, Optional[int]], Any]]


class BaseDownloader(ABC):
    """下载引擎抽象基类（开发文档 3.3）。"""

    @abstractmethod
    def run(self, target_url: str, dest_dir: Path, *, progress: ProgressCallback = None) -> DownloadOutcome:
        raise NotImplementedError
