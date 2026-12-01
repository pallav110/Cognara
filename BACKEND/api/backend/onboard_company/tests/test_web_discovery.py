"""Tests for allowlist bucketing in web link discovery (Phase 2)."""
from unittest.mock import patch

import pytest

from onboard_company.extraction import web_discovery

SITEMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://example.com/</loc></url>
  <url><loc>https://example.com/about</loc></url>
  <url><loc>https://example.com/products</loc></url>
  <url><loc>https://example.com/blog/post-1</loc></url>
  <url><loc>https://example.com/careers</loc></url>
</urlset>
"""


async def _fake_fetch_text(client, url):
    if url.endswith("robots.txt"):
        return None
    if url.endswith("sitemap.xml"):
        return SITEMAP_XML
    return None


@pytest.mark.asyncio
async def test_discover_links_buckets_by_allowlist():
    with patch.object(web_discovery, "_fetch_text", side_effect=_fake_fetch_text):
        result = await web_discovery.discover_links("https://example.com")

    assert set(result["recommended"]) == {
        "https://example.com",
        "https://example.com/about",
        "https://example.com/products",
    }
    assert set(result["other"]) == {
        "https://example.com/blog/post-1",
        "https://example.com/careers",
    }


@pytest.mark.asyncio
async def test_discover_links_falls_back_to_homepage_links_when_no_sitemap():
    homepage_html = """
    <html><body>
      <a href="/about-us">About</a>
      <a href="/pricing">Pricing</a>
      <a href="https://other-domain.com/spam">External</a>
      <a href="/careers">Careers</a>
    </body></html>
    """

    async def fake_fetch_no_sitemap(client, url):
        if url.rstrip("/") == "https://example.com":
            return homepage_html
        return None

    with patch.object(web_discovery, "_fetch_text", side_effect=fake_fetch_no_sitemap):
        result = await web_discovery.discover_links("https://example.com")

    assert "https://example.com/about-us" in result["recommended"]
    assert "https://example.com/pricing" in result["recommended"]
    assert "https://example.com/careers" in result["other"]
    assert not any("other-domain.com" in u for u in result["recommended"] + result["other"])


@pytest.mark.asyncio
async def test_discover_links_normalizes_missing_scheme():
    with patch.object(web_discovery, "_fetch_text", side_effect=_fake_fetch_text):
        result = await web_discovery.discover_links("example.com")

    assert any(u.startswith("https://example.com") for u in result["recommended"])
