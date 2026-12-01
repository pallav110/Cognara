"""
LLM-generated embedding text for KB agents 4-11.

Agents call enrich_records_with_llm_embedding_text() after their normalization
loop to replace SQL-concatenated embeddingtext with LLM business prose,
consistent with agents 1-3 which already do this inline.

Full structureddata (including SQL, formulas, column paths) is sent to the LLM
as input context — richer context produces richer prose. SQL in INPUT is fine;
_strip_sql_leaks() guards the OUTPUT.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_EMBED_TEXT_PROMPT_TEMPLATE = """\
You generate semantic search text for business intelligence records.
Record type: "{record_type}"

You will receive raw structured data that may include SQL fragments, formulas, column paths,
and technical references. Use all of this as context to understand what the record represents.
Output ONLY pure business prose — no SQL, no code, no technical symbols in the output.

STRICT RULES — no exceptions:
1. Natural business language only. No SQL, no code, no operators (>, =, !=) in output.
2. No column paths (table.column) or schema references in output.
3. Describe business MEANING, not how it is computed.
4. First describe the business explanation/meaning. At the very end of the description (after the business explanation), include "Also known as:" with 3-6 common business synonyms or alternative names for what this record represents. Do NOT put "Also known as:" at the beginning.
5. 2-4 sentences per record. Dense business vocabulary.
6. Do not prefix output with the type label ("metric:", "KPI:") — pure prose only.

Input records — process ALL entries, return SAME COUNT in the "texts" array:
{json_input}"""

_SQL_LEAK_RE = re.compile(
    r"\b(SELECT|FROM|WHERE|CASE|WHEN|THEN|GROUP\s+BY|ORDER\s+BY|"
    r"COUNT\s*\(|SUM\s*\(|AVG\s*\(|JOIN|INNER|LEFT|RIGHT|HAVING|UNION)\b",
    re.IGNORECASE,
)


def _strip_sql_leaks(text: str) -> str:
    """Remove sentences containing SQL keywords. Returns empty string if all sentences are SQL."""
    if not text:
        return ""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    clean = [s for s in sentences if not _SQL_LEAK_RE.search(s)]
    return " ".join(clean)


def _truncate_strings(obj: Any, max_len: int = 500) -> Any:
    """Recursively truncate long strings in a dict/list to cap prompt size."""
    if isinstance(obj, str):
        return obj[:max_len] if len(obj) > max_len else obj
    if isinstance(obj, dict):
        return {k: _truncate_strings(v, max_len) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_truncate_strings(v, max_len) for v in obj]
    return obj


async def enrich_records_with_llm_embedding_text(
    records: List[Dict], record_type: str
) -> None:
    """Replace embeddingtext with LLM business prose for a list of same-type records.

    Sends full structureddata as LLM input context — SQL/formulas/column paths
    are valid input that helps the LLM write richer prose. _strip_sql_leaks()
    removes any SQL that leaks into the output.

    Mutates records in-place. Falls back to existing embeddingtext per-record on any failure.
    Batches the records to prevent context size limit errors or output truncation failures.
    """
    if not records:
        return

    try:
        from knowledge_base.utils.llm_provider import get_llm_lite
        from knowledge_base.models.agent_outputs import EmbeddingTextBatch
    except ImportError as exc:
        logger.error("[EMBED_TEXT] Import failed: %s", exc)
        return

    BATCH_SIZE = 30
    batches = [records[i:i + BATCH_SIZE] for i in range(0, len(records), BATCH_SIZE)]

    logger.info(
        "[EMBED_TEXT] '%s': enriching %d records in %d batches",
        record_type, len(records), len(batches),
    )

    overridden = 0
    for b_idx, batch in enumerate(batches):
        fields_list = []
        for record in batch:
            sd = record.get("structureddata") or {}
            if record_type == "table":
                # Build structural input so the LLM synthesises from schema facts,
                # not just paraphrases business_purpose (which lives separately).
                meta = record.get("metadata") or {}
                entry = {
                    "tablename": sd.get("tablename", ""),
                    "tabletype": sd.get("tabletype", ""),
                    "primarykey": sd.get("primarykey", []),
                    "foreignkeys": sd.get("foreignkeys", []),
                    "hasstatuscolumn": sd.get("hasstatuscolumn", False),
                    "hastimecolumns": sd.get("hastimecolumns", False),
                    "row_grain": sd.get("row_grain", {}),
                    "columns": meta.get("columns", []),
                    "business_context": sd.get("business_purpose", ""),
                }
                fields_list.append(_truncate_strings(entry))
            else:
                fields_list.append(_truncate_strings(sd))

        prompt = _EMBED_TEXT_PROMPT_TEMPLATE.format(
            record_type=record_type,
            json_input=json.dumps(fields_list, ensure_ascii=False),
        )

        try:
            structured_llm = get_llm_lite().with_structured_output(
                EmbeddingTextBatch,
                method="function_calling",
            )
            result: EmbeddingTextBatch = await structured_llm.ainvoke(prompt)
            texts = result.texts

            for i, record in enumerate(batch):
                if i < len(texts) and texts[i]:
                    clean = _strip_sql_leaks(texts[i])
                    if clean:
                        record["embeddingtext"] = clean
                        if record_type == "table":
                            sd = record.setdefault("structureddata", {})
                            sd["business_purpose"] = clean
                            ann = sd.setdefault("annotations", {})
                            if isinstance(ann, dict):
                                ann["businesspurpose"] = clean
                        overridden += 1
        except Exception as exc:
            logger.error(
                "[EMBED_TEXT] LLM enrichment failed for '%s' batch %d/%d: %s",
                record_type, b_idx + 1, len(batches), exc,
            )

    logger.info(
        "[EMBED_TEXT] '%s': final %d/%d records successfully enriched with LLM prose",
        record_type, overridden, len(records),
    )
