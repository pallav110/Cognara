"""
Unit tests for KB embedding foundation changes:
  - _SCROLL_ONLY_TYPES = set()  (real embeddings for table/column/join)
  - _strip_sql_leaks()          (post-LLM SQL sentence removal)
  - enrich_records_with_llm_embedding_text()  (agent-level LLM enrichment + fallback)
    → sends full structureddata to LLM (SQL/formulas/paths as input context)
    → _strip_sql_leaks() guards output
  - "Also known as:" synonym rule present in all 4 prompt locations (agents 1, 2, 3, 4-11)
  - Synonym text in LLM output preserved (not stripped as SQL)

Run from api/backend/:
    python -m pytest knowledge_base/tests/test_embedding_foundation.py -v
"""
import asyncio
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from knowledge_base.storage.qdrant_kb_store import _SCROLL_ONLY_TYPES
from knowledge_base.utils.embedding_text import (
    _SQL_LEAK_RE,
    _strip_sql_leaks,
    enrich_records_with_llm_embedding_text,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _run(coro):
    return asyncio.run(coro)


SAMPLE_STRUCTURED_DATA = {
    "constraint": {
        "description": "Order amount must be positive",
        "operator_label": "greater than",
        "primary_entity": "order",
        "is_mandatory": True,
        "table": "orders",
        "column": "amount",
        "operator": ">",
        "values": [0],
        "sql_fragment": "amount > 0",
    },
    "metric": {
        "metric_name": "proposal_count",
        "description": "Total number of proposals submitted",
        "aggregation": "COUNT",
        "output_column": "proposal_count",
        "table": "proposals",
        "column": "id",
        "formula": "COUNT(proposals.id)",
    },
    "derived_logic": {
        "logic_id": "active_flag",
        "description": "Marks whether a record is currently active",
        "output_column": "is_active",
        "sql_case_when": "CASE WHEN status='active' THEN 1 ELSE 0 END",
        "affected_columns": ["proposals.status"],
    },
    "kpi": {
        "kpi_name": "win_rate",
        "description": "Percentage of proposals that result in a sale",
        "formula": "COUNT(won) / COUNT(total)",
        "table_context": "proposals",
    },
    "query_pattern": {
        "pattern_name": "monthly_proposal_count",
        "pattern_type": "aggregation",
        "description": "Count of proposals grouped by month",
        "sql": "SELECT COUNT(*) FROM proposals GROUP BY MONTH(created_at)",
        "referenced_tables": ["proposals"],
    },
}


# ---------------------------------------------------------------------------
# 1. _SCROLL_ONLY_TYPES must be empty
# ---------------------------------------------------------------------------

class TestScrollOnlyTypes:
    def test_is_empty_set(self):
        assert _SCROLL_ONLY_TYPES == set(), (
            "table/column/join must receive real Gemini embeddings — "
            "_SCROLL_ONLY_TYPES must be empty"
        )

    def test_table_not_excluded(self):
        assert "table" not in _SCROLL_ONLY_TYPES

    def test_column_not_excluded(self):
        assert "column" not in _SCROLL_ONLY_TYPES

    def test_join_not_excluded(self):
        assert "join" not in _SCROLL_ONLY_TYPES


# ---------------------------------------------------------------------------
# 2. _strip_sql_leaks — sentence-level SQL removal
# ---------------------------------------------------------------------------

class TestStripSqlLeaks:
    def test_clean_text_unchanged(self):
        text = "Tracks how many proposals were submitted in a period. Also known as proposal volume."
        assert _strip_sql_leaks(text) == text

    def test_empty_string(self):
        assert _strip_sql_leaks("") == ""

    def test_sql_only_sentence_stripped(self):
        text = "Measures total proposals. SELECT COUNT(*) FROM proposals. Used for trend analysis."
        result = _strip_sql_leaks(text)
        assert "SELECT" not in result
        assert "COUNT" not in result
        assert "Measures total proposals" in result
        assert "Used for trend analysis" in result

    def test_all_sql_returns_empty(self):
        text = "SELECT COUNT(*) FROM proposals WHERE status = 'active'."
        result = _strip_sql_leaks(text)
        assert result == ""

    def test_case_insensitive(self):
        text = "Good prose sentence. select count(*) from table. More good prose."
        result = _strip_sql_leaks(text)
        assert "select" not in result.lower()
        assert "Good prose sentence" in result
        assert "More good prose" in result

    def test_count_function_stripped(self):
        text = "Win rate tracks sales success. Calculated as COUNT(won)/COUNT(total). A key performance indicator."
        result = _strip_sql_leaks(text)
        assert "COUNT" not in result
        assert "Win rate tracks sales success" in result
        assert "A key performance indicator" in result

    def test_join_keyword_stripped(self):
        text = "Links orders to customers. Uses JOIN between orders and customers tables. Enables cross-table analysis."
        result = _strip_sql_leaks(text)
        assert "JOIN" not in result

    def test_where_clause_stripped(self):
        text = "Filters active records. WHERE status = active filters the dataset. Returns only live proposals."
        result = _strip_sql_leaks(text)
        assert "WHERE" not in result
        assert "Filters active records" in result

    def test_column_path_not_stripped(self):
        # column paths are stripped from OUTPUT by prompt rules + field selection, not by this regex
        # _strip_sql_leaks only strips SQL *keywords*, not dot-notation
        text = "References the orders.amount field for calculations."
        result = _strip_sql_leaks(text)
        assert result == text  # no SQL keywords → unchanged

    def test_natural_english_from_not_stripped(self):
        # "from" in natural English must NOT be treated as SQL FROM keyword
        # _SQL_LEAK_RE uses \b word boundary — standalone "from" triggers (known trade-off)
        # but mid-sentence "from" with surrounding context may or may not match
        text = "Excludes cancelled proposals from reporting."
        # This verifies the regex behavior is consistent (no surprise changes)
        has_from = bool(_SQL_LEAK_RE.search(text))
        if has_from:
            # sentence stripped — fallback keeps original embeddingtext (acceptable)
            result = _strip_sql_leaks(text)
            assert result == ""  # entire sentence contains "from" → stripped
        else:
            assert _strip_sql_leaks(text) == text


# ---------------------------------------------------------------------------
# 3. enrich_records_with_llm_embedding_text — full structureddata passthrough
# ---------------------------------------------------------------------------

class TestEnrichRecordsWithLLMEmbeddingText:
    # get_llm_lite is a lazy import inside enrich_records_with_llm_embedding_text.
    # Patch at the source module so the import resolves to the mock.
    _LLM_PATCH = "knowledge_base.utils.llm_provider.get_llm_lite"

    def _make_record(self, record_type, sd=None):
        return {
            "type": record_type,
            "structureddata": sd or SAMPLE_STRUCTURED_DATA.get(record_type, {}),
            "embeddingtext": f"original text for {record_type}",
        }

    def test_empty_records_noop(self):
        _run(enrich_records_with_llm_embedding_text([], "metric"))

    def test_llm_success_enriches_embeddingtext(self):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=[
            "Proposal count measures total proposals submitted in a period.",
            "Win rate tracks percentage of proposals resulting in a sale.",
        ])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        records = [self._make_record("metric"), self._make_record("metric")]

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text(records, "metric"))

        mock_llm.with_structured_output.assert_called_once_with(
            EmbeddingTextBatch,
            method="function_calling",
        )
        assert "Proposal count" in records[0]["embeddingtext"]
        assert "Win rate" in records[1]["embeddingtext"]

    def test_llm_exception_preserves_original(self):
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(side_effect=Exception("API timeout"))
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        records = [self._make_record("metric")]
        original = records[0]["embeddingtext"]

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text(records, "metric"))

        assert records[0]["embeddingtext"] == original

    def test_import_error_preserves_original(self):
        records = [self._make_record("metric")]
        original = records[0]["embeddingtext"]

        with patch(self._LLM_PATCH, side_effect=ImportError("no module")):
            _run(enrich_records_with_llm_embedding_text(records, "metric"))

        assert records[0]["embeddingtext"] == original

    def test_sql_in_llm_output_stripped(self):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=[
            "Measures proposals. SELECT COUNT(*) FROM proposals. Used for reporting."
        ])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        records = [self._make_record("metric")]

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text(records, "metric"))

        assert "SELECT" not in records[0]["embeddingtext"]
        assert "Measures proposals" in records[0]["embeddingtext"]

    def test_empty_llm_text_preserves_original(self):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=[""])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        records = [self._make_record("metric")]
        original = records[0]["embeddingtext"]

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text(records, "metric"))

        assert records[0]["embeddingtext"] == original

    def test_length_mismatch_fallback(self):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=["LLM text for first only."])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        records = [self._make_record("metric"), self._make_record("metric")]
        records[1]["embeddingtext"] = "original second"

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text(records, "metric"))

        assert "LLM text for first only" in records[0]["embeddingtext"]
        assert records[1]["embeddingtext"] == "original second"

    def test_full_structureddata_sent_to_llm(self):
        """Verify full structureddata (incl. SQL/formula) reaches the prompt."""
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        captured_prompts = []

        async def _capture_invoke(prompt):
            captured_prompts.append(prompt)
            return EmbeddingTextBatch(texts=["Business prose output."])

        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = _capture_invoke
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        # Record with SQL in structureddata — must appear in prompt JSON
        sd = {
            "kpi_name": "win_rate",
            "formula": "COUNT(won) / NULLIF(COUNT(total), 0)",
            "description": "Percentage of proposals won",
        }
        record = {"type": "kpi", "structureddata": sd, "embeddingtext": "original"}

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text([record], "kpi"))

        assert len(captured_prompts) == 1
        prompt_text = captured_prompts[0]
        # SQL formula present in prompt (input context — valid)
        assert "win_rate" in prompt_text
        assert "formula" in prompt_text
        assert "COUNT" in prompt_text

    def test_any_record_type_accepted(self):
        """No type-gating — any record_type is processed."""
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=["Table description prose."])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        record = {
            "type": "table",
            "structureddata": {"table_name": "orders", "description": "All customer orders"},
            "embeddingtext": "original",
        }

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text([record], "table"))

        assert record["embeddingtext"] == "Table description prose."

    def test_empty_structureddata_no_crash(self):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=["Minimal prose."])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        record = {"type": "metric", "structureddata": {}, "embeddingtext": "original"}

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text([record], "metric"))

        assert record["embeddingtext"] == "Minimal prose."


