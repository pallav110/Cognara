"""Auto-batch and meta projection for large final-review snapshots."""

from knowledge_base.governance.final_review_surface import (
    paginate_review_items,
    projected_batch_meta,
    resolve_effective_batch_size,
)


def test_resolve_effective_batch_size_respects_explicit_zero():
    assert resolve_effective_batch_size(0, 10_000) == 0


def test_resolve_effective_batch_size_auto_applies_for_large_snapshots(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_BATCH_SIZE", 0)
    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_AUTO_BATCH_THRESHOLD", 500)
    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE", 150)
    assert resolve_effective_batch_size(None, 499) == 0
    assert resolve_effective_batch_size(None, 501) == 150


def test_paginate_review_items_slices_large_lists(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_BATCH_SIZE", 0)
    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_AUTO_BATCH_THRESHOLD", 10)
    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE", 4)
    items = [{"item_id": f"i{n}", "record_key": f"k{n}", "review_reasons": []} for n in range(12)]
    page0, meta0 = paginate_review_items(items, batch_index=0)
    assert len(page0) == 4
    assert meta0["total_batches"] == 3
    page2, meta2 = paginate_review_items(items, batch_index=2)
    assert len(page2) == 4
    assert meta2["batch_index"] == 2


def test_projected_batch_meta_matches_pagination(monkeypatch):
    from config import settings

    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_BATCH_SIZE", 0)
    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_AUTO_BATCH_THRESHOLD", 10)
    monkeypatch.setattr(settings, "KB_FINAL_REVIEW_RESPONSE_BATCH_SIZE", 4)
    projected = projected_batch_meta(12)
    assert projected["total_batches"] == 3
    assert projected["batch_size"] == 4
