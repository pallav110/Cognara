#!/usr/bin/env python3
"""Baseline: ask GPT-5.6 Luna to extract joins from a full DDL schema and score the result."""

from __future__ import annotations

import argparse
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

import _setup  # noqa: F401
from paths import DEFAULT_DDL, DEFAULT_JOINS_FIXTURE, ENV_FILE

from jev_nlsql.ddl_adapter import load_catalog_from_ddl

JOIN_LINE_RE = re.compile(
    r"^\s*[`\"]?(\w+)[`\"]?\.\s*[`\"]?(\w+)[`\"]?\s*=\s*[`\"]?(\w+)[`\"]?\.\s*[`\"]?(\w+)[`\"]?\s*$",
    re.IGNORECASE,
)

PROMPT_TEMPLATE = """You are given a SQL DDL schema export.

Extract every foreign-key-like join relationship you can infer between tables
(for example columns ending in _fk, _id, or other reference-style names, even when
no FOREIGN KEY constraint is declared in the DDL).

Output format — one join per line, nothing else:
child_table.child_column = parent_table.parent_column

Rules:
- Use only table and column names that appear in the schema below.
- One equality predicate per line.
- No numbering, bullets, markdown, or explanation.
- Include self-references when appropriate.

Schema:
{schema}
"""


@dataclass(frozen=True)
class ParsedJoin:
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    raw_line: str

    def key(self) -> tuple[str, str, str, str]:
        return (self.left_table, self.left_column, self.right_table, self.right_column)

    def predicate(self) -> str:
        return f"{self.left_table}.{self.left_column} = {self.right_table}.{self.right_column}"


@dataclass(frozen=True)
class FixtureEdge:
    left_table: str
    left_column: str
    right_table: str
    right_column: str
    schema_valid: bool = True

    def key(self) -> tuple[str, str, str, str]:
        return (self.left_table, self.left_column, self.right_table, self.right_column)

    @classmethod
    def parse_line(cls, line: str) -> FixtureEdge | None:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            return None
        left, right = line.split("=", 1)
        left_parts = left.strip().split(".")
        right_parts = right.strip().split(".")
        if len(left_parts) != 2 or len(right_parts) != 2:
            return None
        return cls(
            left_table=left_parts[0].strip(),
            left_column=left_parts[1].strip(),
            right_table=right_parts[0].strip(),
            right_column=right_parts[1].strip(),
        )


def load_fixture(path: Path, catalog) -> tuple[list[FixtureEdge], int, int]:
    known_tables = set(catalog.tables)
    evaluable: list[FixtureEdge] = []
    skipped_alias = 0
    schema_invalid = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        edge = FixtureEdge.parse_line(line)
        if edge is None:
            continue
        if edge.left_table not in known_tables or edge.right_table not in known_tables:
            skipped_alias += 1
            continue
        left_ok = edge.left_column in catalog.tables[edge.left_table].columns
        right_ok = edge.right_column in catalog.tables[edge.right_table].columns
        schema_valid = left_ok and right_ok
        if not schema_valid:
            schema_invalid += 1
        evaluable.append(
            FixtureEdge(
                left_table=edge.left_table,
                left_column=edge.left_column,
                right_table=edge.right_table,
                right_column=edge.right_column,
                schema_valid=schema_valid,
            )
        )
    return evaluable, skipped_alias, schema_invalid


def get_lite_llm():
    try:
        from services.llm_provider import get_llm_lite

        return get_llm_lite()
    except Exception:
        from dotenv import dotenv_values
        from langchain_openai import ChatOpenAI

        env = dotenv_values(str(ENV_FILE))
        api_key = env.get("OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise SystemExit(
                "OPENAI_API_KEY not found. Set it in backend/.env or configure runtime settings."
            )
        return ChatOpenAI(
            model="gpt-5.6-luna",
            api_key=api_key,
            temperature=0,
            reasoning_effort="none",
            max_retries=2,
            timeout=300,
        )


def parse_join_lines(text: str) -> tuple[list[ParsedJoin], list[str]]:
    parsed: list[ParsedJoin] = []
    unparsed: list[str] = []
    seen: set[tuple[str, str, str, str]] = set()

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("```"):
            continue
        match = JOIN_LINE_RE.match(line)
        if not match:
            if "=" in line and "." in line:
                unparsed.append(line)
            continue
        join = ParsedJoin(
            left_table=match.group(1),
            left_column=match.group(2),
            right_table=match.group(3),
            right_column=match.group(4),
            raw_line=line,
        )
        if join.key() in seen:
            continue
        seen.add(join.key())
        parsed.append(join)
    return parsed, unparsed


def is_schema_valid(join: ParsedJoin, catalog) -> bool:
    left = catalog.tables.get(join.left_table)
    right = catalog.tables.get(join.right_table)
    if left is None or right is None:
        return False
    return join.left_column in left.columns and join.right_column in right.columns


def extract_joins_with_llm(schema_text: str) -> tuple[str, float]:
    llm = get_lite_llm()
    prompt = PROMPT_TEMPLATE.format(schema=schema_text)
    started = time.perf_counter()
    response = llm.invoke(prompt)
    elapsed = time.perf_counter() - started
    content = response.content if hasattr(response, "content") else str(response)
    if isinstance(content, list):
        content = "".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in content
        )
    return str(content).strip(), elapsed


