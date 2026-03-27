from __future__ import annotations

import re
import asyncio
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional, Sequence, Tuple, Union

from loguru import logger
from playwright.async_api import BrowserContext, Frame, Locator, Page

from robot_crawler.utils.keyword_utils import (
    CAPTCHA_KEYWORDS,
    MODAL_ACCEPT_KEYWORDS,
    DOWNLOAD_KEYWORDS,
    contains_any_keyword,
    looks_like_direct_download_url,
    looks_like_hosting_page_url,
    score_hosting_url,
    normalize_text,
)
from robot_crawler.utils.url_utils import ensure_absolute_url


ClickTarget = Union[Page, Frame]


@dataclass
class ClickOutcome:
    ok: bool
    opened_new_page: bool
    new_page: Optional[Page]
    resulting_url: Optional[str]
    error: Optional[str] = None


class BaseCrawler:
    """
    Base crawler with:
    - safe click (handles new tabs via context.expect_page)
    - auto accept modals
    - captcha detection
    - link extraction helpers
    """

    name: str = "base"

    def __init__(
        self,
        context: BrowserContext,
        *,
        debug: bool = False,
        max_clicks_per_page: int = 12,
        navigation_timeout_ms: int = 45000,
    ) -> None:
        self.context = context
        self.debug = debug
        self.max_clicks_per_page = max_clicks_per_page
        self.navigation_timeout_ms = navigation_timeout_ms

    async def wait_for_element(
        self,
        page_or_frame: ClickTarget,
        selector: str,
        *,
        timeout_ms: Optional[int] = None,
    ) -> bool:
        timeout = timeout_ms or self.navigation_timeout_ms
        try:
            await page_or_frame.locator(selector).first.wait_for(
                state="attached", timeout=timeout
            )
            return True
        except Exception:
            return False

    async def auto_accept_modals(self, page_or_frame: ClickTarget) -> None:
        """
        Best-effort "Agree/Accept" handler.
        If it's a true login wall / captcha, we will detect later.
        """
        try:
            candidates = page_or_frame.locator(
                'button, input[type="submit"], a, [role="button"]'
            )
            count = await candidates.count()
            max_try = min(count, 30)
            for i in range(max_try):
                el = candidates.nth(i)
                blob = ""
                try:
                    blob = " ".join(
                        [
                            (await el.inner_text(timeout=1200)).strip(),
                            (await el.get_attribute("aria-label") or "").strip(),
                            (await el.get_attribute("value") or "").strip(),
                            (await el.get_attribute("title") or "").strip(),
                        ]
                    )
                except Exception:
                    continue

                if not blob:
                    continue

                if contains_any_keyword(blob, MODAL_ACCEPT_KEYWORDS):
                    try:
                        logger.debug("Click accept modal candidate: {}", blob)
                        async with self.context.expect_page(timeout=1500) as p_info:
                            await el.click(timeout=3000)
                        new_page = await p_info.value
                        await new_page.wait_for_load_state("domcontentloaded", timeout=9000)
                        # If new page opened, we don't continue clicking in old page.
                        return
                    except Exception:
                        # Same-page click or expect_page timed out.
                        try:
                            await el.click(timeout=3000)
                        except Exception:
                            pass
        except Exception:
            return

    async def detect_captcha(self, page_or_frame: ClickTarget) -> bool:
        try:
            # Iframe-based captchas (reCAPTCHA / hCaptcha)
            if await page_or_frame.locator('iframe[src*="captcha" i], iframe[src*="recaptcha" i]').count() > 0:
                return True
        except Exception:
            pass

        # Text-based captcha hints
        try:
            body = await page_or_frame.locator("body").first.inner_text(timeout=5000)
        except Exception:
            body = ""
        blob = normalize_text(body)
        if any(normalize_text(k) in blob for k in ["captcha", "recaptcha", "human verification"]):
            return True

        return contains_any_keyword(str(getattr(page_or_frame, "url", "")), CAPTCHA_KEYWORDS)

    async def safe_click(
        self,
        page_or_frame: ClickTarget,
        locator: Locator,
        *,
        expect_new_tab: bool = True,
    ) -> ClickOutcome:
        """
        Click a locator and:
        - if it opens a new tab/window: capture it with context.expect_page()
        - otherwise: wait for domcontentloaded on current page best-effort
        """
        resulting_url: Optional[str] = None
        if hasattr(page_or_frame, "url"):
            resulting_url = getattr(page_or_frame, "url")

        # Ensure we try to expose real download links behind "click then wait".
        try:
            await asyncio.wait_for(self.auto_accept_modals(page_or_frame), timeout=12)
        except Exception:
            pass

        try:
            if expect_new_tab:
                async with self.context.expect_page(timeout=4000) as p_info:
                    await locator.click(timeout=8000)
                new_page = await p_info.value
                await new_page.wait_for_load_state(
                    "domcontentloaded", timeout=self.navigation_timeout_ms
                )
                return ClickOutcome(
                    ok=True,
                    opened_new_page=True,
                    new_page=new_page,
                    resulting_url=new_page.url,
                )
            else:
                raise RuntimeError("expect_new_tab disabled")
        except Exception as e:
            # Fallback: assume same-page navigation or just expands UI.
            try:
                await locator.click(timeout=8000)
            except Exception as e2:
                return ClickOutcome(
                    ok=False,
                    opened_new_page=False,
                    new_page=None,
                    resulting_url=resulting_url,
                    error=str(e2) or str(e),
                )

            try:
                if isinstance(page_or_frame, Page):
                    await page_or_frame.wait_for_load_state(
                        "domcontentloaded", timeout=9000
                    )
                    resulting_url = page_or_frame.url
            except Exception:
                pass

            return ClickOutcome(
                ok=True,
                opened_new_page=False,
                new_page=None,
                resulting_url=resulting_url,
            )

    async def extract_direct_download_links(
        self, page: Page, *, max_links: int = 80
    ) -> List[str]:
        """
        Extract likely download URLs:
        - direct file links (.zip/.tar.gz/...)
        - hosting pages (Hugging Face / Zenodo / Drive / etc.)
        """
        # On hosting pages like Hugging Face, there can be many links; scan more.
        if "huggingface.co" in (page.url or "").lower():
            max_links = max(max_links, 220)

        links: List[str] = []
        try:
            anchors = page.locator("a[href]")
            count = await anchors.count()
            max_try = min(count, max_links)
            for i in range(max_try):
                a = anchors.nth(i)
                href = await a.get_attribute("href")
                if not href:
                    continue
                full = ensure_absolute_url(href, page.url)
                if not full:
                    continue
                if looks_like_direct_download_url(full) or looks_like_hosting_page_url(full):
                    links.append(full)
        except Exception:
            return links
        # De-duplicate and prioritize best candidates.
        uniq = []
        seen = set()
        for u in links:
            if u in seen:
                continue
            seen.add(u)
            uniq.append(u)

        def _rank(u: str) -> tuple[int, int]:
            # direct file > hosting (but prefer best hosting over generic)
            if looks_like_direct_download_url(u):
                return (1000, 0)
            return (500 + score_hosting_url(u), 0)

        uniq.sort(key=_rank, reverse=True)
        return uniq[:10]

    async def list_keyword_click_candidates(
        self,
        page_or_frame: ClickTarget,
        *,
        keywords: Sequence[str] = DOWNLOAD_KEYWORDS,
        max_candidates: int = 20,
    ) -> List[Locator]:
        """
        Return a small set of clickable locators whose text/aria/value hints
        contain download/dataset/access keywords.
        """
        results: List[Locator] = []
        try:
            candidates = page_or_frame.locator(
                'a[href], button, [role="button"], input[type="button"], input[type="submit"], [onclick], [class*="btn" i], [class*="button" i]'
            )
            count = await candidates.count()
            max_try = min(count, 60)
            for i in range(max_try):
                if len(results) >= max_candidates:
                    break
                el = candidates.nth(i)
                blob = ""
                try:
                    blob = " ".join(
                        [
                            (await el.inner_text(timeout=1200)).strip(),
                            (await el.get_attribute("aria-label") or "").strip(),
                            (await el.get_attribute("value") or "").strip(),
                            (await el.get_attribute("title") or "").strip(),
                        ]
                    )
                except Exception:
                    blob = ""

                if not blob:
                    continue
                if contains_any_keyword(blob, keywords):
                    results.append(el)

            # Fallback for "visual button" blocks (e.g. "ACCESS ON HUGGING FACE")
            # that are rendered as text nodes inside non-semantic containers.
            if len(results) < max_candidates:
                kw_try = keywords[:10]
                for kw in kw_try:
                    if len(results) >= max_candidates:
                        break
                    try:
                        text_hits = page_or_frame.get_by_text(
                            re.compile(re.escape(kw), re.IGNORECASE)
                        )
                        hit_count = await text_hits.count()
                        for j in range(min(hit_count, 3)):
                            if len(results) >= max_candidates:
                                break
                            hit = text_hits.nth(j)
                            # Prefer nearest clickable ancestor; fallback to itself.
                            clickable = hit.locator(
                                'xpath=ancestor-or-self::*[self::a or self::button or @role="button" or @onclick or contains(translate(@class,"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz"),"button") or contains(translate(@class,"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz"),"btn")][1]'
                            ).first
                            try:
                                if await clickable.count() > 0:
                                    results.append(clickable)
                                else:
                                    results.append(hit)
                            except Exception:
                                results.append(hit)
                    except Exception:
                        continue
        except Exception:
            return results
        return results

    async def extract_page_text_for_scoring(self, page: Page) -> str:
        try:
            return await page.inner_text("body", timeout=8000)
        except Exception:
            try:
                return await page.content()
            except Exception:
                return ""

    async def extract_hf_dataset_urls_from_page(self, page: Page, *, limit: int = 5) -> List[str]:
        """
        Extract Hugging Face dataset repo URLs from raw HTML/text.
        This helps when the page renders a CTA without a plain <a href>.
        """
        try:
            html = await page.content()
        except Exception:
            html = ""
        if not html:
            try:
                html = await page.inner_text("body", timeout=4000)
            except Exception:
                html = ""

        if not html:
            return []

        # Full URLs
        found = re.findall(r"https?://huggingface\.co/datasets/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", html)
        # Sometimes appears as path-only.
        found += [
            "https://huggingface.co" + p
            for p in re.findall(r"(/datasets/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", html)
        ]

        uniq: List[str] = []
        seen = set()
        for u in found:
            if u in seen:
                continue
            seen.add(u)
            uniq.append(u)
            if len(uniq) >= limit:
                break
        return uniq

