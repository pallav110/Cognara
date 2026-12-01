"""Regression test: the Content-Disposition filename must be sanitised.

The connection name is user-supplied and was interpolated raw into the
header. A name containing a quote or a newline could break out of the
`filename="..."` value and inject response headers.
"""
from __future__ import annotations

import pytest

from routers.connections import _safe_content_filename


def test_an_ordinary_name_is_preserved():
    assert _safe_content_filename("My Report.pdf") == "My Report.pdf"
    assert _safe_content_filename("financials_qa-2024") == "financials_qa-2024"


@pytest.mark.parametrize(
    "name",
    [
        'evil"; x=1',
        "evil\r\nX-Injected: 1",
        "evil\nX-Injected: 1",
        "a\\b",
        "a;b",
    ],
)
def test_a_name_cannot_escape_the_header(name):
    out = _safe_content_filename(name)
    assert '"' not in out
    assert "\n" not in out
    assert "\r" not in out
    assert ";" not in out
    assert "\\" not in out


def test_an_empty_name_gets_a_placeholder():
    assert _safe_content_filename("") == "document"
    assert _safe_content_filename(None) == "document"
    assert _safe_content_filename("   ") == "document"


def test_the_name_is_bounded():
    out = _safe_content_filename("x" * 500)
    assert len(out) <= 120
