from nlsql.supervisor.feedback_node import (
    _keep_examples_for_decision,
    _keep_rules_for_decision,
)


def test_no_match_drops_rules_and_examples():
    rules = [{"text": "WHEN products DO use products", "score": 0.8}]
    examples = [{"source_question": "top products", "approved_sql": "SELECT 1", "score": 0.7}]
    hints = {"table_hints": ["products"], "exclude_tables": [], "column_hints": [], "filter_hints": []}
    assert _keep_rules_for_decision(rules, "no_match", hints, None) == []
    assert _keep_examples_for_decision(examples, "no_match", hints, None) == []


def test_hints_only_keeps_topic_rule_not_unrelated():
    rules = [
        {"text": "WHEN top products DO use products table", "score": 0.8},
        {"text": "WHEN customer spend DO use customers", "score": 0.7},
    ]
    hints = {"table_hints": ["products"], "exclude_tables": [], "column_hints": [], "filter_hints": []}
    kept = _keep_rules_for_decision(rules, "hints_only", hints, None)
    assert len(kept) == 1
    assert "products" in kept[0]["text"]


def test_no_match_preserves_explicit_always_apply_rule():
    rules = [
        {"text": "Never query archived rows", "score": 0.1, "always_apply": True},
        {"text": "Use products for top products", "score": 0.8, "always_apply": False},
    ]

    kept = _keep_rules_for_decision(rules, "no_match", {}, None)

    assert kept == [rules[0]]
