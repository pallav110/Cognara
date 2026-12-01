"""Web page extraction — fetches approved URLs and converts them to clean markdown.

Bounded by WEBSITE_PAGE_CAP so a single onboarding run never fetches an unbounded
number of pages; any URLs beyond the cap are logged as dropped rather than silently
truncated.
"""
import logging
from typing import Any, Dict, List

import httpx
import trafilatura

from onboard_company.constants import WEBSITE_PAGE_CAP

logger = logging.getLogger(__name__)

_FETCH_TIMEOUT = 15.0


async def _fetch_html(client: httpx.AsyncClient, url: str) -> str:
    try:
        response = await client.get(url, timeout=_FETCH_TIMEOUT, follow_redirects=True)
        if response.status_code == 200:
            return response.text
    except httpx.HTTPError as e:
        logger.info("web_extractor: fetch failed for %s: %s", url, e)
    return ""


async def extract_pages(urls: List[str]) -> List[Dict[str, Any]]:
    """Fetch and extract markdown text for each approved URL, up to WEBSITE_PAGE_CAP.

    Returns a list of {"source": url, "text": markdown} for pages that yielded content.
    Empty/failed extractions are skipped. URLs beyond the cap are logged as dropped.
    """
    if len(urls) > WEBSITE_PAGE_CAP:
        dropped = urls[WEBSITE_PAGE_CAP:]
        logger.info("web_extractor: dropping %d URLs beyond WEBSITE_PAGE_CAP: %s", len(dropped), dropped)
    bounded_urls = urls[:WEBSITE_PAGE_CAP]

    pages: List[Dict[str, Any]] = []
    async with httpx.AsyncClient() as client:
        for url in bounded_urls:
            html = await _fetch_html(client, url)
            if not html:
                continue
            markdown = trafilatura.extract(html, output_format="markdown", with_metadata=True, fast=True)
            if not markdown or not markdown.strip():
                logger.info("web_extractor: no extractable content for %s", url)
                continue
            pages.append({"source": url, "text": markdown})

    return pages
