"""Mongo guardrails: active-document filter injection."""

from simple_nlsql.mongo.guardrails import ensure_active_documents_match


def test_injects_is_deleted_when_catalog_lists_field() -> None:
    pipeline = [{"$group": {"_id": "$sender.user_id", "count": {"$sum": 1}}}]
    out = ensure_active_documents_match(
        pipeline,
        catalog_text="messages fields: sender.user_id, sender.name, is_deleted",
    )
    assert out[0] == {"$match": {"is_deleted": {"$ne": True}}}


def test_skips_when_match_already_present() -> None:
    pipeline = [
        {"$match": {"is_deleted": {"$ne": True}}},
        {"$limit": 1},
    ]
    out = ensure_active_documents_match(
        pipeline,
        catalog_text="is_deleted bool",
    )
    assert len(out) == 2
    assert out[0]["$match"]["is_deleted"] == {"$ne": True}
