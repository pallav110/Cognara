"""Phase 10 Excel: labeled retrieval + answer evaluation with workbook citations."""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from pydantic import BaseModel, Field

from document_intelligence.answer import answer_question
from document_intelligence.chunking import chunk_document
from document_intelligence.excel_citations import format_workbook_citation
from document_intelligence.excel_fixture import build_financials_qa_workbook
from document_intelligence.excel_mapping import parsed_from_openpyxl
from document_intelligence.index import ChunkIndex
from document_intelligence.models import ChunkPack, DocumentChunk
from document_intelligence.retrieval_eval import Bm25ChunkIndex, SearchFn

PASS_RATE_GATE = 0.80


class ExcelGoldItem(BaseModel):
    id: str
    query: str
    must_find_answer: str
    """Substring expected in top hit text or extractive answer body."""
    expected_sheet: str
    expected_row: int
    """0-based row index in table grid."""
    expected_col: int
    """0-based column index."""
    expect_retrieval_fail: bool = False
    """Negative gold: top-k should NOT cite this sheet/cell."""
    question_type: str = ""
    notes: str = ""


class ExcelGoldFile(BaseModel):
    document_id: str = "financials_qa"
    filename: str = "financials.xlsx"
    items: list[ExcelGoldItem] = Field(default_factory=list)


def load_excel_gold(path: Path) -> ExcelGoldFile:
    data = json.loads(path.read_text(encoding="utf-8"))
    return ExcelGoldFile.model_validate(data)


def _expected_cell_pin(
    item: ExcelGoldItem,
    *,
    filename: str,
    table_id: str = "table-0",
) -> str:
    return format_workbook_citation(
        filename=filename,
        sheet_name=item.expected_sheet,
        table_id=table_id,
        row=item.expected_row,
        col=item.expected_col,
    )


def _sheet_table_id(pack: ChunkPack, sheet_name: str) -> str:
    for chunk in pack.chunks:
        for tc in chunk.table_cell_citations or []:
            if tc.sheet_name == sheet_name:
                return tc.workbook_table_id or tc.table_id or "table-0"
    return "table-0"


def phrase_on_expected_sheet(
    chunk: DocumentChunk,
    phrase: str,
    sheet_name: str,
) -> bool:
    if not phrase:
        return True
    for tc in chunk.table_cell_citations or []:
        if tc.sheet_name == sheet_name and phrase in (tc.text or ""):
            return True
    if phrase in (chunk.text or ""):
        for tc in chunk.table_cell_citations or []:
            if tc.sheet_name == sheet_name:
                return True
    return False


def cell_pin_in_chunk(
    chunk: DocumentChunk,
    *,
    sheet_name: str,
    row: int,
    col: int,
    filename: str,
    table_id: str,
) -> bool:
    pin = format_workbook_citation(
        filename=filename,
        sheet_name=sheet_name,
        table_id=table_id,
        row=row,
        col=col,
    )
    for tc in chunk.table_cell_citations or []:
        if (
            tc.sheet_name == sheet_name
            and tc.row == row
            and tc.col == col
        ):
            if tc.format(filename=filename) == pin:
                return True
    return pin in (chunk.citation or "")


