"""Run Attention LLM answer gold (requires runtime LLM API key).

  cd backend/backend
  python3 -m document_intelligence.run_attention_llm_smoke \\
    --parsed path/to/parsed.json   # optional; uses synthetic corpus if omitted
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from document_intelligence.answer import answer_question
from document_intelligence.chunking import chunk_document, load_parsed_document
from document_intelligence.index import ChunkIndex

PACKAGE = Path(__file__).resolve().parent
GOLD = PACKAGE / "tests" / "fixtures" / "attention_answer_llm_gold.json"


def _synthetic_pack():
    from document_intelligence.tests.test_llm_answer import _attention_pack

    return _attention_pack()


def _eval_item(item: dict, body: str) -> bool:
    lower = body.lower()
    must = item.get("must_contain") or []
    must_any = item.get("must_contain_any") or []
    must_not = item.get("must_not_contain") or []
    if not all(m.lower() in lower for m in must):
        return False
    if must_any and not any(m.lower() in lower for m in must_any):
        return False
    if any(m.lower() in lower for m in must_not):
        return False
    return True


def run_smoke(*, parsed: Path | None = None) -> dict:
    gold = json.loads(GOLD.read_text(encoding="utf-8"))
    if parsed is not None:
        pack = chunk_document(load_parsed_document(parsed), max_chars=4000)
    else:
        pack = _synthetic_pack()
    index = ChunkIndex.build(pack, with_dense=False)
    results = []
    passed = 0
    for item in gold["items"]:
        result = answer_question(item["query"], index, generator="llm")
        ok = _eval_item(item, result.answer)
        passed += int(ok)
        results.append(
            {
                "id": item["id"],
                "query": item["query"],
                "pass": ok,
                "generator": result.generator,
                "citations": result.citations,
                "answer_meta": result.answer_meta,
                "answer_preview": result.answer[:240],
            }
        )
    total = len(gold["items"])
    return {
        "summary": {
            "passed": passed,
            "total": total,
            "pass_rate": round(passed / total, 3) if total else 0.0,
        },
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Attention LLM answer smoke")
    p.add_argument("--parsed", type=Path, default=None)
    p.add_argument("--out", type=Path, default=PACKAGE / "reports" / "attention_llm_smoke.json")
    args = p.parse_args(argv)
    report = run_smoke(parsed=args.parsed)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], indent=2))
    return 0 if report["summary"]["passed"] == report["summary"]["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
