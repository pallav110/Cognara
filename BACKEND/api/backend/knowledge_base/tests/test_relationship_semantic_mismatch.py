"""Tests for identifier-vs-descriptive relationship validation."""

from types import SimpleNamespace

import pytest

from knowledge_base.governance.answer_service import (
    BatchValidationError,
    _raise_unsafe_relationship,
)
from knowledge_base.governance.relationship_validator import (
    SEMANTIC_KEY_MISMATCH,
    validate_relationship_candidate,
)
from knowledge_base.governance.schema_catalog import SchemaCatalog


OLIST_SNAPSHOT = {
    "tables": {
        "customer_reviews": {
            "columns": [
                {"name": "review_id", "type": "VARCHAR(32)", "is_primary_key": True},
                {"name": "review_text", "type": "TEXT"},
            ]
        },
        "order_reviews": {
            "columns": [
                {"name": "review_id", "type": "VARCHAR(32)", "is_primary_key": True},
                {"name": "order_id", "type": "VARCHAR(32)"},
            ]
        },
        "product_category_name_translation": {
            "columns": [
                {"name": "product_category_name", "type": "VARCHAR(255)", "is_primary_key": True},
                {"name": "product_category_name_english", "type": "VARCHAR(255)"},
            ]
        },
        "products": {
            "columns": [
                {"name": "product_id", "type": "VARCHAR(32)", "is_primary_key": True},
                {"name": "product_category_name", "type": "VARCHAR(255)"},
            ]
        },
        "orders": {
            "columns": [
                {"name": "order_id", "type": "VARCHAR(32)", "is_primary_key": True},
            ]
        },
        "order_items": {
            "columns": [
                {"name": "order_id", "type": "VARCHAR(32)"},
                {"name": "product_id", "type": "VARCHAR(32)"},
            ]
        },
    },
    "foreign_keys": [
        {
            "left_table": "order_items",
            "left_columns": ["order_id"],
            "right_table": "orders",
            "right_columns": ["order_id"],
        }
    ],
}


def test_review_text_to_review_id_is_semantic_key_mismatch():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "customer_reviews",
        "left_column": "review_text",
        "right_table": "order_reviews",
        "right_column": "review_id",
        "relationship_type": "INFERRED",
        "confidence": 0.8,
    })
    assert result.status == "invalid"
    assert result.finding_code == SEMANTIC_KEY_MISMATCH
    assert result.flags.semantic_valid is False
    assert result.flags.sql_safe is False


def test_category_name_english_to_product_id_is_semantic_key_mismatch():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "product_category_name_translation",
        "left_column": "product_category_name_english",
        "right_table": "products",
        "right_column": "product_id",
        "relationship_type": "INFERRED",
        "confidence": 0.8,
    })
    assert result.status == "invalid"
    assert result.finding_code == SEMANTIC_KEY_MISMATCH


def test_matching_identifier_join_is_not_semantic_mismatch():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "order_id",
        "right_table": "order_reviews",
        "right_column": "order_id",
        "relationship_type": "INFERRED",
        "confidence": 0.9,
    })
    assert result.finding_code != SEMANTIC_KEY_MISMATCH


def test_declared_fk_skips_semantic_mismatch():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "order_id",
        "right_table": "orders",
        "right_column": "order_id",
        "relationship_type": "DDL_FOREIGN_KEY",
        "is_ddl_backed": True,
    })
    assert result.status == "accepted"
    assert result.finding_code == "declared_fk_valid"
    assert result.flags.structural_valid is True
    assert result.flags.semantic_valid is True


def test_type_family_mismatch_still_invalid():
    catalog = SchemaCatalog.from_snapshot({
        "tables": {
            "oauth_clients": {"columns": [{"name": "user_id", "type": "VARCHAR(255)"}]},
            "oauth_users": {"columns": [{"name": "user_id", "type": "INT"}]},
        }
    })
    result = validate_relationship_candidate(catalog, {
        "left_table": "oauth_clients",
        "left_column": "user_id",
        "right_table": "oauth_users",
        "right_column": "user_id",
        "relationship_type": "INFERRED",
    })
    assert result.status == "invalid"
    assert result.finding_code == "type_incompatible"
    assert result.flags.structural_valid is False


