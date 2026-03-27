from __future__ import annotations

import re
from typing import List, Set
from urllib.parse import urlparse

from loguru import logger
from playwright.async_api import BrowserContext, Page

from robot_crawler.core.catalog_models import CatalogEntry, make_entry_id
from robot_crawler.crawlers.base import BaseCrawler
from robot_crawler.utils.keyword_utils import looks_like_hosting_page_url, looks_like_direct_download_url
from robot_crawler.utils.url_utils import ensure_absolute_url


_README_MAX_CHARS = 120_000


async def _meta_content(page: Page, selector: str) -> str:
    try:
        loc = page.locator(selector).first
        if await loc.count() > 0:
            v = await loc.get_attribute("content")
            return (v or "").strip()
    except Exception:
        pass
    return ""


async def _readme_block(page: Page) -> str:
    selectors = [
        "article",
        '[role="main"]',
        "main",
        ".markdown-body",
        "#readme",
        '[data-testid="readme"]',
    ]
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="attached", timeout=4000)
            text = await loc.inner_text(timeout=8000)
            if text and len(text.strip()) > 80:
                return text.strip()[:_README_MAX_CHARS]
        except Exception:
            continue
    try:
        body = await page.locator("body").inner_text(timeout=8000)
        return (body or "").strip()[:_README_MAX_CHARS]
    except Exception:
        return ""


async def _collect_links(page: Page, base_url: str) -> List[str]:
    out: List[str] = []
    try:
        anchors = page.locator("a[href]")
        n = await anchors.count()
        for i in range(min(n, 400)):
            href = await anchors.nth(i).get_attribute("href")
            if not href:
                continue
            full = ensure_absolute_url(href, base_url)
            if full and full.startswith("http"):
                out.append(full.split("#")[0])
    except Exception:
        pass
    return out


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower()
    except Exception:
        return ""


def _filter_related(same_host: str, links: List[str], start_url: str) -> List[str]:
    hints = re.compile(
        r"(dataset|datasets|download|data|paper|github|huggingface|zenodo|drive\.google)",
        re.I,
    )
    seen: Set[str] = set()
    out: List[str] = []
    for u in links:
        if u == start_url or u in seen:
            continue
        if _host(u) != same_host:
            continue
        path = urlparse(u).path or ""
        if hints.search(path) or hints.search(u):
            seen.add(u)
            out.append(u)
        if len(out) >= 40:
            break
    return out


def _filter_hosting(links: List[str]) -> List[str]:
    seen: Set[str] = set()
    out: List[str] = []
    for u in links:
        if not u or u in seen:
            continue
        if looks_like_direct_download_url(u) or looks_like_hosting_page_url(u):
            seen.add(u)
            out.append(u)
        if len(out) >= 30:
            break
    return out


