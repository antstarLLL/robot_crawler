from __future__ import annotations

import html as html_stdlib
import re
from typing import List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup

from robot_crawler.utils.url_utils import normalize_url_identity

_DRIVE_FILE_PATTERNS = [
    re.compile(r"drive\.google\.com/file/d/([a-zA-Z0-9_-]+)", re.I),
    re.compile(r"drive\.google\.com/open\?id=([a-zA-Z0-9_-]+)", re.I),
    re.compile(r"googledrive\.com/host/([a-zA-Z0-9_-]+)", re.I),
]

_GS_PATTERN = re.compile(r"\bgs://[a-zA-Z0-9_.-]+(?:/[a-zA-Z0-9_./-]*)?\b")

# 标题/区块语义：表示“下载、数据集、资源”等（不依赖链接域名）
_SECTION_HEADING_RE = re.compile(
    r"(download|downloads|dataset|datasets|数据(\s*集)?|获取数据|下载数据|下载地址|下载链接|网盘|磁力|"
    r"attachment|attachments|checkpoint|checkpoints|模型权重|"
    r"assets?|releases?|文件|安装包|resources?)",
    re.I,
)

# <a> 上 class / id / data-* 等是否像下载入口
_ATTR_MARKERS = re.compile(
    r"(^|[\s_-])(download|dataset|asset|attachment|file|release|resource|"
    r"data-file|btn-download|direct-link|zip| tarball)(\b|[\s_-])",
    re.I,
)

# 锚文本 / title / aria-label 是否像文件或下载动作
_LINK_TEXT_HINT_RE = re.compile(
    r"\b(download|\.zip|\.tar| tarball|压缩|数据集|checkpoint|checkpoints|"
    r"raw|releases?|attachment)\b",
    re.I,
)

_H_TAG = re.compile(r"^h[1-6]$", re.I)

# 路径级启发：任何主机上像数据/压缩包的路径（结构信号，非域名白名单）
_ARCHIVE_SUFFIXES: Tuple[str, ...] = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tar.zst",
    ".zip",
    ".tgz",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
    ".7z",
    ".rar",
    ".jsonl",
    ".json",
    ".h5",
    ".hdf5",
    ".pt",
    ".pth",
    ".npz",
    ".csv",
    ".parquet",
    ".ckpt",
    ".safetensors",
    ".bin",
    ".npy",
    ".sqlite",
    ".db",
)


def extract_google_drive_file_id(url: str) -> Optional[str]:
    s = (url or "").strip()
    if not s:
        return None
    for pat in _DRIVE_FILE_PATTERNS:
        m = pat.search(s)
        if m:
            return m.group(1)
    try:
        if "drive.google.com" in s.lower() and "id=" in s:
            q = parse_qs(urlparse(s).query)
            ids = q.get("id") or []
            if ids:
                return ids[0]
    except Exception:
        pass
    return None


def extract_gs_uri(text: str) -> Optional[str]:
    m = _GS_PATTERN.search(text or "")
    return m.group(0) if m else None


def _path_looks_like_data_or_archive(u: str) -> bool:
    try:
        path = urlparse(u).path.lower()
    except Exception:
        return False
    for suf in _ARCHIVE_SUFFIXES:
        if path.endswith(suf):
            return True
    return False


def _looks_like_html_fragment(text: str) -> bool:
    t = (text or "").lstrip()[:4000].lower()
    if "<html" in t or "<!doctype" in t or "<body" in t:
        return True
    if "<a " in t and "href=" in t:
        return True
    if "<link " in t and "href=" in t:
        return True
    return False


def _heading_level(tag) -> Optional[int]:
    name = getattr(tag, "name", None) or ""
    if not _H_TAG.match(name):
        return None
    try:
        return int(name[1])
    except (ValueError, IndexError):
        return None


def _attrs_marker_blob(tag) -> str:
    parts: List[str] = []
    for k, v in getattr(tag, "attrs", {}).items():
        if k == "href":
            continue
        if isinstance(v, list):
            v = " ".join(str(x) for x in v)
        parts.append(f"{k}={v}")
    return " ".join(parts).lower()


