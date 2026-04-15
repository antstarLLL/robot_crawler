from __future__ import annotations

from urllib.parse import urljoin, urlparse, urlunparse


def normalize_url(url: str) -> str:
    return (url or "").strip()


def is_non_web_navigation_uri(url: str) -> bool:
    """
    无法用浏览器地址栏正常导航打开的「资源型」协议（磁力/ed2k/迅雷等）。
    Playwright 的 page.goto 对此类 URI 会失败，需单独处理。
    """
    u = (url or "").strip().lower()
    return u.startswith(("magnet:", "ed2k:", "thunder:"))


def is_probably_http_url(url: str) -> bool:
    try:
        p = urlparse(url or "")
        return p.scheme in {"http", "https"} and bool(p.netloc)
    except Exception:
        return False


def normalize_url_identity(url: str) -> str:
    """
    去重/比对用：忽略 fragment；scheme、host 小写；路径去掉尾随斜杠（根路径保留为 /）。
    保留 query（少数站点用查询区分资源）。
    """
    u = (url or "").strip()
    if not u:
        return ""
    p = urlparse(u)
    scheme = (p.scheme or "http").lower()
    netloc = (p.netloc or "").lower()
    path = p.path or ""
    if path != "/":
        path = path.rstrip("/")
    return urlunparse((scheme, netloc, path, "", p.query or "", ""))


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

