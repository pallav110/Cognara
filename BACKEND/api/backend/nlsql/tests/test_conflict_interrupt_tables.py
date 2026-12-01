import pytest

from nlsql.supervisor.conflict_interrupt import (
    _claimed_tables,
    _is_unsure,
    _offer_question,
    _plausible_table_names,
    _wants_tables,
)


def test_rejects_full_sentence_query():
    tables = ["products", "customers", "fact_sales"]
    assert _plausible_table_names("Give me total revenue.", tables) == []


def test_accepts_exact_and_comma_list():
    tables = ["products", "customers", "fact_sales"]
    assert _plausible_table_names("products", tables) == ["products"]
    assert _plausible_table_names("products, customers", tables) == ["products", "customers"]


def test_finds_table_name_inside_short_phrase():
    tables = ["products", "customers"]
    assert _plausible_table_names("use the products table", tables) == ["products"]


def test_i_dont_know_is_not_a_table_name():
    tables = ["products", "vendors"]
    assert _plausible_table_names("I don't know", tables) == []
    assert _is_unsure("I don't know")
    assert _is_unsure("idk")
    assert _is_unsure("pick for me")
    assert _is_unsure("how am I supposed to know")
    assert _is_unsure("how would I know")
    assert _is_unsure("no clue")


def test_show_relevant_tables_is_detected():
    assert _wants_tables("can u tell me the relevant tables?")
    assert _wants_tables("show me the tables you found")
    assert not _wants_tables("how many vendors")


def test_claimed_tables_prefers_committed_then_candidates():
    failure = {
        "details": {
            "committed_tables": ["vendors"],
            "candidate_tables": ["vendors", "organizations"],
        }
    }
    assert _claimed_tables({}, failure) == ["vendors", "organizations"]


def test_only_real_tables_drops_i_dont_know():
    from nlsql.supervisor.conflict_interrupt import _only_real_tables

    assert _only_real_tables(["I don't know", "vendors"], ["vendors", "orgs"]) == ["vendors"]
    assert _only_real_tables(["how am I supposed to know"], ["vendors"]) == []


def test_offer_question_lists_found_tables():
    text = _offer_question(["vendors", "organizations"])
    assert "vendors" in text
    assert "organizations" in text
    assert "pick" in text.lower()


@pytest.mark.asyncio
async def test_no_claimed_tables_is_terminal_miss_not_an_interrupt():
    from unittest.mock import AsyncMock, patch
    from nlsql.supervisor.conflict_interrupt import conflict_interrupt_node

    with patch("nlsql.supervisor.conflict_interrupt.interrupt") as mock_interrupt, patch(
        "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
        new=AsyncMock(),
    ):
        out = await conflict_interrupt_node({
            "grounding_conflict": {"entity": "all", "hint_table": "", "semantic_table": ""},
            "grounding_failure": {"message": "I found possible data sources, but not enough evidence."},
            "hints": {"table_hints": []},
            "available_tables": ["orders", "vendors"],
        })
    mock_interrupt.assert_not_called()
    assert "I found possible data sources" in out["final_response"]
    assert out["hints"]["table_hints"] == []


@pytest.mark.asyncio
async def test_i_dont_know_never_written_to_table_hints():
    from unittest.mock import AsyncMock, patch
    from nlsql.supervisor.conflict_interrupt import conflict_interrupt_node

    replies = iter(["I don't know", "how am I supposed to know"])
    with patch(
        "nlsql.supervisor.conflict_interrupt.interrupt",
        side_effect=lambda *_a, **_k: next(replies),
    ), patch(
        "nlsql.supervisor.conflict_interrupt.adispatch_custom_event",
        new=AsyncMock(),
    ), patch(
        "nlsql.supervisor.conflict_interrupt.refresh_intent_after_clarification",
        new=AsyncMock(return_value={}),
    ):
        out = await conflict_interrupt_node({
            "grounding_conflict": {"entity": "all", "hint_table": "", "semantic_table": ""},
            "grounding_failure": {
                "code": "FILTER_VALUE_NOT_RESOLVED",
                "message": "I found the relevant table (vendors).",
                "details": {
                    "committed_tables": ["vendors"],
                    "candidate_tables": ["vendors", "organizations"],
                },
            },
            "hints": {"table_hints": []},
            "available_tables": ["vendors", "organizations"],
        })
    hints = out["hints"]["table_hints"]
    assert "I don't know" not in hints
    assert "how am I supposed to know" not in hints
    assert hints == ["vendors"]
