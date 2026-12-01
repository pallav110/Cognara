"""Unit tests for nlsql.nav_context formatting."""

from nlsql.nav_context import (
    MAX_RECENT_VIEWS,
    ViewingContext,
    RecentViewItem,
    build_nav_context_block,
    coerce_recent_views,
)


def test_build_nav_context_empty():
    assert build_nav_context_block(None, None) == ""
    assert build_nav_context_block(None, []) == ""


def test_build_nav_context_viewing_and_recents():
    block = build_nav_context_block(
        ViewingContext(type="dashboard", id="42", name="Revenue by Region", metrics=["revenue"]),
        [
            RecentViewItem(type="dashboard", id="42", name="Revenue by Region"),
            RecentViewItem(type="chart", id="7", name="MRR trend"),
            RecentViewItem(type="report", id="3", name="Q3 summary"),
            RecentViewItem(type="table", id="orders", name="orders"),
            RecentViewItem(type="dashboard", id="99", name="Should truncate"),
        ],
    )
    assert "USER NAVIGATION CONTEXT:" in block
    assert "currently looking at a dashboard" in block
    assert "Revenue by Region" in block
    assert "metrics: revenue" in block
    assert "recently viewed" in block
    assert "MRR trend" in block
    assert "Should truncate" not in block
    assert block.count("(id ") >= 3


def test_coerce_recent_views_caps_and_skips_bad():
    items = coerce_recent_views(
        [
            {"type": "dashboard", "id": 1, "name": "A"},
            {"type": "nope"},
            {"type": "chart", "id": 2, "name": "B"},
            {"type": "report", "id": 3, "name": "C"},
            {"type": "table", "id": 4, "name": "D"},
            {"type": "ask_data", "id": 5, "name": "E"},
        ]
    )
    assert len(items) == MAX_RECENT_VIEWS
    assert items[0]["name"] == "A"
    assert items[-1]["name"] == "D"
