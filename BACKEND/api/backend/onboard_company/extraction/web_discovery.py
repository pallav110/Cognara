"""Website link discovery for admin onboarding.

Given a company's homepage URL, finds candidate pages worth ingesting: prefers
robots.txt -> sitemap.xml, falls back to parsing <a href> links on the homepage
when no sitemap is found. Links are bucketed against ALLOWLIST_PATHS so the admin
UI can pre-select the pages most likely to describe the business.
"""
import logging
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse

import httpx
from lxml import etree, html

from onboard_company.constants import ALLOWLIST_PATHS

logger = logging.getLogger(__name__)

_FETCH_TIMEOUT = 10.0
_MAX_SITEMAP_URLS = 200


def _normalize_base_url(url: str) -> str:
    url = url.strip()
    if not urlparse(url).scheme:
        url = f"https://{url}"
    return url.rstrip("/")


def _same_domain(url: str, base_netloc: str) -> bool:
    return urlparse(url).netloc.lower() == base_netloc.lower()


def _normalized_path(url: str) -> str:
    path = urlparse(url).path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path[:-1]
    return path.lower()


def _canonical_url(url: str) -> str:
    """Strip a trailing slash so e.g. 'https://x.com/' and 'https://x.com' dedupe."""
    return url[:-1] if url.endswith("/") else url


async def _fetch_text(client: httpx.AsyncClient, url: str) -> Optional[str]:
    try:
        response = await client.get(url, timeout=_FETCH_TIMEOUT, follow_redirects=True)
        if response.status_code == 200:
            return response.text
    except httpx.HTTPError as e:
        logger.info("web_discovery: fetch failed for %s: %s", url, e)
    return None


async def _sitemap_urls_from_robots(client: httpx.AsyncClient, base_url: str) -> List[str]:
    robots_text = await _fetch_text(client, f"{base_url}/robots.txt")
    if not robots_text:
        return []
    sitemaps = []
    for line in robots_text.splitlines():
        line = line.strip()
        if line.lower().startswith("sitemap:"):
            sitemaps.append(line.split(":", 1)[1].strip())
    return sitemaps


def _parse_sitemap_xml(xml_text: str) -> List[str]:
    try:
        root = etree.fromstring(xml_text.encode("utf-8"))
    except etree.XMLSyntaxError as e:
        logger.info("web_discovery: sitemap parse failed: %s", e)
        return []
    urls = [loc.text.strip() for loc in root.iter("*") if loc.tag.endswith("loc") and loc.text]
    return urls


async def _discover_via_sitemap(client: httpx.AsyncClient, base_url: str) -> List[str]:
    sitemap_candidates = await _sitemap_urls_from_robots(client, base_url)
    sitemap_candidates.append(f"{base_url}/sitemap.xml")

    urls: List[str] = []
    for sitemap_url in sitemap_candidates:
        xml_text = await _fetch_text(client, sitemap_url)
        if not xml_text:
            continue
        entries = _parse_sitemap_xml(xml_text)
        # A sitemap index references other sitemaps rather than pages; expand one level.
        nested_sitemaps = [u for u in entries if u.endswith(".xml")]
        page_urls = [u for u in entries if not u.endswith(".xml")]
        for nested in nested_sitemaps[:10]:
            nested_xml = await _fetch_text(client, nested)
            if nested_xml:
                page_urls.extend(_parse_sitemap_xml(nested_xml))
        urls.extend(page_urls)
        if urls:
            break
    return urls[:_MAX_SITEMAP_URLS]


async def _discover_via_homepage_links(client: httpx.AsyncClient, base_url: str) -> List[str]:
    homepage_html = await _fetch_text(client, base_url)
    if not homepage_html:
        return []
    try:
        tree = html.fromstring(homepage_html)
    except etree.ParserError as e:
        logger.info("web_discovery: homepage parse failed: %s", e)
        return []

    base_netloc = urlparse(base_url).netloc
    urls = []
    for href in tree.xpath("//a/@href"):
        absolute = urljoin(base_url + "/", href)
        if _same_domain(absolute, base_netloc):
            urls.append(absolute)
    return urls


async def discover_links(base_url: str) -> Dict[str, List[str]]:
    """Discover candidate pages for a company's website.

    Returns {"recommended": [...], "other": [...]}: URLs whose path matches
    ALLOWLIST_PATHS are recommended; everything else discovered is bucketed as other.
    Sitemap discovery is preferred; homepage link scraping is a fallback when no
    sitemap is found.
    """
    base_url = _normalize_base_url(base_url)

    async with httpx.AsyncClient() as client:
        urls = await _discover_via_sitemap(client, base_url)
        if not urls:
            urls = await _discover_via_homepage_links(client, base_url)

    urls = [_canonical_url(u) for u in urls]
    if base_url not in urls:
        urls.insert(0, base_url)

    seen = set()
    recommended: List[str] = []
    other: List[str] = []
    
    # Keyword roots for classification
    keywords = {"about", "company", "products", "solutions", "services", "platform", "pricing", "industries"}

    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        
        path = urlparse(url).path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path[:-1]
        path = path.lower()
        
        # Strip common web extensions
        for ext in (".html", ".shtml", ".htm", ".php", ".asp", ".aspx"):
            if path.endswith(ext):
                path = path[:-len(ext)]
                break
                
        # Check if it's the homepage or matches allowlist exactly
        is_rec = (path in ALLOWLIST_PATHS)
        
        # Or check if any path segment matches our keyword roots
        if not is_rec:
            segments = [seg for seg in path.replace("-", "/").split("/") if seg]
            if any(seg in keywords for seg in segments):
                is_rec = True
                
        if is_rec:
            recommended.append(url)
        else:
            other.append(url)

    return {"recommended": recommended, "other": other}