def test_join_profile_low_referential_coverage_invalid():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "product_id",
        "right_table": "products",
        "right_column": "product_id",
        "relationship_type": "INFERRED",
        "confidence": 0.9,
        "join_profile": {
            "referential_match_pct": 0.2,
            "left_null_pct": 0.0,
            "right_null_pct": 0.0,
            "right_distinct_ratio": 1.0,
            "cardinality": "many_to_one",
            "fanout_factor": 1.0,
        },
    })
    assert result.status == "invalid"
    assert result.finding_code == "low_referential_coverage"


def test_declared_fk_survives_low_referential_sample():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "order_id",
        "right_table": "orders",
        "right_column": "order_id",
        "relationship_type": "DDL_FOREIGN_KEY",
        "origin": "ddl",
        "is_ddl_backed": True,
        "join_profile": {
            "referential_match_pct": 0.02,
            "left_null_pct": 0.0,
            "right_null_pct": 0.0,
            "right_distinct_ratio": 1.0,
            "cardinality": "many_to_one",
            "fanout_factor": 1.0,
        },
    })
    assert result.status == "accepted"
    assert result.finding_code == "declared_fk_valid"


def test_declared_fk_with_high_null_coverage_remains_invalid():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "order_id",
        "right_table": "orders",
        "right_column": "order_id",
        "relationship_type": "DDL_FOREIGN_KEY",
        "origin": "ddl",
        "is_ddl_backed": True,
        "join_profile": {
            "referential_match_pct": 1.0,
            "left_null_pct": 0.95,
            "right_null_pct": 0.0,
            "right_distinct_ratio": 1.0,
            "cardinality": "many_to_one",
            "fanout_factor": 1.0,
        },
    })
    assert result.status == "invalid"
    assert result.finding_code == "high_null_coverage"


def test_join_profile_destructive_fanout_invalid():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "product_id",
        "right_table": "products",
        "right_column": "product_id",
        "relationship_type": "INFERRED",
        "confidence": 0.9,
        "join_profile": {
            "referential_match_pct": 0.99,
            "left_null_pct": 0.0,
            "right_null_pct": 0.0,
            "right_distinct_ratio": 1.0,
            "cardinality": "many_to_one",
            "fanout_factor": 25.0,
        },
    })
    assert result.status == "invalid"
    assert result.finding_code == "destructive_fanout"


def test_stage2_technical_evidence_is_normalized_before_validation():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "product_id",
        "right_table": "products",
        "right_column": "product_id",
        "relationship_type": "INFERRED",
        "confidence": 0.9,
        "technical_evidence": {
            "referential_match_percent": 20.0,
            "left_null_ratio": 0.0,
            "right_null_ratio": 0.0,
            "right_unique_ratio": 1.0,
            "fanout_impact": 1.0,
        },
    })
    assert result.status == "invalid"
    assert result.finding_code == "low_referential_coverage"


def test_malformed_stage2_technical_evidence_fails_closed():
    catalog = SchemaCatalog.from_snapshot(OLIST_SNAPSHOT)
    result = validate_relationship_candidate(catalog, {
        "left_table": "order_items",
        "left_column": "order_id",
        "right_table": "orders",
        "right_column": "order_id",
        "relationship_type": "INFERRED",
        "confidence": 0.9,
        "technical_evidence": {"referential_match_percent": "not-a-number"},
    })
    assert result.status == "invalid"
    assert result.finding_code == "invalid_join_profile"


def test_invalid_relationship_answer_returns_business_safe_error():
    validation = SimpleNamespace(
        finding_code="semantic_key_mismatch",
        reason="customer_reviews.review_text is descriptive and orders.order_id is an identifier",
    )

    with pytest.raises(BatchValidationError) as exc_info:
        _raise_unsafe_relationship("q-secret-schema", validation)

    message = str(exc_info.value)
    assert message == (
        "The selected relationship cannot safely support analysis. "
        "Choose another available business option or send it for Knowledge Review."
    )
    assert "customer_reviews" not in message
    assert "semantic_key_mismatch" not in message
    assert exc_info.value.as_detail() == {
        "code": "gate_answers_invalid",
        "message": message,
        "failed_questions": [{
            "question_id": "q-secret-schema",
            "chosen_option_id": None,
            "error_code": "unsafe_relationship",
            "message": "This option cannot safely support analysis.",
            "suggested_action": "choose_another_option_or_needs_review",
        }],
    }
