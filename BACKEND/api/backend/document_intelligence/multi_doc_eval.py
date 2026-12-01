"""Phase 9b: multi-document retrieval + answer gold evaluation."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from pydantic import BaseModel, Field

from document_intelligence import query_service
from document_intelligence.chunking import chunk_document
from document_intelligence.index import ChunkIndex
from document_intelligence.ingest import STATUS_COMPLETED
from document_intelligence.models import DocumentBlock, ParsedDocument

PASS_RATE_GATE = 0.80
DEFAULT_TOP_K = 5
DEFAULT_TOP_K_PER_DOC = 3


class CorpusDoc(BaseModel):
    filename: str
    paragraphs: list[str] = Field(default_factory=list)


class MultiDocGoldItem(BaseModel):
    id: str
    query: str
    expected_filename: str = ""
    expected_filenames: list[str] = Field(default_factory=list)
    forbidden_filename: str = ""
    must_find_phrase: str = ""
    max_rank: int = 1
    check_answer: bool = False


class MultiDocGoldFile(BaseModel):
    corpus: dict[str, CorpusDoc]
    items: list[MultiDocGoldItem] = Field(default_factory=list)


def load_multi_doc_gold(path: Path) -> MultiDocGoldFile:
    return MultiDocGoldFile.model_validate(
        json.loads(path.read_text(encoding="utf-8"))
    )


def build_jobs_from_corpus(
    gold: MultiDocGoldFile,
    *,
    data_dir: Path,
    company: str = "multi_doc_eval",
) -> list[SimpleNamespace]:
    jobs: list[SimpleNamespace] = []
    for key, doc in gold.corpus.items():
        job_id = f"job-{key}"
        parsed = ParsedDocument(
            document_id=job_id,
            filename=doc.filename,
            parser_name="docling",
            pages_count=max(1, len(doc.paragraphs)),
            blocks=[
                DocumentBlock(
                    block_id=f"p{i}",
                    content_type="paragraph",
                    text=para,
                    page_start=i + 1,
                    line_start=1,
                    line_end=2,
                )
                for i, para in enumerate(doc.paragraphs)
            ],
        )
        pack = chunk_document(parsed, max_chars=4000)
        index_dir = data_dir / company / job_id / "a1" / "index"
        ChunkIndex.build(pack, with_dense=False).save(index_dir)
        jobs.append(
            SimpleNamespace(
                id=job_id,
                company_code=company,
                filename=doc.filename,
                status=STATUS_COMPLETED,
                attempt=1,
                index_dir=str(index_dir),
            )
        )
    return jobs


def _expected_files(item: MultiDocGoldItem) -> set[str]:
    if item.expected_filenames:
        return set(item.expected_filenames)
    if item.expected_filename:
        return {item.expected_filename}
    return set()


def _rank_of_filename(hits: list[dict[str, Any]], filename: str) -> Optional[int]:
    for h in hits:
        if h.get("filename") == filename:
            return int(h.get("rank") or 0)
    return None


def _hit_full_text(
    hit: dict[str, Any],
    indexes_by_job_id: dict[str, ChunkIndex],
) -> str:
    preview = str(hit.get("text_preview") or "")
    job_id = str(hit.get("job_id") or "")
    chunk_id = str(hit.get("chunk_id") or "")
    index = indexes_by_job_id.get(job_id)
    if index is None:
        return preview
    for chunk in index.pack.chunks:
        namespaced = f"{job_id}::{chunk.chunk_id}"
        if chunk_id in (chunk.chunk_id, namespaced):
            return chunk.text or preview
    return preview


def evaluate_retrieval_item(
    item: MultiDocGoldItem,
    hits: list[dict[str, Any]],
    *,
    indexes_by_job_id: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    expected = _expected_files(item)
    top = hits[0] if hits else {}
    top_file = top.get("filename")
    rank_ok = False
    if expected:
        for fname in expected:
            rank = _rank_of_filename(hits, fname)
            if rank is not None and rank <= item.max_rank:
                rank_ok = True
                break
    phrase_ok = True
    if item.must_find_phrase:
        needle = item.must_find_phrase.lower()
        phrase_ok = False
        for h in hits:
            rank = int(h.get("rank") or 999)
            if rank > item.max_rank:
                continue
            fname = h.get("filename")
            if expected and fname not in expected:
                continue
            body = (
                _hit_full_text(h, indexes_by_job_id or {})
                if indexes_by_job_id
                else (h.get("text_preview") or "")
            )
            if needle in body.lower():
                phrase_ok = True
                break
    forbidden_ok = True
    if item.forbidden_filename:
        bad_rank = _rank_of_filename(hits, item.forbidden_filename)
        forbidden_ok = bad_rank is None or bad_rank > item.max_rank
    ok = rank_ok and phrase_ok and forbidden_ok
    return {
        "id": item.id,
        "pass": ok,
        "rank_ok": rank_ok,
        "phrase_ok": phrase_ok,
        "forbidden_ok": forbidden_ok,
        "top_filename": top_file,
        "max_rank": item.max_rank,
        "expected": sorted(expected),
    }


def evaluate_answer_item(
    item: MultiDocGoldItem,
    answer_payload: dict[str, Any],
) -> dict[str, Any]:
    body = (answer_payload.get("answer") or "").lower()
    phrase_ok = (
        not item.must_find_phrase
        or item.must_find_phrase.lower() in body
    )
    expected = _expected_files(item)
    cites = list(answer_payload.get("citations") or [])
    hits = list(answer_payload.get("hits") or [])
    cite_files = {c.split()[0] for c in cites if c}
    if not cite_files:
        cite_files = {str(h.get("filename") or "") for h in hits}
    cite_ok = not expected or bool(expected & cite_files)
    forbidden_ok = True
    if item.forbidden_filename and expected:
        cited = cite_files or {
            str(h.get("filename") or "") for h in hits[:1]
        }
        forbidden_ok = item.forbidden_filename not in cited
    ok = phrase_ok and cite_ok and forbidden_ok
    return {
        "id": item.id,
        "pass": ok,
        "phrase_ok": phrase_ok,
        "citation_ok": cite_ok,
        "forbidden_ok": forbidden_ok,
    }


def run_phase9b_eval(
    gold_path: Path,
    *,
    data_dir: Path,
    top_k: int = DEFAULT_TOP_K,
    top_k_per_doc: int = DEFAULT_TOP_K_PER_DOC,
) -> dict[str, Any]:
    import os

    os.environ["DOC_INTEL_DATA_DIR"] = str(data_dir)
    gold = load_multi_doc_gold(gold_path)
    jobs = build_jobs_from_corpus(gold, data_dir=data_dir)
    indexes_by_job_id = {job.id: query_service.load_index_for_job(job) for job in jobs}

    retrieval_results = []
    answer_results = []
    ret_pass = ans_pass = 0

    for item in gold.items:
        out = query_service.retrieve_for_jobs(
            jobs,
            item.query,
            top_k=top_k,
            top_k_per_doc=top_k_per_doc,
        )
        r = evaluate_retrieval_item(
            item,
            out.get("hits") or [],
            indexes_by_job_id=indexes_by_job_id,
        )
        retrieval_results.append(r)
        if r["pass"]:
            ret_pass += 1

        if item.check_answer:
            ans = query_service.answer_for_jobs(
                jobs,
                item.query,
                top_k=top_k,
                top_k_per_doc=top_k_per_doc,
            )
            a = evaluate_answer_item(item, ans)
            answer_results.append(a)
            if a["pass"]:
                ans_pass += 1

    ret_total = len(gold.items)
    ans_total = len([i for i in gold.items if i.check_answer])
    ret_rate = round(ret_pass / ret_total, 4) if ret_total else 0.0
    ans_rate = round(ans_pass / ans_total, 4) if ans_total else 1.0
    return {
        "phase": "9b_multi_doc",
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
        "gold": str(gold_path),
        "top_k": top_k,
        "top_k_per_doc": top_k_per_doc,
        "retrieval": {
            "summary": {
                "total": ret_total,
                "passed": ret_pass,
                "failed": ret_total - ret_pass,
                "pass_rate": ret_rate,
                "meets_gate": ret_rate >= PASS_RATE_GATE,
            },
            "results": retrieval_results,
        },
        "answers": {
            "summary": {
                "total": ans_total,
                "passed": ans_pass,
                "failed": ans_total - ans_pass,
                "pass_rate": ans_rate,
                "meets_gate": ans_rate >= PASS_RATE_GATE if ans_total else True,
            },
            "results": answer_results,
        },
        "exit_criteria": {
            "pass_rate_gate": PASS_RATE_GATE,
            "retrieval_meets_gate": ret_rate >= PASS_RATE_GATE,
            "answers_meets_gate": ans_rate >= PASS_RATE_GATE if ans_total else True,
        },
    }


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Phase 9b multi-doc gold eval")
    p.add_argument(
        "--gold",
        type=Path,
        default=Path(__file__).parent / "tests" / "fixtures" / "multi_doc_gold.json",
    )
    p.add_argument("--data-dir", type=Path, default=Path("/tmp/doc_intel_multi_eval"))
    p.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).parent / "reports" / "multi_doc_phase9b_summary.json",
    )
    p.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    p.add_argument("--top-k-per-doc", type=int, default=DEFAULT_TOP_K_PER_DOC)
    args = p.parse_args(argv)

    report = run_phase9b_eval(
        args.gold,
        data_dir=args.data_dir,
        top_k=args.top_k,
        top_k_per_doc=args.top_k_per_doc,
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.out)
    rs = report["retrieval"]["summary"]
    print(f"retrieval pass_rate={rs['pass_rate']} ({rs['passed']}/{rs['total']})")
    ok = report["exit_criteria"]["retrieval_meets_gate"] and report[
        "exit_criteria"
    ]["answers_meets_gate"]
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
