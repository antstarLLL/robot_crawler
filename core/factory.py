from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Type
from urllib.parse import urlparse

from robot_crawler.crawlers.sites import TARGET_CRAWLER_CLASSES, SemanticCrawler


def _host(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower()
    except Exception:
        return ""


@dataclass
class CrawlerFactory:
    """
    Matches "爬虫工厂" in the architecture diagram.
    """

    def pick(self, start_url: str):
        h = _host(start_url)
        if "bones.studio" in h:
            return TARGET_CRAWLER_CLASSES["bones"], "bones"
        if "robotics-transformer-x.github.io" in h:
            return TARGET_CRAWLER_CLASSES["openx"], "openx"
        if "droid-dataset.github.io" in h:
            return TARGET_CRAWLER_CLASSES["droid"], "droid"
        if "sites.google.com" in h and "rh20t" in start_url.lower():
            return TARGET_CRAWLER_CLASSES["rh20t"], "rh20t"
        if "action-net.org" in h:
            return TARGET_CRAWLER_CLASSES["fourier"], "fourier"
        if "imaei.github.io" in h and "ario" in start_url.lower():
            return TARGET_CRAWLER_CLASSES["ario"], "ario"
        return SemanticCrawler, "semantic"