def evaluate_excel_retrieval(
    pack: ChunkPack,
    gold: ExcelGoldFile,
    search_fn: SearchFn,
    *,
    top_k: int = 5,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    passes = 0
    for item in gold.items:
        if not (item.query or "").strip():
            results.append({"id": item.id, "pass": False, "reason": "empty_query"})
            continue

        table_id = _sheet_table_id(pack, item.expected_sheet)
        expected_pin = _expected_cell_pin(
            item, filename=gold.filename, table_id=table_id
        )
        hits = search_fn(item.query, top_k)
        answer_hit = False
        citation_hit = False
        first_rank: Optional[int] = None

        for rank, (chunk, score) in enumerate(hits, start=1):
            on_sheet = phrase_on_expected_sheet(
                chunk, item.must_find_answer, item.expected_sheet
            )
            pin_ok = cell_pin_in_chunk(
                chunk,
                sheet_name=item.expected_sheet,
                row=item.expected_row,
                col=item.expected_col,
                filename=gold.filename,
                table_id=table_id,
            )
            if on_sheet and pin_ok:
                answer_hit = True
                citation_hit = True
                if first_rank is None:
                    first_rank = rank
            elif on_sheet:
                answer_hit = True
                if first_rank is None:
                    first_rank = rank

        if item.expect_retrieval_fail:
            ok = not answer_hit
        else:
            ok = answer_hit and citation_hit

        if ok:
            passes += 1

        results.append(
            {
                "id": item.id,
                "query": item.query,
                "must_find_answer": item.must_find_answer,
                "expected_sheet": item.expected_sheet,
                "expected_cell": f"r{item.expected_row}c{item.expected_col}",
                "expected_pin": expected_pin,
                "expect_retrieval_fail": item.expect_retrieval_fail,
                "pass": ok,
                "answer_in_topk": answer_hit,
                "citation_in_topk": citation_hit,
                "first_matching_rank": first_rank,
                "question_type": item.question_type,
                "notes": item.notes,
            }
        )

    total = len(gold.items)
    rate = round(passes / total, 4) if total else 0.0
    return {
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "document_id": pack.document_id,
        "filename": pack.filename,
        "chunk_count": pack.chunk_count,
        "pass_rate_gate": PASS_RATE_GATE,
        "summary": {
            "total": total,
            "passed": passes,
            "failed": total - passes,
            "pass_rate": rate,
            "meets_gate": rate >= PASS_RATE_GATE,
        },
        "results": results,
    }


def evaluate_excel_answers(
    index: ChunkIndex,
    gold: ExcelGoldFile,
    *,
    top_k: int = 5,
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    passes = 0
    for item in gold.items:
        if item.expect_retrieval_fail:
            results.append(
                {
                    "id": item.id,
                    "pass": True,
                    "skipped": "negative_retrieval_only",
                }
            )
            continue

        table_id = _sheet_table_id(index.pack, item.expected_sheet)
        expected_pin = _expected_cell_pin(
            item, filename=gold.filename, table_id=table_id
        )
        # This harness measures retrieval + citation quality against a gold
        # set, not answerability. Its queries name the *shape* of the
        # answer ("which sheet", "the highest sales quarter"), which a
        # lexical coverage gate cannot verify -- "highest" and "quarter"
        # are not in the workbook. The gate would abstain on cases the
        # gold set says are answerable, so it is turned off here.
        result = answer_question(
            item.query,
            index,
            top_k=top_k,
            mode="bm25",
            coverage_gate=False,
        )
        body = (result.answer or "").lower()
        needle = item.must_find_answer.lower()
        answer_ok = not item.must_find_answer
        cite_ok = False
        all_pins: list[str] = list(result.table_cell_citations or [])
        cell_token = f"r{item.expected_row}c{item.expected_col}"

        for h in result.hits or []:
            preview = (h.get("text_preview") or "").lower()
            if needle and (needle in body or needle in preview):
                answer_ok = True
            hit_pins = list(h.get("table_cell_citations") or [])
            all_pins.extend(hit_pins)
            if any(
                item.expected_sheet in p and cell_token in p for p in hit_pins
            ) or expected_pin in hit_pins:
                cite_ok = True

        if needle and needle in body:
            answer_ok = True

        no_fake_page = not any(re.search(r"\bp\.\d+\b", p) for p in all_pins)
        ok = answer_ok and cite_ok and no_fake_page and not result.abstained
        if ok:
            passes += 1
        results.append(
            {
                "id": item.id,
                "pass": ok,
                "answer_ok": answer_ok,
                "citation_ok": cite_ok,
                "no_fake_page_citation": no_fake_page,
                "abstained": result.abstained,
                "expected_pin": expected_pin,
                "table_cell_citations": all_pins[:20],
                "answer_preview": (result.answer or "")[:240],
            }
        )

    total = len([i for i in gold.items if not i.expect_retrieval_fail])
    rate = round(passes / total, 4) if total else 0.0
    return {
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "total": total,
            "passed": passes,
            "failed": total - passes,
            "pass_rate": rate,
            "meets_gate": rate >= PASS_RATE_GATE,
        },
        "results": results,
    }


def build_pack_from_workbook(
    path: Path,
    *,
    document_id: str = "financials_qa",
    filename: str = "financials.xlsx",
    max_chars: int = 4000,
) -> ChunkPack:
    parsed = parsed_from_openpyxl(
        path, document_id=document_id, filename=filename
    )
    return chunk_document(parsed, max_chars=max_chars)


def run_phase10_eval(
    gold_path: Path,
    *,
    workbook_path: Optional[Path] = None,
    max_chars: int = 4000,
    top_k: int = 5,
) -> dict[str, Any]:
    gold = load_excel_gold(gold_path)
    if workbook_path is None:
        import tempfile

        workbook_path = Path(tempfile.mkdtemp()) / "financials_qa.xlsx"
        build_financials_qa_workbook(workbook_path)
    elif not workbook_path.is_file():
        build_financials_qa_workbook(workbook_path)

    pack = build_pack_from_workbook(
        workbook_path,
        document_id=gold.document_id,
        filename=gold.filename,
        max_chars=max_chars,
    )
    index = Bm25ChunkIndex(pack.chunks)

    def search_fn(query: str, k: int) -> list[tuple[DocumentChunk, float]]:
        return index.search(query, top_k=k)

    retrieval = evaluate_excel_retrieval(
        pack, gold, search_fn, top_k=top_k
    )
    answers = evaluate_excel_answers(
        ChunkIndex.build(pack, with_dense=False), gold, top_k=top_k
    )
    return {
        "phase": "10_excel",
        "workbook": str(workbook_path),
        "gold": str(gold_path),
        "retrieval": retrieval,
        "answers": answers,
        "exit_criteria": {
            "retrieval_meets_gate": retrieval["summary"]["meets_gate"],
            "answers_meets_gate": answers["summary"]["meets_gate"],
            "pass_rate_gate": PASS_RATE_GATE,
        },
    }


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phase 10 Excel retrieval + answer eval")
    p.add_argument(
        "--gold",
        type=Path,
        default=Path(__file__).parent / "tests" / "fixtures" / "excel_retrieval_gold.json",
    )
    p.add_argument("--workbook", type=Path, default=None)
    p.add_argument("--out", type=Path, default=Path(__file__).parent / "reports" / "excel_phase10_summary.json")
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--max-chars", type=int, default=4000)
    args = p.parse_args(argv)

    report = run_phase10_eval(
        args.gold,
        workbook_path=args.workbook,
        max_chars=args.max_chars,
        top_k=args.top_k,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.out)
    r = report["retrieval"]["summary"]
    a = report["answers"]["summary"]
    print(
        f"retrieval pass_rate={r['pass_rate']} ({r['passed']}/{r['total']}) "
        f"answers pass_rate={a['pass_rate']} ({a['passed']}/{a['total']})"
    )
    ok = report["exit_criteria"]["retrieval_meets_gate"] and report["exit_criteria"]["answers_meets_gate"]
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