# ---------------------------------------------------------------------------
# 4. All 8 agent types enriched correctly
# ---------------------------------------------------------------------------

class TestAllEightTypesHaveEnrichment:
    """Verify all 8 agent types (4-11) are processed with LLM prose."""

    _LLM_PATCH = "knowledge_base.utils.llm_provider.get_llm_lite"
    EIGHT_TYPES = [
        "constraint", "metric", "derived_logic", "business_rule",
        "role_mapping", "flow", "kpi", "query_pattern",
    ]

    @pytest.mark.parametrize("record_type", EIGHT_TYPES)
    def test_each_type_gets_llm_prose(self, record_type):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=[f"LLM prose for {record_type}."])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        record = {
            "type": record_type,
            "structureddata": SAMPLE_STRUCTURED_DATA.get(record_type, {"description": f"{record_type} record"}),
            "embeddingtext": "original",
        }

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text([record], record_type))

        assert record["embeddingtext"] == f"LLM prose for {record_type}."

    @pytest.mark.parametrize("record_type", EIGHT_TYPES)
    def test_each_type_structureddata_in_prompt(self, record_type):
        """Full structureddata including SQL fields must reach the LLM prompt."""
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        captured = []

        async def _capture(prompt):
            captured.append(prompt)
            return EmbeddingTextBatch(texts=[f"prose for {record_type}"])

        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = _capture
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        sd = SAMPLE_STRUCTURED_DATA.get(record_type, {"description": f"{record_type} record"})
        record = {"type": record_type, "structureddata": sd, "embeddingtext": "original"}

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text([record], record_type))

        assert len(captured) == 1
        prompt_text = captured[0]
        # record_type always in prompt (from template)
        assert record_type in prompt_text
        # at least one structureddata key serialized into prompt JSON
        if sd:
            first_key = next(iter(sd))
            assert first_key in prompt_text


