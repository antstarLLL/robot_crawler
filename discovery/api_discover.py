from __future__ import annotations

import os
import re
import ssl
import urllib.request
from typing import List, Optional

import requests
from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from robot_crawler.core.catalog_models import CatalogEntry, make_entry_id
from robot_crawler.discovery.generic_parser import (
    collect_hosting_hints_from_text,
    collect_same_site_hub_links,
    extract_google_drive_file_id,
    extract_gs_uri,
    urls_include_archive_candidate,
)
from robot_crawler.discovery.hf_parser import build_catalog_entry_from_hf_url, is_hf_dataset_url
from robot_crawler.discovery.github_parser import build_catalog_entry_from_github_url
from robot_crawler.utils.url_utils import is_probably_http_url, normalize_url, normalize_url_identity


def _dedupe_urls_preserve(urls: List[str]) -> List[str]:
    seen: set[str] = set()
    out: List[str] = []
    for u in urls:
        u = (u or "").strip()
        if not u:
            continue
        k = normalize_url_identity(u)
        if k in seen:
            continue
        seen.add(k)
        out.append(u)
    return out


def _html_title(html: str) -> str:
    m = re.search(r"<title[^>]*>([^<]+)</title>", html or "", re.I | re.DOTALL)
    if not m:
        return ""
    return re.sub(r"\s+", " ", m.group(1)).strip()[:240]


def _lightweight_fetch_text(url: str, timeout: float = 30.0) -> str:
    """
    拉取页面 HTML：浏览器风格请求头 + 重试；失败时用 urllib 再试。
    若环境 SSL 拦截导致 handshake 失败，可设环境变量 ROBOT_CRAWLER_TLS_INSECURE=1（仅建议内网调试）。
    """
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    insecure = os.environ.get("ROBOT_CRAWLER_TLS_INSECURE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    limit = 500_000

    try:
        session = requests.Session()
        retry = Retry(
            total=4,
            connect=4,
            read=4,
            backoff_factor=0.4,
            status_forcelist=(429, 500, 502, 503, 504),
        )
        session.mount("https://", HTTPAdapter(max_retries=retry))
        session.mount("http://", HTTPAdapter(max_retries=retry))
        r = session.get(url, timeout=timeout, headers=headers, verify=not insecure)
        r.raise_for_status()
        if r.text and len(r.text.strip()) > 0:
            return r.text[:limit]
    except Exception as e:
        logger.warning("requests fetch failed {}: {}", url, e)

    try:
        ctx = ssl.create_default_context()
        if insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = resp.read()
        text = body.decode("utf-8", errors="replace")
        if text.strip():
            return text[:limit]
    except Exception as e2:
        logger.warning("urllib fetch fallback failed {}: {}", url, e2)
    return ""


def discover_entry_api(
    start_url: str,
    *,
    target_label: str = "api",
    hf_token: Optional[str] = None,
    github_token: Optional[str] = None,
    use_lightweight_http: bool = True,
) -> CatalogEntry:
    """
    无 Playwright：优先 HF/GitHub API；否则可选 requests 拉 HTML 再用 generic 提取候选链接。
    """
    url = normalize_url((start_url or "").strip())
    if not is_probably_http_url(url):
        return CatalogEntry(
            entry_id=make_entry_id(start_url or ""),
            target_name=target_label,
            source_url=start_url or "",
            fetch_status="Error",
            fetch_notes="Invalid URL",
        )

    if is_hf_dataset_url(url):
        return build_catalog_entry_from_hf_url(url, target_name=target_label, token=hf_token)

    low = url.lower()
    if "github.com" in low:
        return build_catalog_entry_from_github_url(url, target_name=target_label, token=github_token)

    gid = extract_google_drive_file_id(url)
    if gid:
        cands = [f"https://drive.google.com/file/d/{gid}/view"]
        return CatalogEntry(
            entry_id=make_entry_id(url),
            target_name=target_label,
            source_url=url,
            page_title="Google Drive",
            candidate_hosting_urls=cands,
            extra_metadata={"gdrive_file_id": gid},
            fetch_status="ok",
            fetch_notes="generic_parser drive id",
        )

    gs = extract_gs_uri(url)
    if gs:
        return CatalogEntry(
            entry_id=make_entry_id(url),
            target_name=target_label,
            source_url=url,
            page_title="GCS",
            candidate_hosting_urls=[gs],
            extra_metadata={"gs_uri": gs},
            fetch_status="ok",
            fetch_notes="generic_parser gs://",
        )

    hints: List[str] = []
    html = ""
    page_title_guess = ""
    expansion = ""

    if use_lightweight_http:
        html = _lightweight_fetch_text(url)
        page_title_guess = _html_title(html)
        hints = collect_hosting_hints_from_text(html, page_url=url)

    hints = _dedupe_urls_preserve(hints)
    hints = [h for h in hints if normalize_url_identity(h) != normalize_url_identity(url)]

    # 着陆页：无直链 / 无压缩包类 URL 时，沿同站高相关导航再抓一层（如 main → datasets）
    if use_lightweight_http and html and not urls_include_archive_candidate(hints):
        seeds = collect_same_site_hub_links(html, url, max_n=10)
        if seeds:
            visited = {normalize_url_identity(url)}
            merged = list(hints)
            for su in seeds:
                sid = normalize_url_identity(su)
                if sid in visited:
                    continue
                visited.add(sid)
                sub = _lightweight_fetch_text(su)
                if not sub:
                    continue
                merged.extend(collect_hosting_hints_from_text(sub, page_url=su))
            hints = _dedupe_urls_preserve(merged)
            hints = [h for h in hints if normalize_url_identity(h) != normalize_url_identity(url)]
            expansion = " + same-site hub depth-1"

    if not hints:
        hints = collect_hosting_hints_from_text(url, page_url=url)
        hints = _dedupe_urls_preserve(hints)
        hints = [h for h in hints if normalize_url_identity(h) != normalize_url_identity(url)]

    ok = bool(hints)
    notes = f"generic HTTP hints{expansion}".strip() if ok else "No API match and no extractable hosting hints"

    return CatalogEntry(
        entry_id=make_entry_id(url),
        target_name=target_label,
        source_url=url,
        page_title=page_title_guess,
        meta_description="",
        readme_text="",
        candidate_hosting_urls=hints,
        related_page_urls=[],
        fetch_status="ok" if ok else "Error",
        fetch_notes=notes,
    )


def discover_batch_api(
    urls: List[str],
    *,
    hf_token: Optional[str] = None,
    github_token: Optional[str] = None,
) -> List[CatalogEntry]:
    out: List[CatalogEntry] = []
    for u in urls:
        out.append(discover_entry_api(u, hf_token=hf_token, github_token=github_token))
    return out
