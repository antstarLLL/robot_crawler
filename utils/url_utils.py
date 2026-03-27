from __future__ import annotations

from urllib.parse import urljoin, urlparse


def normalize_url(url: str) -> str:
    return (url or "").strip()


def is_probably_http_url(url: str) -> bool:
    try:
        p = urlparse(url or "")
        return p.scheme in {"http", "https"} and bool(p.netloc)
    except Exception:
        return False


def ensure_absolute_url(href: str, base_url: str) -> str:
    href = normalize_url(href)
    base_url = normalize_url(base_url)
    if not href:
        return href
    if href.startswith("#"):
        return base_url
    if href.startswith("javascript:"):
        return ""
    return urljoin(base_url, href)