def _anchor_attributes_indicate_download(tag) -> bool:
    return bool(_ATTR_MARKERS.search(_attrs_marker_blob(tag)))


def _anchor_text_suggests_file(tag) -> bool:
    parts: List[str] = [tag.get_text(" ", strip=True)]
    for attr in ("title", "aria-label"):
        v = tag.get(attr)
        if v:
            parts.append(str(v))
    blob = " | ".join(p for p in parts if p)
    return bool(_LINK_TEXT_HINT_RE.search(blob)) if blob else False


def _resolve_base_url(soup: BeautifulSoup, page_url: str) -> str:
    base = (page_url or "").strip()
    try:
        base_tag = soup.find("base", href=True)
        if base_tag and base:
            return urljoin(base, base_tag["href"].strip())
    except Exception:
        pass
    return base


_STATIC_PATH_SUFFIXES: Tuple[str, ...] = (
    ".css",
    ".js",
    ".mjs",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".map",
    ".pdf",
)

_HUB_SCORE_KEYS: Tuple[str, ...] = (
    "dataset",
    "datasets",
    "download",
    "data",
    "benchmark",
    "resource",
    "docs",
    "documentation",
    "paper",
    "code",
    "release",
    "assets",
    "notebook",
    "gallery",
    "example",
    "tutorial",
)


def _abs_http_url(href: str, base_for_join: str) -> Optional[str]:
    href = (href or "").strip()
    if not href or href.startswith("#") or href.lower().startswith(("javascript:", "mailto:", "tel:")):
        return None
    u = urljoin(base_for_join, href) if base_for_join else href
    if not u.startswith("http://") and not u.startswith("https://"):
        return None
    return u.rstrip(").,;]")


def _hub_link_score(path: str, link_text: str) -> int:
    pl = (path or "").lower()
    lt = (link_text or "").lower()
    s = 0
    for i, kw in enumerate(_HUB_SCORE_KEYS):
        if kw in pl or kw in lt:
            s += len(_HUB_SCORE_KEYS) - i
    return s


def collect_same_site_hub_links(html: str, page_url: str, max_n: int = 12) -> List[str]:
    """
    着陆页导航：收集与当前页同主机的内链（排除静态资源后缀），按路径/锚文本与数据集相关的启发式排序。
    用于首页无「Download」区块时仍能找到 /datasets 等内容页。
    """
    page_url = (page_url or "").strip()
    if not page_url or not html:
        return []
    try:
        base_p = urlparse(page_url)
        netloc = (base_p.netloc or "").lower()
        if not netloc:
            return []
    except Exception:
        return []

    self_id = normalize_url_identity(page_url)
    soup = BeautifulSoup(html, "html.parser")
    base_href = _resolve_base_url(soup, page_url)

    scored: List[Tuple[int, str]] = []
    for a in soup.find_all("a", href=True):
        u = _abs_http_url(a["href"], base_href)
        if not u:
            continue
        try:
            pu = urlparse(u)
        except Exception:
            continue
        if (pu.netloc or "").lower() != netloc:
            continue
        if normalize_url_identity(u) == self_id:
            continue
        path = pu.path or "/"
        pl = path.lower()
        if any(pl.endswith(ext) for ext in _STATIC_PATH_SUFFIXES):
            continue
        txt = a.get_text(" ", strip=True)
        sc = _hub_link_score(path, txt)
        scored.append((sc, u))

    high = [(sc, u) for sc, u in scored if sc > 0]
    low = [(sc, u) for sc, u in scored if sc == 0]
    ordered_pairs = sorted(high, key=lambda x: (-x[0], x[1])) + sorted(low, key=lambda x: x[1])

    out: List[str] = []
    seen: set[str] = set()
    for _, u in ordered_pairs:
        uid = normalize_url_identity(u)
        if uid in seen:
            continue
        seen.add(uid)
        out.append(u)
        if len(out) >= max_n:
            break
    return out


def _is_p2p_download_href(href: str) -> bool:
    h = (href or "").strip().lower()
    return h.startswith(("magnet:", "ed2k:", "thunder:", "ftp://"))


