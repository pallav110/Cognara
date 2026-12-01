"""Unit tests for HITL answer normalizer (lite LLM free-text → structured)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from knowledge_base.governance.answer_normalizer import (
    AnswerNormalizationError,
    NormalizedHitlAnswer,
    actionable_metric_failure,
    answer_needs_normalization,
    catalog_column_snippet,
    extract_raw_user_text,
    normalize_review_patch_if_needed,
    normalize_user_answer_if_needed,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.hitl.schemas import ClarificationAnswer


@pytest.fixture
def catalog() -> SchemaCatalog:
    return SchemaCatalog.from_snapshot(
        {
            "tables": {
                "sessions": {
                    "columns": [
                        {"name": "session_id", "type": "INT"},
                        {"name": "is_converted", "type": "TINYINT"},
                        {"name": "signup_date", "type": "DATE"},
                    ]
                },
                "purchases": {
                    "columns": [
                        {"name": "order_id", "type": "INT"},
                        {"name": "total_amount", "type": "DECIMAL"},
                        {"name": "quantity", "type": "INT"},
                    ]
                },
                "users": {
                    "columns": [
                        {"name": "user_id", "type": "INT"},
                    ]
                },
            }
        },
        dialect="mysql",
    )


def test_graceful_synonyms_error_mentions_synonyms_not_sql(catalog: SchemaCatalog):
    from knowledge_base.governance.answer_normalizer import graceful_metric_validation_error

    msg = graceful_metric_validation_error(
        question_id="q_eea",
        finding_code="metric_synonyms_unresolved",
        question_text='Which business terms should mean the same thing as “Converted Session Count”?',
        formula="COUNT(*) FROM sessions WHERE is_converted = 1",
        validation_errors=["Failed to parse valid SQL expression"],
        catalog=catalog,
    )
    assert "synonyms" in msg.lower()
    assert "Converted Session Count" in msg
    assert "ExpressionValidationStatus" not in msg
    assert "FROM/WHERE" in msg or "needs_business_review" in msg


def test_coerce_synonyms_from_plain_text():
    from knowledge_base.governance.answer_normalizer import coerce_synonyms_from_misplaced_input

    out = coerce_synonyms_from_misplaced_input({
        "corrected_formula_sql": "converted sessions, conversion count",
    })
    assert out == {"synonyms": ["converted sessions", "conversion count"]}


def test_coerce_synonyms_skips_sql():
    from knowledge_base.governance.answer_normalizer import coerce_synonyms_from_misplaced_input

    assert coerce_synonyms_from_misplaced_input({
        "corrected_formula_sql": "COUNT(*) FROM sessions WHERE is_converted = 1",
    }) is None


def test_graceful_formula_error_no_enum_dump(catalog: SchemaCatalog):
    from knowledge_base.governance.answer_normalizer import graceful_metric_validation_error

    msg = graceful_metric_validation_error(
        question_id="q1",
        finding_code="metric_formula_sql_unresolved",
        formula="COUNT(*) FROM sessions WHERE x=1",
        validation_errors=["Failed to parse valid SQL expression"],
        catalog=catalog,
        preferred_tables=["sessions"],
    )
    assert "ExpressionValidationStatus" not in msg
    assert "Could not map" in msg or "scalar" in msg.lower()


def test_extract_raw_from_other_text():
    ans = ClarificationAnswer(
        question_id="q1",
        action="other",
        other_text="COUNT(*) FROM sessions WHERE is_converted = 1",
    )
    assert "FROM sessions" in extract_raw_user_text(ans, "metric")


def test_catalog_snippet_includes_datatypes(catalog: SchemaCatalog):
    snip = catalog_column_snippet(catalog, preferred_tables=["sessions"])
    assert "session_id(" in snip
    assert "signup_date(" in snip


def test_actionable_failure_suggests_date_columns(catalog: SchemaCatalog):
    msg = actionable_metric_failure(
        "users with signup_date filter",
        catalog=catalog,
        preferred_tables=["sessions"],
        validation_errors=["Unknown table or column identifier 'user_date'"],
    )
    assert "Could not map" in msg
    assert "signup_date" in msg or "Valid date" in msg


def test_needs_normalize_prose_metric(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="provide",
        structured_value={
            "corrected_formula_sql": "COUNT(*) FROM sessions WHERE is_converted = 1",
        },
    )
    assert answer_needs_normalization(ans, domain="metric", catalog=catalog) is True


def test_skip_normalize_valid_metric(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="provide",
        structured_value={"corrected_formula_sql": "SUM(purchases.total_amount)"},
    )
    assert answer_needs_normalization(ans, domain="metric", catalog=catalog) is False


@pytest.mark.asyncio
async def test_normalize_metric_from_prose(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="provide",
        structured_value={
            "corrected_formula_sql": "COUNT(*) FROM sessions WHERE is_converted = 1",
        },
    )
    fake = NormalizedHitlAnswer(
        action="provide",
        structured_value={
            "corrected_formula_sql": (
                "SUM(CASE WHEN sessions.is_converted = 1 THEN 1 ELSE 0 END)"
            ),
            "null_handling": "skip_nulls",
        },
        reason="converted sessions count",
        confidence=0.9,
        summary="Interpreted as: SUM(CASE WHEN sessions.is_converted = 1 THEN 1 ELSE 0 END)",
    )
    with patch(
        "knowledge_base.governance.answer_normalizer._call_lite_normalize",
        new=AsyncMock(return_value=fake),
    ):
        result = await normalize_user_answer_if_needed(
            ans,
            domain="metric",
            catalog=catalog,
            question_text="How many converted sessions?",
            options=[{"option_id": "needs_business_review", "value": {"action": "needs_review"}}],
            target_table="sessions",
        )
    assert result.error is None
    assert result.applied is True
    assert result.answer.action == "provide"
    assert "CASE WHEN sessions.is_converted" in result.answer.structured_value["corrected_formula_sql"]
    assert result.summary and "Interpreted as" in result.summary
    assert result.audit.get("status") == "ok"


@pytest.mark.asyncio
async def test_normalize_hard_fails_on_invalid_llm_formula(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="other",
        other_text="count magic unicorns",
    )
    fake = NormalizedHitlAnswer(
        action="provide",
        structured_value={"corrected_formula_sql": "COUNT(unicorns.id)"},
        reason="bad",
        confidence=0.5,
    )
    with patch(
        "knowledge_base.governance.answer_normalizer._call_lite_normalize",
        new=AsyncMock(return_value=fake),
    ):
        result = await normalize_user_answer_if_needed(
            ans,
            domain="metric",
            catalog=catalog,
            question_text="?",
            options=[],
        )
    assert result.error
    assert "Could not map" in result.error
    assert result.applied is False
    assert result.audit.get("status") == "validation_failed"


@pytest.mark.asyncio
async def test_normalize_hard_fails_on_needs_review_action(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="other",
        other_text="whatever the business wants",
    )
    fake = NormalizedHitlAnswer(
        action="needs_review",
        reason="Too vague to map",
        confidence=0.2,
    )
    with patch(
        "knowledge_base.governance.answer_normalizer._call_lite_normalize",
        new=AsyncMock(return_value=fake),
    ):
        result = await normalize_user_answer_if_needed(
            ans,
            domain="metric",
            catalog=catalog,
            question_text="?",
            options=[{"option_id": "needs_business_review"}],
        )
    assert result.error
    assert "Too vague" in result.error or "Could not map" in result.error
    # Must NOT silently select needs_business_review
    assert result.answer.action == "other"


@pytest.mark.asyncio
async def test_normalize_relationship_other(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="other",
        other_text="join purchases to users on user_id",
    )
    fake = NormalizedHitlAnswer(
        action="provide",
        structured_value={
            "left_table": "purchases",
            "left_column": "order_id",
            "right_table": "users",
            "right_column": "user_id",
        },
        reason="mapped join",
        confidence=0.8,
        summary="Interpreted as: purchases.order_id → users.user_id",
    )
    with patch(
        "knowledge_base.governance.answer_normalizer._call_lite_normalize",
        new=AsyncMock(return_value=fake),
    ):
        result = await normalize_user_answer_if_needed(
            ans,
            domain="relationship",
            catalog=catalog,
            question_text="Which join?",
            options=[{"option_id": "needs_business_review"}],
        )
    assert result.error is None
    assert result.answer.action == "provide"
    assert result.answer.structured_value["right_column"] == "user_id"


@pytest.mark.asyncio
async def test_normalize_review_patch_metric(catalog: SchemaCatalog):
    patch_in = {
        "corrected_formula_sql": "COUNT(*) FROM sessions WHERE is_converted = 1",
    }
    fake = NormalizedHitlAnswer(
        action="provide",
        structured_value={
            "corrected_formula_sql": (
                "SUM(CASE WHEN sessions.is_converted = 1 THEN 1 ELSE 0 END)"
            ),
        },
        reason="ok",
        confidence=0.9,
        summary="Interpreted as: CASE conversion count",
    )
    with patch(
        "knowledge_base.governance.answer_normalizer._call_lite_normalize",
        new=AsyncMock(return_value=fake),
    ):
        out = await normalize_review_patch_if_needed(
            patch_in,
            record_kind="rule",
            rule_type="metric",
            catalog=catalog,
            target_table="sessions",
        )
    assert "CASE WHEN" in out["corrected_formula_sql"]
    assert out.get("formula_sql") == out["corrected_formula_sql"]


@pytest.mark.asyncio
async def test_normalize_review_patch_hard_fails(catalog: SchemaCatalog):
    patch_in = {"corrected_formula_sql": "COUNT(unicorns.id)"}
    fake = NormalizedHitlAnswer(
        action="provide",
        structured_value={"corrected_formula_sql": "COUNT(unicorns.id)"},
        reason="bad",
        confidence=0.4,
    )
    with patch(
        "knowledge_base.governance.answer_normalizer._call_lite_normalize",
        new=AsyncMock(return_value=fake),
    ):
        with pytest.raises(AnswerNormalizationError) as ei:
            await normalize_review_patch_if_needed(
                patch_in,
                record_kind="rule",
                rule_type="metric",
                catalog=catalog,
                target_table="sessions",
            )
    assert "Could not map" in ei.value.message


@pytest.mark.asyncio
async def test_explicit_deferral_maps_to_needs_review(catalog: SchemaCatalog):
    from knowledge_base.governance.answer_normalizer import is_explicit_deferral

    assert is_explicit_deferral("idk")
    assert is_explicit_deferral("you decide")
    assert is_explicit_deferral("I don't know")
    assert is_explicit_deferral("u decide")
    assert not is_explicit_deferral("COUNT(sessions.session_id)")

    ans = ClarificationAnswer(
        question_id="q1",
        action="other",
        other_text="idk",
    )
    result = await normalize_user_answer_if_needed(
        ans,
        domain="metric",
        catalog=catalog,
        question_text="Which synonyms?",
        options=[{"option_id": "needs_business_review", "value": {"action": "needs_review"}}],
    )
    assert result.error is None
    assert result.applied is True
    assert result.answer.action == "select"
    assert result.answer.chosen_option_id == "needs_business_review"
    assert "defer" in (result.summary or "").lower()


@pytest.mark.asyncio
async def test_you_decide_in_formula_field_defers(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="provide",
        structured_value={"corrected_formula_sql": "you decide"},
    )
    result = await normalize_user_answer_if_needed(
        ans,
        domain="metric",
        catalog=catalog,
        options=[{"option_id": "needs_business_review"}],
    )
    assert result.answer.action == "select"
    assert result.answer.chosen_option_id == "needs_business_review"


def test_canonicalize_business_entity_alias():
    from knowledge_base.governance.answer_normalizer import canonicalize_metric_structured_value

    assert canonicalize_metric_structured_value({"business_entity": "Session"}) == {
        "base_entity": "Session"
    }
    assert canonicalize_metric_structured_value({"entity": "Purchase"}) == {"base_entity": "Purchase"}


def test_base_entity_already_set_skips_normalize(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="provide",
        structured_value={"base_entity": "Session"},
    )
    assert (
        answer_needs_normalization(
            ans,
            domain="metric",
            catalog=catalog,
            finding_code="metric_base_entity_unresolved",
        )
        is False
    )


def test_coerce_base_entity_from_english_formula_slot():
    from knowledge_base.governance.answer_normalizer import coerce_metric_field_from_misplaced_input

    out = coerce_metric_field_from_misplaced_input(
        "metric_base_entity_unresolved",
        {"corrected_formula_sql": "Session / browsing session"},
    )
    assert out == {"base_entity": "Session / browsing session"} or out == {"base_entity": "Session"}
    assert out is not None
    assert out.get("base_entity")


def test_graceful_base_entity_error():
    from knowledge_base.governance.answer_normalizer import graceful_metric_validation_error

    msg = graceful_metric_validation_error(
        question_id="q_be",
        finding_code="metric_base_entity_unresolved",
        question_text='What business entity does “Session Count” measure?',
    )
    assert "base entity" in msg.lower() or "base_entity" in msg
    assert "formula" in msg.lower()
    assert "ExpressionValidationStatus" not in msg


@pytest.mark.asyncio
async def test_base_entity_english_in_formula_slot_coerces(catalog: SchemaCatalog):
    ans = ClarificationAnswer(
        question_id="q1",
        action="provide",
        structured_value={"corrected_formula_sql": "Session"},
    )
    with patch(
        "knowledge_base.governance.answer_normalizer._call_lite_normalize",
        new_callable=AsyncMock,
        return_value=NormalizedHitlAnswer(
            action="provide",
            structured_value={"business_entity": "session"},  # wrong key — must remap/coerce
            reason="mapped",
            confidence=0.9,
        ),
    ):
        result = await normalize_user_answer_if_needed(
            ans,
            domain="metric",
            catalog=catalog,
            question_text='What business entity does “Converted Session Count” measure?',
            options=[{"option_id": "needs_business_review"}],
            finding_code="metric_base_entity_unresolved",
            target_table="sessions",
        )
    assert result.error is None
    assert result.answer.action == "provide"
    assert result.answer.structured_value.get("base_entity")
    assert "corrected_formula_sql" not in (result.answer.structured_value or {})