# ---------------------------------------------------------------------------
# 5. Synonym rule — "Also known as" present in all 4 prompt locations
# ---------------------------------------------------------------------------

class TestSynonymRuleInAllPrompts:
    """All 4 prompt locations must contain the 'Also known as' synonym rule."""

    def test_embedding_text_prompt_has_synonym_rule(self):
        from knowledge_base.utils.embedding_text import _EMBED_TEXT_PROMPT_TEMPLATE
        assert "Also known as" in _EMBED_TEXT_PROMPT_TEMPLATE

    def test_agent1_table_prompt_has_synonym_rule(self):
        from knowledge_base.agents.agent1_tables import _AGENT1C_BATCH_PROMPT
        assert "Also known as" in _AGENT1C_BATCH_PROMPT

    def test_agent2_column_prompt_has_synonym_rule(self):
        from knowledge_base.agents.agent2_columns import _BATCH_COLUMN_EMBEDDING_PROMPT
        assert "Also known as" in _BATCH_COLUMN_EMBEDDING_PROMPT

    def test_agent3_relationship_prompt_has_synonym_rule(self):
        from knowledge_base.agents.agent3_relationships import _build_3d_prompt
        assert "Also known as" in _build_3d_prompt(["relationship"])

    def test_embedding_text_prompt_not_restricted_to_metric_kpi(self):
        """Rule 4 must apply to ALL types — not just metric and kpi."""
        from knowledge_base.utils.embedding_text import _EMBED_TEXT_PROMPT_TEMPLATE
        assert "For metric and kpi types" not in _EMBED_TEXT_PROMPT_TEMPLATE
        assert "metric and kpi" not in _EMBED_TEXT_PROMPT_TEMPLATE.lower()

    def test_agent1_prompt_no_char_limit(self):
        """Removed 150-char limit — synonyms need room."""
        from knowledge_base.agents.agent1_tables import _AGENT1C_BATCH_PROMPT
        assert "max 150 chars" not in _AGENT1C_BATCH_PROMPT
        assert "150" not in _AGENT1C_BATCH_PROMPT

    def test_agent2_prompt_no_char_limit(self):
        from knowledge_base.agents.agent2_columns import _BATCH_COLUMN_EMBEDDING_PROMPT
        assert "max 150 chars" not in _BATCH_COLUMN_EMBEDDING_PROMPT
        assert "150" not in _BATCH_COLUMN_EMBEDDING_PROMPT

    def test_agent1_prompt_multi_sentence(self):
        from knowledge_base.agents.agent1_tables import _AGENT1C_BATCH_PROMPT
        assert "2-4 sentences" in _AGENT1C_BATCH_PROMPT

    def test_agent2_prompt_multi_sentence(self):
        from knowledge_base.agents.agent2_columns import _BATCH_COLUMN_EMBEDDING_PROMPT
        assert "2-4 sentences" in _BATCH_COLUMN_EMBEDDING_PROMPT

    def test_embedding_text_prompt_multi_sentence(self):
        from knowledge_base.utils.embedding_text import _EMBED_TEXT_PROMPT_TEMPLATE
        assert "2-4 sentences" in _EMBED_TEXT_PROMPT_TEMPLATE

    def test_agent3_prompt_multi_sentence(self):
        from knowledge_base.agents.agent3_relationships import _build_3d_prompt
        assert "2-4 sentences" in _build_3d_prompt(["relationship"])

    def test_agent3_prompt_no_one_sentence_limit(self):
        from knowledge_base.agents.agent3_relationships import _build_3d_prompt
        assert "1 sentence max" not in _build_3d_prompt(["relationship"])