def urls_include_archive_candidate(urls: List[str]) -> bool:
    """列表中是否含有可视为下载目标的链接（归档路径 http(s)、磁力等）。"""
    for u in urls or []:
        if not u:
            continue
        if _path_looks_like_data_or_archive(u):
            return True
        if _is_p2p_download_href(u):
            return True
    return False


def collect_urls_from_html_dom(html: str, page_url: str) -> List[str]:
    """
    扫描 HTML DOM（非按域名白名单）：
    - 带 download / rel=attachment|enclosure 的链接
    - 处于「下载/数据集」等标题下文块内的所有外链
    - class/id/data-* 等标识像资源入口的 <a>
    - 锚文本或路径像数据文件的链接
    """
    soup = BeautifulSoup(html or "", "html.parser")
    base = _resolve_base_url(soup, page_url)
    if not base:
        base = page_url.strip()

    seen: set[str] = set()
    ordered: List[str] = []

    def take(u: Optional[str]) -> None:
        if not u or u in seen:
            return
        seen.add(u)
        ordered.append(u)

    # 1) 浏览器原生「下载」语义
    for a in soup.find_all("a", href=True):
        if a.get("download") is not None:
            take(_abs_http_url(a["href"], base))
        rel = " ".join(a.get("rel") or []).lower()
        if "attachment" in rel or "enclosure" in rel:
            take(_abs_http_url(a["href"], base))

    for link in soup.find_all("link", href=True):
        rel = " ".join(link.get("rel") or []).lower()
        if "enclosure" in rel or (
            "alternate" in rel and "application/" in (link.get("type") or "").lower()
        ):
            take(_abs_http_url(link["href"], base))

    # 2) 标题区块：标题文案匹配后，后续同级节点直到下一个同级或更高级标题
    for h in soup.find_all(_H_TAG):
        lvl = _heading_level(h)
        if lvl is None:
            continue
        if not _SECTION_HEADING_RE.search(h.get_text(" ", strip=True)):
            continue
        for sib in h.find_next_siblings():
            sib_lvl = _heading_level(sib)
            if sib_lvl is not None and sib_lvl <= lvl:
                break
            if getattr(sib, "name", None) == "a" and sib.get("href"):
                take(_abs_http_url(sib["href"], base))
                continue
            if hasattr(sib, "find_all"):
                for a in sib.find_all("a", href=True):
                    take(_abs_http_url(a["href"], base))

    # 3) 带资源类标识的属性
    for a in soup.find_all("a", href=True):
        if _anchor_attributes_indicate_download(a):
            take(_abs_http_url(a["href"], base))

    # 4) 锚文本 / 可访问名像文件或下载
    for a in soup.find_all("a", href=True):
        if _anchor_text_suggests_file(a):
            take(_abs_http_url(a["href"], base))

    # 5) 路径像常见数据/压缩包后缀（任意主机）
    for a in soup.find_all("a", href=True):
        u = _abs_http_url(a["href"], base)
        if u and _path_looks_like_data_or_archive(u):
            take(u)

    # 6) type 暗示二进制分发
    for a in soup.find_all("a", href=True):
        typ = (a.get("type") or "").lower()
        if typ.startswith("application/octet-stream") or typ in ("application/zip", "application/x-zip-compressed"):
            take(_abs_http_url(a["href"], base))

    # 7) 磁力 / ed2k / 迅雷等（国内资源站常见，href 非 http）
    for a in soup.find_all("a", href=True):
        raw_h = html_stdlib.unescape((a.get("href") or "").strip())
        if _is_p2p_download_href(raw_h):
            take(raw_h)

    return ordered[:120]