def print_report(
    *,
    model_label: str,
    elapsed_s: float,
    extracted: list[ParsedJoin],
    schema_valid: list[ParsedJoin],
    schema_invalid: list[ParsedJoin],
    unparsed_lines: list[str],
    fixture_edges: list[FixtureEdge],
    skipped_alias: int,
    schema_invalid_fixture: int,
    fixture_total: int,
) -> None:
    valid_truth = {edge.key() for edge in fixture_edges if edge.schema_valid}
    all_truth = {edge.key() for edge in fixture_edges}
    valid_extracted = {join.key() for join in schema_valid}

    true_positives = len(valid_extracted & valid_truth)
    false_positives = len(valid_extracted - valid_truth)
    false_negatives = len(valid_truth - valid_extracted)

    precision = true_positives / len(schema_valid) if schema_valid else 0.0
    recall = true_positives / len(valid_truth) if valid_truth else 0.0
    schema_valid_rate = len(schema_valid) / len(extracted) if extracted else 0.0

    print(f"\n=== LLM join extraction eval ({model_label}) ===")
    print(f"LLM call time: {elapsed_s:.1f}s")
    print(f"Parsed join lines: {len(extracted)}")
    print(f"Schema-valid joins: {len(schema_valid)} ({schema_valid_rate:.1%} of parsed)")
    print(f"Schema-invalid joins: {len(schema_invalid)}")
    print(f"Unparsed lines (looked like joins): {len(unparsed_lines)}")
    print(
        f"Fixture: {fixture_total} total, {len(fixture_edges)} evaluable, "
        f"{len(valid_truth)} schema-valid, {schema_invalid_fixture} schema-invalid fixture, "
        f"{skipped_alias} alias-skipped"
    )
    print(
        f"Precision vs schema-valid fixture: {precision:.3f} "
        f"({true_positives}/{len(schema_valid) or 0})"
    )
    print(
        f"Recall vs schema-valid fixture: {recall:.3f} "
        f"({true_positives}/{len(valid_truth) or 0})"
    )
    print(f"False positives (valid schema, not in fixture): {false_positives}")
    print(f"False negatives (fixture missed by LLM): {false_negatives}")
    print(
        f"Recall vs all evaluable fixture lines: "
        f"{len(valid_extracted & all_truth) / len(all_truth) if all_truth else 0:.3f}"
    )

    if schema_invalid[:10]:
        print("\nSample schema-invalid extractions:")
        for join in schema_invalid[:10]:
            print(f"  - {join.predicate()}")

    if unparsed_lines[:10]:
        print("\nSample unparsed LLM lines:")
        for line in unparsed_lines[:10]:
            print(f"  - {line}")

    missed = sorted(
        f"{lt}.{lc} = {rt}.{rc}"
        for lt, lc, rt, rc in (valid_truth - valid_extracted)
    )[:15]
    if missed:
        print("\nSample missed fixture joins:")
        for line in missed:
            print(f"  - {line}")

    extra = sorted(join.predicate() for join in schema_valid if join.key() not in valid_truth)[:15]
    if extra:
        print("\nSample extra schema-valid joins (not in fixture):")
        for line in extra:
            print(f"  - {line}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ddl", required=True, help="Path to SQL DDL export")
    parser.add_argument(
        "--fixture",
        required=True,
        help="Ground-truth join lines for recall/precision (evaluation only)",
    )
    parser.add_argument(
        "--response-file",
        help="Use a saved LLM response instead of calling the API",
    )
    parser.add_argument(
        "--save-response",
        help="Write raw LLM response to this path",
    )
    parser.add_argument(
        "--schema-file",
        help="Optional override for schema text sent to the LLM (defaults to full --ddl contents)",
    )
    args = parser.parse_args()

    ddl_path = Path(args.ddl)
    fixture_path = Path(args.fixture)
    if not ddl_path.is_file():
        raise SystemExit(f"DDL file not found: {ddl_path}")
    if not fixture_path.is_file():
        raise SystemExit(f"Fixture file not found: {fixture_path}")

    catalog = load_catalog_from_ddl(ddl_path)
    fixture_edges, skipped_alias, schema_invalid_fixture = load_fixture(fixture_path, catalog)
    fixture_total = sum(
        1
        for line in fixture_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    )

    schema_text = (
        Path(args.schema_file).read_text(encoding="utf-8")
        if args.schema_file
        else ddl_path.read_text(encoding="utf-8")
    )
    print(
        f"Schema payload: {len(schema_text):,} chars, "
        f"{len(catalog.tables)} tables in catalog"
    )

    if args.response_file:
        response_text = Path(args.response_file).read_text(encoding="utf-8")
        elapsed_s = 0.0
        model_label = f"cached response ({args.response_file})"
    else:
        print("Calling GPT-5.6 Luna...")
        response_text, elapsed_s = extract_joins_with_llm(schema_text)
        model_label = "gpt-5.6-luna"
        if args.save_response:
            out = Path(args.save_response)
            out.write_text(response_text, encoding="utf-8")
            print(f"Saved LLM response to {out}")

    extracted, unparsed = parse_join_lines(response_text)
    schema_valid = [join for join in extracted if is_schema_valid(join, catalog)]
    schema_invalid = [join for join in extracted if not is_schema_valid(join, catalog)]

    print_report(
        model_label=model_label,
        elapsed_s=elapsed_s,
        extracted=extracted,
        schema_valid=schema_valid,
        schema_invalid=schema_invalid,
        unparsed_lines=unparsed,
        fixture_edges=fixture_edges,
        skipped_alias=skipped_alias,
        schema_invalid_fixture=schema_invalid_fixture,
        fixture_total=fixture_total,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