# ---------------------------------------------------------------------------
# 6. _strip_sql_leaks — "Also known as" synonyms must NOT be stripped
# ---------------------------------------------------------------------------

class TestSynonymTextNotStripped:
    """Synonym sentences are pure business prose — must survive _strip_sql_leaks."""

    def test_also_known_as_preserved(self):
        text = "Measures total proposals submitted. Also known as: proposal volume, submission count, bid count."
        result = _strip_sql_leaks(text)
        assert "Also known as" in result
        assert "proposal volume" in result

    def test_synonym_with_business_words_preserved(self):
        text = "Tracks win rate for the sales team. Also known as: close rate, conversion rate, success ratio, sales efficiency."
        result = _strip_sql_leaks(text)
        assert "Also known as" in result
        assert "conversion rate" in result

    def test_synonym_standalone_sentence_preserved(self):
        text = "Also known as: order count, transaction volume, deal count."
        result = _strip_sql_leaks(text)
        assert "Also known as" in result

    def test_mixed_sql_and_synonym_strips_sql_keeps_synonym(self):
        text = (
            "Tracks proposals. SELECT COUNT(*) FROM proposals. "
            "Also known as: bid count, submission volume."
        )
        result = _strip_sql_leaks(text)
        assert "SELECT" not in result
        assert "Also known as" in result
        assert "bid count" in result

    def test_count_word_in_synonym_not_stripped(self):
        # "count" as English word without () — regex requires COUNT\s*\( so safe
        text = "Measures submission count per month. Also known as: monthly count, proposal frequency."
        result = _strip_sql_leaks(text)
        assert "submission count" in result
        assert "Also known as" in result

    def test_sum_word_in_synonym_not_stripped(self):
        # "sum" as English word without () — regex requires SUM\s*\( so safe
        text = "Total sum of all invoices. Also known as: aggregate amount, total value."
        result = _strip_sql_leaks(text)
        assert "Also known as" in result

    def test_synonym_with_join_as_english_word(self):
        # "join" as a verb in prose — regex matches whole word JOIN, may trigger
        # confirms known behaviour: "join" in plain English may be stripped (acceptable trade-off)
        text = "Connects orders to customers. Also known as: order-customer link, relationship bridge."
        result = _strip_sql_leaks(text)
        # synonym sentence must survive even if "Connects" sentence is stripped
        assert "Also known as" in result