async def discover_dataset_page(
    context: BrowserContext,
    *,
    start_url: str,
    target_name: str,
    navigation_timeout_ms: int,
) -> CatalogEntry:
    entry_id = make_entry_id(start_url)
    page = await context.new_page()
    extra: dict = {}

    try:
        # HF pages may hang on domcontentloaded in headless environments.
        # Strategy:
        # 1) normal domcontentloaded
        # 2) fallback to "commit" and continue best-effort
        try:
            await page.goto(start_url, wait_until="domcontentloaded", timeout=navigation_timeout_ms)
        except Exception as e1:
            host = _host(start_url)
            if "huggingface.co" in host:
                logger.warning("HF domcontentloaded timeout; fallback to commit: {}", e1)
                await page.goto(start_url, wait_until="commit", timeout=max(15000, navigation_timeout_ms // 2))
            else:
                raise
        title = ""
        try:
            title = (await page.title()) or ""
        except Exception:
            title = ""

        meta_desc = await _meta_content(page, 'meta[name="description"]')
        og_title = await _meta_content(page, 'meta[property="og:title"]')
        og_desc = await _meta_content(page, 'meta[property="og:description"]')

        crawler = BaseCrawler(context, navigation_timeout_ms=navigation_timeout_ms)
        await crawler.auto_accept_modals(page)

        readme = await _readme_block(page)
        links = await _collect_links(page, page.url)
        same = _host(page.url)
        related = _filter_related(same, links, start_url) if same else []
        hosting = _filter_hosting(links)

        try:
            h1 = await page.locator("h1").first.inner_text(timeout=3000)
            extra["h1"] = (h1 or "").strip()[:500]
        except Exception:
            pass
        extra["og_title"] = og_title
        extra["og_description"] = og_desc
        extra["final_url"] = page.url

        entry = CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=start_url,
            page_title=title.strip()[:500],
            meta_description=meta_desc[:2000],
            readme_text=readme,
            extra_metadata=extra,
            candidate_hosting_urls=hosting,
            related_page_urls=related,
            fetch_status="ok",
            fetch_notes="",
        )
        # HF API fallback enrichment when page text is sparse.
        if "huggingface.co" in _host(start_url) and len((entry.readme_text or "").strip()) < 80:
            _enrich_from_hf_api(entry)
        return entry
    except Exception as e:
        logger.warning("discovery failed for {}: {}", start_url, e)
        entry = CatalogEntry(
            entry_id=entry_id,
            target_name=target_name,
            source_url=start_url,
            fetch_status="Error",
            fetch_notes=str(e)[:2000],
        )
        # Even when browser fails, HF page can still be resolved via API.
        if "huggingface.co" in _host(start_url):
            ok = _enrich_from_hf_api(entry)
            if ok:
                entry.fetch_status = "ok"
                entry.fetch_notes = "Recovered by Hugging Face API fallback after browser timeout"
        return entry
    finally:
        try:
            await page.close()
        except Exception:
            pass


def _extract_hf_dataset_repo_id(url: str) -> str:
    """
    https://huggingface.co/datasets/{org}/{repo} -> {org}/{repo}
    """
    try:
        p = urlparse(url)
        parts = [x for x in (p.path or "").split("/") if x]
        if len(parts) >= 3 and parts[0] == "datasets":
            return f"{parts[1]}/{parts[2]}"
    except Exception:
        pass
    return ""


def _enrich_from_hf_api(entry: CatalogEntry) -> bool:
    repo_id = _extract_hf_dataset_repo_id(entry.source_url)
    if not repo_id:
        return False
    try:
        from huggingface_hub import HfApi, hf_hub_download

        api = HfApi()
        info = api.dataset_info(repo_id=repo_id)
        entry.page_title = entry.page_title or repo_id
        entry.meta_description = entry.meta_description or (getattr(info, "description", "") or "")[:2000]

        # Add compact metadata hints shown in catalog.
        entry.extra_metadata = entry.extra_metadata or {}
        entry.extra_metadata["hf_repo_id"] = repo_id
        entry.extra_metadata["hf_private"] = bool(getattr(info, "private", False))
        tags = getattr(info, "tags", None)
        if tags:
            entry.extra_metadata["hf_tags"] = tags[:30]
        siblings = getattr(info, "siblings", None) or []
        entry.extra_metadata["hf_num_files"] = len(siblings)

        # README fallback
        try:
            readme_path = hf_hub_download(repo_id=repo_id, repo_type="dataset", filename="README.md")
            txt = ""
            try:
                from pathlib import Path

                txt = Path(readme_path).read_text(encoding="utf-8", errors="ignore")
            except Exception:
                txt = ""
            if txt:
                entry.readme_text = (entry.readme_text or txt)[:_README_MAX_CHARS]
        except Exception:
            pass

        # Candidate hosting URL should include canonical dataset page.
        canonical = f"https://huggingface.co/datasets/{repo_id}"
        if canonical not in entry.candidate_hosting_urls:
            entry.candidate_hosting_urls.insert(0, canonical)
        return True
    except Exception as e:
        logger.warning("HF API fallback failed for {}: {}", repo_id, e)
        return False
