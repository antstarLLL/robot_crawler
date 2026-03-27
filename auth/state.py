from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class AuthState:
    """
    Matches "身份验证文件 / Authentication State" in the architecture diagram.
    This is Playwright's storage_state json file (cookies/localStorage).
    """

    storage_state_path: Optional[str] = None

    def resolved(self) -> Optional[str]:
        if not self.storage_state_path:
            return None
        p = Path(self.storage_state_path)
        return str(p) if p.exists() else None