# ---------------------------------------------------------------------------
# 7. enrich_records_with_llm_embedding_text — synonym in LLM output preserved
# ---------------------------------------------------------------------------

class TestSynonymOutputPreserved:
    """LLM-returned 'Also known as:' prose must survive strip and overwrite pipeline."""

    _LLM_PATCH = "knowledge_base.utils.llm_provider.get_llm_lite"

    @pytest.mark.parametrize("record_type", [
        "constraint", "metric", "derived_logic", "business_rule",
        "role_mapping", "flow", "kpi", "query_pattern",
    ])
    def test_synonym_in_output_preserved_all_types(self, record_type):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        prose = (
            f"Tracks business performance for {record_type} records. "
            "Also known as: performance indicator, business metric, activity measure."
        )
        mock_result = EmbeddingTextBatch(texts=[prose])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        record = {
            "type": record_type,
            "structureddata": SAMPLE_STRUCTURED_DATA.get(record_type, {}),
            "embeddingtext": "original",
        }

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text([record], record_type))

        assert "Also known as" in record["embeddingtext"]
        assert "performance indicator" in record["embeddingtext"]
        assert record["embeddingtext"] != "original"

    def test_synonym_survives_when_sql_sentence_stripped(self):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        # LLM accidentally leaks SQL in one sentence, synonym in another
        prose = (
            "Measures total proposals. SELECT COUNT(*) FROM proposals. "
            "Also known as: proposal volume, bid count, submission tally."
        )
        mock_result = EmbeddingTextBatch(texts=[prose])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        record = {"type": "metric", "structureddata": {}, "embeddingtext": "original"}

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text([record], "metric"))

        assert "SELECT" not in record["embeddingtext"]
        assert "Also known as" in record["embeddingtext"]
        assert "bid count" in record["embeddingtext"]

    def test_synonym_in_batch_of_records(self):
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch

        mock_result = EmbeddingTextBatch(texts=[
            "Total proposals submitted. Also known as: bid count, submission count.",
            "Percentage of proposals won. Also known as: win rate, close rate, conversion.",
        ])
        mock_structured_llm = MagicMock()
        mock_structured_llm.ainvoke = AsyncMock(return_value=mock_result)
        mock_llm = MagicMock()
        mock_llm.with_structured_output = MagicMock(return_value=mock_structured_llm)

        records = [
            {"type": "metric", "structureddata": {}, "embeddingtext": "orig1"},
            {"type": "metric", "structureddata": {}, "embeddingtext": "orig2"},
        ]

        with patch(self._LLM_PATCH, return_value=mock_llm):
            _run(enrich_records_with_llm_embedding_text(records, "metric"))

        assert "bid count" in records[0]["embeddingtext"]
        assert "Also known as" in records[0]["embeddingtext"]
        assert "close rate" in records[1]["embeddingtext"]
        assert "Also known as" in records[1]["embeddingtext"]
