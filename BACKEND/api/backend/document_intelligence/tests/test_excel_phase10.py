"""Phase 10 Excel exit criteria: gold retrieval + answer + citation gate."""
from __future__ import annotations

from pathlib import Path

import pytest

from document_intelligence.answer import answer_question
from document_intelligence.excel_eval import (
    PASS_RATE_GATE,
    build_pack_from_workbook,
    evaluate_excel_answers,
    evaluate_excel_retrieval,
    load_excel_gold,
    run_phase10_eval,
)
from document_intelligence.excel_fixture import build_financials_qa_workbook
from document_intelligence.excel_mapping import parsed_from_openpyxl
from document_intelligence.index import ChunkIndex

GOLD = Path(__file__).parent / "fixtures" / "excel_retrieval_gold.json"


def _pack(tmp_path: Path):
    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    return build_pack_from_workbook(xlsx, filename="financials.xlsx")


def test_excel_gold_retrieval_meets_gate(tmp_path: Path):
    gold = load_excel_gold(GOLD)
    pack = _pack(tmp_path)
    index = ChunkIndex.build(pack, with_dense=False)

    def search_fn(query: str, k: int):
        return index.search_tuples(query, k, mode="bm25")

    report = evaluate_excel_retrieval(pack, gold, search_fn, top_k=5)
    assert report["summary"]["pass_rate"] >= PASS_RATE_GATE, report["results"]


def test_excel_gold_answers_meets_gate(tmp_path: Path):
    gold = load_excel_gold(GOLD)
    pack = _pack(tmp_path)
    index = ChunkIndex.build(pack, with_dense=False)
    report = evaluate_excel_answers(index, gold, top_k=5)
    assert report["summary"]["pass_rate"] >= PASS_RATE_GATE, report["results"]


def test_excel_answer_uses_workbook_citations_not_pages(tmp_path: Path):
    pack = _pack(tmp_path)
    index = ChunkIndex.build(pack, with_dense=False)
    result = answer_question("Q1 sales revenue", index, top_k=3)
    assert not result.abstained
    assert result.table_cell_citations
    assert any("sheet:Revenue" in p for p in result.table_cell_citations)
    assert all("p." not in p for p in result.table_cell_citations)


def test_formula_without_cache_recorded(tmp_path: Path):
    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    parsed = parsed_from_openpyxl(xlsx, document_id="fin1", filename="financials.xlsx")
    assert any("formula without cached value" in e for e in parsed.errors)


def test_duplicate_columns_recorded(tmp_path: Path):
    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    parsed = parsed_from_openpyxl(xlsx, document_id="fin1", filename="financials.xlsx")
    assert any("duplicate column names" in e for e in parsed.errors)


def test_run_phase10_eval_cli(tmp_path: Path, monkeypatch):
    out = tmp_path / "report.json"
    monkeypatch.setattr(
        "document_intelligence.excel_eval.run_phase10_eval",
        lambda *a, **k: {
            "retrieval": {"summary": {"meets_gate": True, "pass_rate": 1.0, "passed": 14, "total": 15}},
            "answers": {"summary": {"meets_gate": True, "pass_rate": 1.0, "passed": 14, "total": 14}},
            "exit_criteria": {"retrieval_meets_gate": True, "answers_meets_gate": True},
        },
    )
    from document_intelligence.excel_eval import main

    assert main(["--out", str(out)]) == 0


@pytest.mark.parametrize("query,needle,sheet,row,col", [
    ("Q1 sales", "1250000", "Revenue", 1, 1),
    ("Payroll expense", "450000", "Expenses", 1, 1),
])
def test_excel_retrieval_individual_hits(
    tmp_path: Path, query: str, needle: str, sheet: str, row: int, col: int
):
    pack = _pack(tmp_path)
    index = ChunkIndex.build(pack, with_dense=False)
    hits = index.search(query, top_k=5, mode="bm25")
    assert hits
    assert needle in hits[0]["text_preview"]
    assert f"sheet:{sheet}" in hits[0]["citation"]


def test_phase10_full_eval_integration(tmp_path: Path):
    xlsx = build_financials_qa_workbook(tmp_path / "financials_qa.xlsx")
    report = run_phase10_eval(GOLD, workbook_path=xlsx)
    assert report["exit_criteria"]["retrieval_meets_gate"]
    assert report["exit_criteria"]["answers_meets_gate"]
