import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from knowledge_base.governance.question_service import (
    business_safe_question_payload,
    generate_and_persist_gate1_questions,
    sanitize_gate1_question,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.hitl.schemas import ClarificationOption, ClarificationQuestion, InputContract


def test_business_safe_payload_falls_back_to_gate1_copy_not_placeholders():
    """Technical persisted copy → Gate 1 builders; never 'Business option N'."""
    question = ClarificationQuestion(
        question_id="q-tech",
        run_id="run-1",
        gate="join_clarification",
        domain="relationship",
        subject_key="relationship:orders:user_id",
        finding_code="multiple_valid_targets",
        question_text="Candidate join orders.user_id -> users.id needs verification",
        why_this_matters="Affects join orders.user_id = users.id coverage",
        schema_reality={
            "left_table": "orders",
            "left_column": "user_id",
            "right_table": "users",
            "right_column": "id",
        },
        options=[
            ClarificationOption(
                option_id="users.id",
                label="Join orders.user_id to users.id",
                value={"right_table": "users", "right_column": "id"},
                is_recommended=True,
            ),
            ClarificationOption(
                option_id="__needs_review__",
                label="needs_review_action",
                value={"action": "needs_review"},
            ),
        ],
        input_contract=InputContract(
            allow_option_ids=["users.id", "__needs_review__"]
        ),
        recommended_option_id="users.id",
        recommendation_reason="Prefer users.id because join coverage is high",
    )

    safe = business_safe_question_payload(question)

    assert "orders.user_id" not in safe["question_text"]
    assert "Business option" not in safe["options"][0]["label"]
    assert "orders.user_id" not in safe["options"][0]["label"]
    assert "users.id" not in safe["options"][0]["label"]
    assert safe["why_this_matters"]
    assert "orders.user_id" not in (safe["why_this_matters"] or "")
    assert "join coverage" not in (safe["recommendation_reason"] or "").lower()


def test_business_safe_payload_keeps_non_technical_copy():
    """Gate 1 builders are fallback only — good persisted copy is preserved."""
    question = ClarificationQuestion(
        question_id="q-ok",
        run_id="run-1",
        gate="join_clarification",
        domain="relationship",
        subject_key="relationship:orders:user_id",
        finding_code="multiple_valid_targets",
        question_text="How should customer records be linked for reporting?",
        why_this_matters="This changes how repeat customers are counted.",
        schema_reality={
            "left_table": "orders",
            "left_column": "user_id",
        },
        options=[
            ClarificationOption(
                option_id="users.id",
                label="Treat matching customers as one person",
                value={"right_table": "users", "right_column": "id"},
            ),
        ],
        input_contract=InputContract(allow_option_ids=["users.id"]),
    )

    safe = business_safe_question_payload(question)

    assert safe["question_text"] == "How should customer records be linked for reporting?"
    assert safe["why_this_matters"] == "This changes how repeat customers are counted."
    assert safe["options"][0]["label"] == "Treat matching customers as one person"


def test_business_safe_payload_adds_safe_exit_for_legacy_empty_question():
    question = ClarificationQuestion(
        question_id="q-legacy",
        run_id="run-1",
        gate="join_clarification",
        domain="relationship",
        subject_key="relationship:legacy",
        finding_code="multiple_valid_targets",
        question_text="What business meaning should be used for this relationship?",
        options=[],
        input_contract=InputContract(allow_option_ids=[]),
    )

    safe = business_safe_question_payload(question)

    assert [option["option_id"] for option in safe["options"]] == [
        "__needs_review__"
    ]
    assert safe["input_contract"]["allow_option_ids"] == ["__needs_review__"]


def test_pending_gate1_question_removes_stale_unsafe_recommendation():
    catalog = SchemaCatalog.from_snapshot({
        "tables": {
            "reviews": {"columns": [{"name": "review_text", "type": "TEXT"}]},
            "orders": {"columns": [{"name": "order_id", "type": "VARCHAR(32)", "is_primary_key": True}]},
        }
    })
    relationship = MagicMock(
        id=10,
        left_table="reviews",
        left_column="review_text",
        right_table="orders",
        right_column="order_id",
    )
    question = ClarificationQuestion(
        question_id="q-stale",
        run_id="run-1",
        gate="join_clarification",
        domain="relationship",
        subject_key="relationship:reviews:review_text",
        linked_kind="relationship",
        linked_id=10,
        finding_code="multiple_valid_targets",
        question_text="Which business identity applies?",
        options=[
            ClarificationOption(
                option_id="orders.order_id",
                label="Use order identity",
                value={"right_table": "orders", "right_column": "order_id"},
                is_recommended=True,
            ),
            ClarificationOption(
                option_id="__needs_review__",
                label="Needs review",
                value={"action": "needs_review"},
            ),
        ],
        input_contract=InputContract(
            allow_option_ids=["orders.order_id", "__needs_review__"]
        ),
        recommended_option_id="orders.order_id",
        recommendation_source="lite_llm",
        recommendation_confidence=0.9,
        recommendation_reason="Looks plausible",
    )

    sanitized = sanitize_gate1_question(
        question,
        catalog=catalog,
        relationships={10: relationship},
    )

    assert [option.option_id for option in sanitized.options] == ["__needs_review__"]
    assert sanitized.input_contract.allow_option_ids == ["__needs_review__"]
    assert sanitized.recommended_option_id is None
    assert sanitized.recommendation_source is None


@pytest.mark.asyncio
async def test_gate1_join_question_uses_clear_user_facing_copy():
    db = AsyncMock()
    findings = [
        {
            "subject_key": "rel_orders_users",
            "finding_code": "generic_key_without_discriminator",
            "question_text": "Candidate join 'orders.user_id -> users.id' requires human verification at Gate 1",
            "linked_kind": "relationship",
            "linked_id": 123,
            "claim_id": "claim_1",
            "schema_reality": {
                "left_table": "orders",
                "left_column": "user_id",
                "right_table": "users",
                "right_column": "id",
            },
            "options": [
                {
                    "option_id": "users.id",
                    "label": "Join orders.user_id to users.id",
                    "value": {"right_table": "users", "right_column": "id"},
                }
            ],
        }
    ]

    with patch(
        "knowledge_base.governance.question_service.bulk_add_questions",
        new=AsyncMock(return_value=1),
    ) as mock_bulk:
        result = await generate_and_persist_gate1_questions(
            db,
            company_code="COMP",
            connection_id=1,
            run_id="run_1",
            findings=findings,
        )

    assert result == 1
    rows = mock_bulk.await_args.args[1]
    payload = json.loads(rows[0]["payload_json"])

    assert payload["question_text"] == (
        "What should count as the same user for business analysis?"
    )
    assert "why_this_matters" in payload
    assert payload["why_this_matters"]
    assert "Yes, use" not in payload["options"][0]["label"]
    assert "orders.user_id" not in payload["options"][0]["label"]
    assert "users.id" not in payload["options"][0]["label"]
    assert payload["options"][0]["option_id"] == "users.id"
    # Soft exit always present (normalizer needs_review or explicit __needs_review__)
    assert any(
        o["option_id"] in {"__needs_review__", "needs_review"}
        or (o.get("value") or {}).get("action") == "needs_review"
        for o in payload["options"]
    )


@pytest.mark.asyncio
async def test_option_id_uniqueness_for_same_right_table():
    """Verify that multiple options targeting different columns on the same right table have unique option_ids."""
    db = AsyncMock()
    findings = [
        {
            "subject_key": "rel_orders_user_id",
            "finding_code": "multiple_valid_targets",
            "question_text": "orders.user_id joins to 2 possible columns on users.",
            "linked_kind": "relationship",
            "linked_id": 123,
            "claim_id": "claim_1",
            "schema_reality": {
                "left_table": "orders",
                "left_column": "user_id",
            },
            "options": [
                {
                    "option_id": "users.id",
                    "label": "Join orders.user_id to users.id",
                    "value": {"right_table": "users", "right_column": "id"},
                },
                {
                    "option_id": "users.created_by",
                    "label": "Join orders.user_id to users.created_by",
                    "value": {"right_table": "users", "right_column": "created_by"},
                },
            ],
        }
    ]

    with patch(
        "knowledge_base.governance.question_service.bulk_add_questions",
        new=AsyncMock(return_value=1),
    ) as mock_bulk:
        await generate_and_persist_gate1_questions(
            db,
            company_code="COMP",
            connection_id=1,
            run_id="run_1",
            findings=findings,
        )

    rows = mock_bulk.await_args.args[1]
    payload = json.loads(rows[0]["payload_json"])
    opts = payload["options"]
    opt_ids = [o["option_id"] for o in opts]
    assert "users.id" in opt_ids
    assert "users.created_by" in opt_ids
    assert "reject_proposal" in opt_ids
    assert "__needs_review__" in opt_ids
    assert len(opt_ids) == len(set(opt_ids))


@pytest.mark.asyncio
async def test_gate1_excludes_type_incompatible_option_before_recommendation():
    db = AsyncMock()
    catalog = SchemaCatalog.from_snapshot({
        "tables": {
            "oauth_clients": {"columns": [{"name": "user_id", "type": "VARCHAR(255)"}]},
            "oauth_users": {"columns": [{"name": "user_id", "type": "INT"}]},
            "legacy_users": {"columns": [{"name": "user_id", "type": "VARCHAR(255)"}]},
        }
    })
    findings = [{
        "subject_key": "rel_oauth_clients_user_id",
        "finding_code": "multiple_valid_targets",
        "linked_kind": "relationship",
        "linked_id": 123,
        "schema_reality": {"left_table": "oauth_clients", "left_column": "user_id"},
        "options": [
            {
                "option_id": "oauth_users.user_id",
                "value": {"right_table": "oauth_users", "right_column": "user_id"},
                "evidence": {"origin": "llmparser"},
            },
            {
                "option_id": "legacy_users.user_id",
                "value": {"right_table": "legacy_users", "right_column": "user_id"},
                "evidence": {"origin": "heuristic"},
            },
        ],
    }]

    recommendation = {
        "recommended_option_id": "legacy_users.user_id",
        "confidence": 0.8,
        "reason": "Compatible catalog type",
        "source": "lite_llm",
    }
    with (
        patch(
            "knowledge_base.governance.question_service.bulk_add_questions",
            new=AsyncMock(return_value=1),
        ) as mock_bulk,
        patch(
            "knowledge_base.governance.question_service.recommend_option",
            new=AsyncMock(return_value=recommendation),
        ) as mock_recommend,
    ):
        await generate_and_persist_gate1_questions(
            db,
            company_code="COMP",
            connection_id=1,
            run_id="run_1",
            findings=findings,
            catalog=catalog,
        )

    recommendation_options = mock_recommend.await_args.args[1]
    assert "oauth_users.user_id" not in [option.option_id for option in recommendation_options]
    assert "legacy_users.user_id" in [option.option_id for option in recommendation_options]

    rows = mock_bulk.await_args.args[1]
    payload = json.loads(rows[0]["payload_json"])
    assert "oauth_users.user_id" not in payload["input_contract"]["allow_option_ids"]
    assert payload["recommended_option_id"] == "legacy_users.user_id"


@pytest.mark.asyncio
async def test_gate1_excludes_semantic_key_mismatch_options_entirely():
    db = AsyncMock()
    catalog = SchemaCatalog.from_snapshot({
        "tables": {
            "customer_reviews": {
                "columns": [
                    {"name": "review_text", "type": "TEXT"},
                    {"name": "review_id", "type": "VARCHAR(32)", "is_primary_key": True},
                ]
            },
            "order_reviews": {
                "columns": [
                    {"name": "review_id", "type": "VARCHAR(32)", "is_primary_key": True},
                ]
            },
            "orders": {
                "columns": [
                    {"name": "order_id", "type": "VARCHAR(32)", "is_primary_key": True},
                ]
            },
        }
    })
    findings = [{
        "subject_key": "rel_customer_reviews_review_text",
        "finding_code": "multiple_valid_targets",
        "linked_kind": "relationship",
        "linked_id": 123,
        "schema_reality": {"left_table": "customer_reviews", "left_column": "review_text"},
        "options": [
            {
                "option_id": "order_reviews.review_id",
                "value": {"right_table": "order_reviews", "right_column": "review_id"},
                "evidence": {"origin": "llmparser"},
            },
            {
                "option_id": "orders.order_id",
                "value": {"right_table": "orders", "right_column": "order_id"},
                "evidence": {"origin": "heuristic"},
            },
        ],
    }]
    with patch(
        "knowledge_base.governance.question_service.bulk_add_questions",
        new=AsyncMock(return_value=0),
    ) as mock_bulk:
        result = await generate_and_persist_gate1_questions(
            db,
            company_code="COMP",
            connection_id=1,
            run_id="run_1",
            findings=findings,
            catalog=catalog,
        )

    # All candidates id↔non-id vs review_text → no valid options → no Gate 1 rows
    assert result == 0
    rows = mock_bulk.await_args.args[1] if mock_bulk.await_count else []
    assert rows == []
