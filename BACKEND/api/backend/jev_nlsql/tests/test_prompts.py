"""Tests for Luna SQL-generation prompts in the Jev fallback pipeline."""

from __future__ import annotations

from jev_nlsql.prompts import (
    build_phase4_regen_user_prompt,
    build_phase4_user_prompt,
    build_sql_requirements_block,
    enrich_validation_feedback,
    format_system_prompt,
)


def test_requirements_block_includes_top_n_limit():
    block = build_sql_requirements_block(
        "Can you show me the top 10 customers who spent the most?",
        {"output_preference": "ranking"},
    )
    assert "LIMIT 10" in block
    assert "ranking" in block.lower()


def test_requirements_block_includes_having_guidance_for_threshold_query():
    block = build_sql_requirements_block(
        "Which customers have spent more than 1000 with us?",
        {
            "comparison_intent": "Customers whose total spending exceeds 1000.",
            "metric": "total amount spent",
        },
    )
    assert "HAVING" in block
    assert "1000" in block


def test_requirements_block_defaults_ranking_without_explicit_n():
    block = build_sql_requirements_block(
        "Which sellers generated the highest total revenue?",
        {"output_preference": "ranking"},
    )
    assert "LIMIT 10" in block


def test_phase4_user_prompt_includes_structured_intent_and_schema_slice():
    prompt = build_phase4_user_prompt(
        query="top 10 customers by spend",
        expanded_sentence="Rank top 10 customers by total spend.",
        schema_slice="TABLE customers (...)",
        dialect="mysql",
        structured_intent={"metric": "total amount spent", "output_preference": "ranking"},
    )
    assert "User question: top 10 customers by spend" in prompt
    assert "STRUCTURED INTENT" in prompt
    assert "total amount spent" in prompt
    assert "TABLE customers" in prompt
    assert "SQL REQUIREMENTS" in prompt


def test_phase4_regen_prompt_includes_validator_errors():
    prompt = build_phase4_regen_user_prompt(
        query="customers over 1000",
        expanded_sentence="Customers with spend over 1000.",
        schema_slice="TABLE customers (...)",
        dialect="mysql",
        errors="- Missing HAVING SUM(op.payment_value) > 1000",
        structured_intent={"metric": "total amount spent"},
    )
    assert "FIX THESE ERRORS" in prompt
    assert "HAVING SUM(op.payment_value) > 1000" in prompt


def test_system_prompt_mentions_limit_and_having_rules():
    system = format_system_prompt("mysql")
    assert "LIMIT 1000" in system
    assert "HAVING" in system
    assert "mysql" in system
    assert "INTENT DIMENSIONS" in system
    assert "TEMPORAL" in system


def test_requirements_block_includes_dimensions_and_temporal_breakdown():
    block = build_sql_requirements_block(
        "Which sellers are consistently receiving poor ratings over time?",
        {
            "metric": "share of poor ratings",
            "dimensions": ["seller", "time period"],
            "time_range": "assessing consistency over time",
        },
    )
    assert "seller" in block
    assert "time period" in block
    assert "Temporal breakdown" in block
    assert "Consistency" in block


def test_requirements_block_skips_temporal_for_clarified_aov_ranking():
    block = build_sql_requirements_block(
        "customers whose orders are consistently above a threshold",
        {
            "metric": "average order value per order",
            "dimensions": ["customer"],
            "time_range": "",
            "comparison_intent": "consistency of order spend against an above-threshold criterion",
            "intent_summary": (
                "Rank customers by average order value per order despite the raw query "
                "mentioning consistency above a threshold."
            ),
        },
    )
    assert "Direct aggregation" in block
    assert "customer" in block
    assert "Temporal breakdown" not in block
    assert "HAVING" not in block


def test_requirements_block_does_not_invent_threshold_without_numeric_cutoff():
    block = build_sql_requirements_block(
        "customers whose orders are consistently above a threshold",
        {
            "metric": "average order value per order",
            "dimensions": ["customer"],
            "comparison_intent": "consistency against an above-threshold criterion",
        },
    )
    assert "Aggregate filter" not in block


def test_enrich_validation_feedback_removes_temporal_when_validator_flags_year_averaging():
    feedback = enrich_validation_feedback(
        [
            "The query unnecessarily groups by order year and then averages yearly customer averages.",
        ],
        structured_intent={
            "metric": "average order value per order",
            "dimensions": ["customer"],
            "time_range": "",
        },
        query="customers whose orders are consistently above a threshold",
    )
    assert "Remove calendar time buckets" in feedback
    assert "Add an explicit time bucket" not in feedback


def test_enrich_validation_feedback_adds_alias_scope_hint():
    feedback = enrich_validation_feedback(
        [
            "ALIAS_OUT_OF_SCOPE: qualifier `order_items` is shadowed in this scope; use `oi` instead.",
        ],
        structured_intent={"dimensions": ["seller"]},
        query="Which sellers have poor ratings?",
    )
    assert "REPAIR HINTS" in feedback
    assert "same table aliases" in feedback


def test_enrich_validation_feedback_adds_structured_hints():
    feedback = enrich_validation_feedback(
        [
            "The intent requires results evaluated across time periods, but the query groups only by seller.",
            "The query counts distinct order dates as periods_observed.",
        ],
        structured_intent={
            "dimensions": ["seller", "time period"],
            "time_range": "assessing consistency over time",
        },
        query="Which sellers are consistently receiving poor ratings?",
    )
    assert "REPAIR HINTS" in feedback
    assert "time bucket" in feedback.lower()
    assert "seller" in feedback
