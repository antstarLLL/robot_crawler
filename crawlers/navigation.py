from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Set, Tuple

from loguru import logger
from playwright.async_api import Locator, Page

from robot_crawler.crawlers.base import BaseCrawler, ClickTarget
from robot_crawler.utils.keyword_utils import (
    looks_like_direct_download_url,
    looks_like_hosting_page_url,
    is_generic_hosting_home,
    is_high_confidence_hosting_target,
)
from robot_crawler.utils.url_utils import ensure_absolute_url


@dataclass
class CrawlResult:
    target_name: str
    source_url: str
    jump_path: List[str]
    final_download_url: Optional[str]
    status: str
    notes: str = ""


class NavigationLogic:
    def __init__(self, crawler: BaseCrawler, *, max_depth: int = 3) -> None:
        self.crawler = crawler
        self.max_depth = max_depth
        self.visited_states: Set[Tuple[str, int]] = set()

    async def trace_download_path(self, start_url: str) -> CrawlResult:
        self.visited_states.clear()
        jump_path = [start_url]

        # We need a fresh page for the start URL to avoid cross-test DOM pollution.
        start_page = await self.crawler.context.new_page()
        try:
            logger.info("Navigating to start_url: {}", start_url)
            await start_page.goto(start_url, wait_until="domcontentloaded", timeout=self.crawler.navigation_timeout_ms)
            logger.info("Start URL loaded (domcontentloaded): {}", start_url)
        except Exception as e:
            logger.warning("Failed to load start_url {}: {}", start_url, e)
            return CrawlResult(
                target_name=self.crawler.name,
                source_url=start_url,
                jump_path=jump_path,
                final_download_url=None,
                status="Error",
                notes=f"Failed to load start_url: {e}",
            )

        try:
            logger.info("Enter DFS: url={}, depth=0", start_url)
            result = await self._dfs(page=start_page, current_url=start_url, depth=0, path=jump_path)
            return result
        finally:
            try:
                await start_page.close()
            except Exception:
                pass

    async def _extract_direct_downloads_from_frames(
        self, page: Page, *, max_links: int = 50
    ) -> List[str]:
        """
        Extract direct download links not only from main DOM,
        but also from nested iframes (deep interaction use-case).
        """
        links: List[str] = []
        try:
            # Main document
            links.extend(await self.crawler.extract_direct_download_links(page, max_links=max_links))
        except Exception:
            pass

        if not getattr(self.crawler, "iframe_deep_interaction", False):
            return links

        try:
            for fr in page.frames:
                if fr == page.main_frame:
                    continue
                anchors = fr.locator("a[href]")
                count = await anchors.count()
                max_try = min(count, 40)
                for i in range(max_try):
                    a = anchors.nth(i)
                    href = await a.get_attribute("href")
                    if not href:
                        continue
                    full = ensure_absolute_url(href, page.url)
                    if full and looks_like_direct_download_url(full):
                        links.append(full)
                        if len(links) >= 8:
                            return links
        except Exception:
            return links
        return links

    async def _dfs(self, *, page: Page, current_url: str, depth: int, path: List[str]) -> CrawlResult:
        logger.info("DFS step: depth={}, url={}", depth, current_url)
        # If we already landed on a known hosting page, consider it a success.
        if looks_like_hosting_page_url(current_url) and not is_generic_hosting_home(current_url):
            return CrawlResult(
                target_name=self.crawler.name,
                source_url=path[0],
                jump_path=path,
                final_download_url=current_url,
                status="FoundHostingPage",
                notes="Hosting page URL matched",
            )
        state = (current_url, depth)
        if state in self.visited_states:
            return CrawlResult(
                target_name=self.crawler.name,
                source_url=path[0],
                jump_path=path,
                final_download_url=None,
                status="KeywordNotFound",
                notes="Visited state repeat",
            )
        self.visited_states.add(state)

        # Always best-effort accept any agreements before parsing.
        try:
            logger.info("DFS: auto_accept_modals...")
            await self.crawler.auto_accept_modals(page)
            logger.info("DFS: auto_accept_modals done.")
        except Exception as e:
            logger.warning("DFS: auto_accept_modals error: {}", e)

        logger.info("DFS: detect_captcha...")
        if await self.crawler.detect_captcha(page):
            return CrawlResult(
                target_name=self.crawler.name,
                source_url=path[0],
                jump_path=path,
                final_download_url=None,
                status="Manual_Intervention_Required",
                notes="Captcha detected",
            )
        logger.info("DFS: captcha not detected.")

        # Heuristic: sometimes the real target is embedded in page HTML/text
        # even if not exposed as a normal <a href> yet.
        try:
            hf_urls = await self.crawler.extract_hf_dataset_urls_from_page(page)
        except Exception:
            hf_urls = []
        if hf_urls:
            logger.info("DFS: extracted HF dataset url from page text: {}", hf_urls[0])
            return CrawlResult(
                target_name=self.crawler.name,
                source_url=path[0],
                jump_path=path + [hf_urls[0]],
                final_download_url=hf_urls[0],
                status="FoundHostingPage",
                notes="Hugging Face dataset URL extracted from page text",
            )

        try:
            logger.info("DFS: extract_direct_downloads_from_frames...")
            direct_links = await self._extract_direct_downloads_from_frames(page)
        except Exception:
            direct_links = []

        if direct_links:
            # Only stop early if we found a high-confidence final target.
            confident = [
                u
                for u in direct_links
                if looks_like_direct_download_url(u) or is_high_confidence_hosting_target(u)
            ]
            # Also remove generic hosting home pages unless it's a direct file.
            confident = [
                u for u in confident if looks_like_direct_download_url(u) or not is_generic_hosting_home(u)
            ]

            if confident:
                chosen = confident[0]
                return CrawlResult(
                    target_name=self.crawler.name,
                    source_url=path[0],
                    jump_path=path,
                    final_download_url=chosen,
                    status="FoundDirectDownload" if looks_like_direct_download_url(chosen) else "FoundHostingPage",
                    notes="Direct file or hosting link found",
                )

            # Only weak/generic hosting links found; do NOT stop early.
            # Continue with click-based exploration to trigger the real download/hosting page.
            logger.info("DFS: only weak/generic links found; continue clicking (sample={})", direct_links[0])

        if depth >= self.max_depth:
            return CrawlResult(
                target_name=self.crawler.name,
                source_url=path[0],
                jump_path=path,
                final_download_url=None,
                status="KeywordNotFound",
                notes="Max depth reached without direct link",
            )

        # Collect candidate click targets (main doc + optionally iframe)
        click_sources: List[Tuple[ClickTarget, List[Locator]]] = []
        try:
            logger.info("DFS: list_keyword_click_candidates (main)...")
            main_candidates = await self.crawler.list_keyword_click_candidates(page)
            if main_candidates:
                click_sources.append((page, main_candidates))
        except Exception:
            pass

        if getattr(self.crawler, "iframe_deep_interaction", False):
            try:
                for fr in page.frames:
                    if fr == page.main_frame:
                        continue
                    frame_candidates = await self.crawler.list_keyword_click_candidates(fr)
                    if frame_candidates:
                        click_sources.append((fr, frame_candidates))
            except Exception:
                pass

        if not click_sources:
            return CrawlResult(
                target_name=self.crawler.name,
                source_url=path[0],
                jump_path=path,
                final_download_url=None,
                status="KeywordNotFound",
                notes="No click candidates",
            )

        logger.info("DFS: got {} click_sources.", len(click_sources))
        clicks_tried = 0
        for src, candidates in click_sources:
            for loc in candidates:
                if clicks_tried >= self.crawler.max_clicks_per_page:
                    break
                clicks_tried += 1
                logger.info("DFS: try click {}/{}", clicks_tried, self.crawler.max_clicks_per_page)

                try:
                    outcome = await self.crawler.safe_click(src, loc, expect_new_tab=True)
                except Exception as e:
                    continue

                if outcome.opened_new_page and outcome.new_page:
                    next_page = outcome.new_page
                    try:
                        next_url = next_page.url
                        if next_url and (not path or next_url != path[-1]):
                            new_path = path + [next_url]
                        else:
                            new_path = path

                        # If new tab already has a direct link, we can stop early.
                        result = await self._dfs(page=next_page, current_url=next_url, depth=depth + 1, path=new_path)
                        if result.final_download_url:
                            return result
                    finally:
                        try:
                            await next_page.close()
                        except Exception:
                            pass
                else:
                    # Same tab: DOM may change without URL change; re-check after click.
                    try:
                        # If click changed URL, update jump_path.
                        new_url = outcome.resulting_url or page.url
                        new_path = path
                        if new_url and (not new_path or new_url != new_path[-1]):
                            new_path = new_path + [new_url]

                        # Recurse with increased depth but same page instance.
                        result = await self._dfs(page=page, current_url=new_url, depth=depth + 1, path=new_path)
                        if result.final_download_url:
                            return result
                    except Exception:
                        continue

        return CrawlResult(
            target_name=self.crawler.name,
            source_url=path[0],
            jump_path=path,
            final_download_url=None,
            status="KeywordNotFound",
            notes=f"Tried {clicks_tried} clicks",
        )

