"""Tests for bounded page extraction via trafilatura (Phase 2)."""
from unittest.mock import patch

import pytest

from onboard_company.extraction import web_extractor

SAMPLE_HTML = "<html><body><article><p>Example Corp builds inventory software.</p></article></body></html>"


async def _fake_fetch_html(client, url):
    return SAMPLE_HTML if url != "https://example.com/empty" else ""


@pytest.mark.asyncio
async def test_extract_pages_returns_markdown_for_each_url():
    with patch.object(web_extractor, "_fetch_html", side_effect=_fake_fetch_html):
        pages = await web_extractor.extract_pages(
            ["https://example.com/about", "https://example.com/products"]
        )

    assert len(pages) == 2
    sources = {p["source"] for p in pages}
    assert sources == {"https://example.com/about", "https://example.com/products"}
    assert all("inventory software" in p["text"] for p in pages)


@pytest.mark.asyncio
async def test_extract_pages_skips_empty_fetches():
    with patch.object(web_extractor, "_fetch_html", side_effect=_fake_fetch_html):
        pages = await web_extractor.extract_pages(["https://example.com/empty"])

    assert pages == []


@pytest.mark.asyncio
async def test_extract_pages_bounded_by_page_cap():
    urls = [f"https://example.com/page-{i}" for i in range(web_extractor.WEBSITE_PAGE_CAP + 5)]
    with patch.object(web_extractor, "_fetch_html", side_effect=_fake_fetch_html):
        pages = await web_extractor.extract_pages(urls)

    assert len(pages) == web_extractor.WEBSITE_PAGE_CAP
