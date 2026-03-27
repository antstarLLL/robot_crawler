from __future__ import annotations

import re
from typing import List, Sequence

from playwright.async_api import Frame, Locator, Page

from robot_crawler.crawlers.base import BaseCrawler, ClickTarget
from robot_crawler.utils.keyword_utils import (
    DOWNLOAD_KEYWORDS,
    FILE_EXTENSIONS,
    contains_any_keyword,
    looks_like_direct_download_url,
    score_text_for_download,
    normalize_text,
)


class SiteCrawler(BaseCrawler):
    """
    Default behavior is keyword-driven; sites can override:
    - follow_keywords (better candidates)
    - iframe_deep_interaction (RH20T-P)
    """

    follow_keywords: Sequence[str] = DOWNLOAD_KEYWORDS
    iframe_deep_interaction: bool = False

    async def list_keyword_click_candidates(
        self,
        page_or_frame: ClickTarget,
        *,
        keywords: Sequence[str] = DOWNLOAD_KEYWORDS,
        max_candidates: int = 20,
    ) -> List[Locator]:
        return await super().list_keyword_click_candidates(
            page_or_frame,
            keywords=self.follow_keywords,
            max_candidates=max_candidates,
        )


class BonesStudioCrawler(SiteCrawler):
    name = "bones.studio"
    follow_keywords = [
        *DOWNLOAD_KEYWORDS,
        "access on hugging face",
        "access",
        "hugging face",
        "zenodo",
        "drive",
        "tar.gz",
        "zip",
    ]

    async def list_keyword_click_candidates(
        self,
        page_or_frame: ClickTarget,
        *,
        keywords: Sequence[str] = DOWNLOAD_KEYWORDS,
        max_candidates: int = 20,
    ) -> List[Locator]:
        # Strong preference: the CTA text block "ACCESS ON HUGGING FACE"
        preferred: List[Locator] = []
        try:
            hits = page_or_frame.get_by_text(
                re.compile(r"access\s+on\s+hugging\s+face", re.IGNORECASE)
            )
            hit_count = await hits.count()
            for j in range(min(hit_count, 5)):
                hit = hits.nth(j)
                clickable = hit.locator(
                    'xpath=ancestor-or-self::*[self::a or self::button or @role="button" or @onclick or contains(translate(@class,"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz"),"button") or contains(translate(@class,"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz"),"btn")][1]'
                ).first
                try:
                    if await clickable.count() > 0:
                        preferred.append(clickable)
                    else:
                        preferred.append(hit)
                except Exception:
                    preferred.append(hit)
        except Exception:
            preferred = []

        # Then fallback to the generic keyword strategy.
        fallback = await super().list_keyword_click_candidates(
            page_or_frame, keywords=self.follow_keywords, max_candidates=max_candidates
        )

        # Dedup while keeping priority order.
        out: List[Locator] = []
        seen = set()
        for loc in preferred + fallback:
            key = repr(loc)
            if key in seen:
                continue
            seen.add(key)
            out.append(loc)
            if len(out) >= max_candidates:
                break
        return out


class OpenXEmbodimentCrawler(SiteCrawler):
    name = "openx-embodiment"
    follow_keywords = [
        *DOWNLOAD_KEYWORDS,
        "hugging face",
        "zenodo",
        "download",
        "data",
    ]


class DroidDatasetCrawler(SiteCrawler):
    name = "droid"
    follow_keywords = [
        *DOWNLOAD_KEYWORDS,
        "download dataset",
        "hdf5",
        ".hdf5",
        ".h5",
        "tar",
        "zip",
    ]


class RH20TCrawler(SiteCrawler):
    name = "rh20t-p"
    iframe_deep_interaction = True
    follow_keywords = [
        *DOWNLOAD_KEYWORDS,
        "download",
        "access",
        "files",
        "agree",
    ]


class FourierActionNetCrawler(SiteCrawler):
    name = "fourier-actionnet"
    follow_keywords = [
        *DOWNLOAD_KEYWORDS,
        "download",
        "data",
        "zip",
        "tar",
        "hdf5",
    ]


class ARIOCrawler(SiteCrawler):
    name = "ario"
    follow_keywords = [
        *DOWNLOAD_KEYWORDS,
        "download",
        "dataset",
        "files",
        "agree",
    ]


class SemanticCrawler(SiteCrawler):
    """
    For unknown URLs: a lightweight semantic/heuristic selector:
    score candidate elements by their text/hints + href patterns.
    """

    name = "semantic"

    async def list_keyword_click_candidates(
        self,
        page_or_frame: ClickTarget,
        *,
        keywords: Sequence[str] = DOWNLOAD_KEYWORDS,
        max_candidates: int = 20,
    ) -> List[Locator]:
        results: List[Locator] = []
        scored: List[tuple[int, Locator]] = []

        try:
            candidates = page_or_frame.locator(
                'a[href], button, [role="button"], input[type="submit"], [onclick], [class*="btn" i], [class*="button" i]'
            )
            count = await candidates.count()
            max_try = min(count, 120)
            for i in range(max_try):
                el = candidates.nth(i)
                blob = ""
                href = ""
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

                try:
                    href = await el.get_attribute("href") or ""
                except Exception:
                    href = ""

                href_l = (href or "").lower()
                score = score_text_for_download(blob, keywords)
                if href:
                    if looks_like_direct_download_url(href):
                        score += 5
                    if any(ext in href_l for ext in [".zip", ".tar", ".h5", ".hdf5", ".tgz", ".jsonl", ".pt"]):
                        score += 3
                    if contains_any_keyword(href, keywords):
                        score += 2

                if score >= 2:
                    scored.append((score, el))
        except Exception:
            return []

        scored.sort(key=lambda x: x[0], reverse=True)
        for _, el in scored[:max_candidates]:
            results.append(el)
        return results


TARGET_START_URLS = {
    "bones": "https://bones.studio/how-we-build",
    "openx": "https://robotics-transformer-x.github.io/",
    "droid": "https://droid-dataset.github.io/",
    "rh20t": "https://sites.google.com/view/rh20t-primitive/main",
    "fourier": "https://action-net.org/",
    "ario": "https://imaei.github.io/projects/ario/",
}

TARGET_CRAWLER_CLASSES = {
    "bones": BonesStudioCrawler,
    "openx": OpenXEmbodimentCrawler,
    "droid": DroidDatasetCrawler,
    "rh20t": RH20TCrawler,
    "fourier": FourierActionNetCrawler,
    "ario": ARIOCrawler,
}

