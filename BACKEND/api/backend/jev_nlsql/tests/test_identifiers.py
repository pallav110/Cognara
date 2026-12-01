"""Tests for identifier tokenization and matching."""

from __future__ import annotations

from jev_nlsql.identifiers import (
    has_structural_token,
    prefix_match,
    split_identifier,
    stem_tokens,
)


def test_split_identifier_handles_snake_kebab_camel():
    assert split_identifier("customer_id") == ["customer", "id"]
    assert split_identifier("customer-id") == ["customer", "id"]
    assert split_identifier("customerId") == ["customer", "id"]


def test_stem_tokens_drop_structural_tokens():
    assert stem_tokens("sales_rep_fk") == ["sales", "rep"]
    assert stem_tokens("contact_id") == ["contact"]


def test_has_structural_token():
    assert has_structural_token("vendor_fk") is True
    assert has_structural_token("display_name") is False


def test_prefix_match_requires_minimum_length():
    assert prefix_match("purchase", "purchase_orders") is True
    assert prefix_match("po", "purchase_orders") is False