def collect_href_archive_urls_from_html_source(html: str, page_url: str) -> List[str]:
    """
    不依赖 BeautifulSoup 树：直接从 HTML 源码匹配 href=，筛出路径像归档/数据文件的链接。
    兼容解析器对页面结构理解不一致或 DOM 异常的情况。
    """
    base = (page_url or "").strip()
    if not (html or "").strip() or not base:
        return []
    seen: set[str] = set()
    out: List[str] = []
    for m in re.finditer(r'href\s*=\s*["\']([^"\']+)["\']', html, re.I):
        href = html_stdlib.unescape((m.group(1) or "").strip())
        if not href or href.startswith("#") or href.lower().startswith(("javascript:", "mailto:", "tel:")):
            continue
        try:
            u = urljoin(base, href)
        except Exception:
            continue
        if not u.startswith("http"):
            continue
        if _path_looks_like_data_or_archive(u) and u not in seen:
            seen.add(u)
            out.append(u)
    return out


_P2P_HREF_RE = re.compile(
    r'href\s*=\s*["\']((?:magnet|ed2k|thunder):[^"\']+)["\']',
    re.I,
)


def collect_p2p_hrefs_from_html_source(html: str) -> List[str]:
    """从 HTML 源码中匹配 magnet / ed2k / thunder 的 href（不依赖 DOM 树）。"""
    seen: set[str] = set()
    out: List[str] = []
    for m in _P2P_HREF_RE.finditer(html or ""):
        u = html_stdlib.unescape(m.group(1).strip())
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def collect_markdown_inline_urls_with_archive(text: str, base_for_join: str) -> List[str]:
    """[text](https://...zip) 等形式，用于部分静态页或混排内容。"""
    base = (base_for_join or "").strip()
    seen: set[str] = set()
    out: List[str] = []
    for m in re.finditer(r"\[[^\]]*\]\((https?://[^)\s\"'<>]+)\)", text or ""):
        u = html_stdlib.unescape(m.group(1).strip().rstrip(").,;]"))
        u2 = urljoin(base, u) if base and not u.startswith("http") else u
        if u2.startswith("http") and _path_looks_like_data_or_archive(u2) and u2 not in seen:
            seen.add(u2)
            out.append(u2)
    return out


def _regex_http_urls_with_archive_path(text: str, base_for_join: str) -> List[str]:
    """纯文本/HTML 字符串中的裸 URL，仅当路径像归档文件时收录（补 DOM 漏网）。"""
    out: List[str] = []
    seen: set[str] = set()
    for m in re.findall(r"https?://[^\s\"'<>]+", text or ""):
        u = m.rstrip(").,;]")
        u2 = urljoin(base_for_join, u) if base_for_join else u
        if u2.startswith("http") and _path_looks_like_data_or_archive(u2) and u2 not in seen:
            seen.add(u2)
            out.append(u2)
    return out


def collect_hosting_hints_from_text(text: str, page_url: Optional[str] = None) -> List[str]:
    """
    从页面 HTML 或纯文本中提取候选下载/资源 URL。
    HTML 时以 DOM 结构与语义为主；不按域名白名单筛选。
    `page_url` 用于解析相对链接，应与抓取该 HTML 时的页面 URL 一致。
    """
    raw = text or ""
    page_url = (page_url or "").strip()

    seen: set[str] = set()
    ordered: List[str] = []

    def add(u: str) -> None:
        u = u.strip().rstrip(").,;]")
        if not u or u in seen:
            return
        seen.add(u)
        ordered.append(u)

    gs = extract_gs_uri(raw)
    if gs:
        add(gs)

    if _looks_like_html_fragment(raw) and page_url:
        for u in collect_urls_from_html_dom(raw, page_url):
            add(u)
        for u in collect_href_archive_urls_from_html_source(raw, page_url):
            add(u)
        for u in collect_p2p_hrefs_from_html_source(raw):
            add(u)
        for u in _regex_http_urls_with_archive_path(raw, page_url):
            add(u)
        for u in collect_markdown_inline_urls_with_archive(raw, page_url):
            add(u)
    else:
        # 非 HTML：仅路径像数据文件的 http(s)（例如 JSON 配置里的直链），仍非域名列表
        b = page_url or raw
        for u in _regex_http_urls_with_archive_path(raw, b):
            add(u)
        for u in collect_markdown_inline_urls_with_archive(raw, b):
            add(u)

    return ordered[:120]
