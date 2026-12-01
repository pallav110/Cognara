#!/usr/bin/env python
"""
Summarize Final Review snapshot items for a KB run (§13 analysis).

Usage (from api/backend):
  python scripts/analyze_final_review.py --run-id RUN_ID
  python scripts/analyze_final_review.py --run-id RUN_ID --csv out.csv
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from collections import Counter
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from knowledge_base.governance.final_review_surface import review_item_is_actionable_pending
from knowledge_base.governance.review_service import load_final_review_snapshot
from knowledge_base.governance.utils import safe_json_loads
from sqlalchemy import select

from config.database import db_manager
from models import KBPipelineRun


def _bucket_item(item: dict) -> str:
    prov = str(item.get("provenance") or "unknown")
    domain = str(item.get("domain") or item.get("record_kind") or "unknown")
    reasons = ",".join(sorted(item.get("review_reasons") or [])) or "none"
    return f"{domain}|{prov}|{reasons}"


async def _load_run(run_id: str) -> KBPipelineRun | None:
    if db_manager.SessionLocal is None:
        db_manager.init_db()
    async with db_manager.SessionLocal() as db:
        res = await db.execute(select(KBPipelineRun).where(KBPipelineRun.run_id == run_id))
        return res.scalars().first()


def _analyze_items(items: list) -> dict:
    by_reason: Counter = Counter()
    by_domain: Counter = Counter()
    by_provenance: Counter = Counter()
    explicit = 0
    pending_actionable = 0
    titles: Counter = Counter()
    for item in items:
        if not isinstance(item, dict):
            continue
        for r in item.get("review_reasons") or []:
            by_reason[str(r)] += 1
        by_domain[str(item.get("domain") or item.get("record_kind") or "?")] += 1
        by_provenance[str(item.get("provenance") or "?")] += 1
        title = str((item.get("display") or {}).get("title") or "")
        if title:
            titles[title] += 1
        if review_item_is_actionable_pending(item):
            pending_actionable += 1
        prov = str(item.get("provenance") or "")
        if item.get("requires_business_confirmation") or prov in {"ai", "deterministic"}:
            if review_item_is_actionable_pending(item):
                explicit += 1
    dup_titles = {t: c for t, c in titles.items() if c > 1}
    return {
        "total": len(items),
        "pending_actionable": pending_actionable,
        "explicit_required_estimate": explicit,
        "by_reason": dict(by_reason.most_common()),
        "by_domain": dict(by_domain.most_common()),
        "by_provenance": dict(by_provenance.most_common()),
        "duplicate_titles": dup_titles,
        "top_buckets": Counter(_bucket_item(i) for i in items if isinstance(i, dict)).most_common(15),
    }


async def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze final review snapshot for a KB run")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--json", dest="json_path", help="Analyze items from JSON file instead of DB")
    parser.add_argument("--csv", dest="csv_path", help="Write one row per item to CSV")
    args = parser.parse_args()

    items: list = []
    if args.json_path:
        raw = json.loads(Path(args.json_path).read_text(encoding="utf-8"))
        items = raw.get("items") if isinstance(raw, dict) else raw
    else:
        run = await _load_run(args.run_id)
        if run is None:
            print(f"Run not found: {args.run_id}", file=sys.stderr)
            return 1
        snap = load_final_review_snapshot(run)
        if not snap:
            plan = safe_json_loads(run.plan_json, default={}) or {}
            print(f"No final_review_snapshot on run (plan keys: {list(plan.keys())})", file=sys.stderr)
            return 1
        items = snap.get("items") or []

    report = _analyze_items(items)
    print(json.dumps({"run_id": args.run_id, **report}, indent=2))

    if args.csv_path:
        with open(args.csv_path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=[
                    "item_id",
                    "record_key",
                    "domain",
                    "provenance",
                    "requires_business_confirmation",
                    "review_reasons",
                    "status_label",
                ],
            )
            writer.writeheader()
            for item in items:
                if not isinstance(item, dict):
                    continue
                writer.writerow(
                    {
                        "item_id": item.get("item_id"),
                        "record_key": item.get("record_key"),
                        "domain": item.get("domain") or item.get("record_kind"),
                        "provenance": item.get("provenance"),
                        "requires_business_confirmation": item.get("requires_business_confirmation"),
                        "review_reasons": "|".join(item.get("review_reasons") or []),
                        "status_label": item.get("status_label"),
                    }
                )
        print(f"Wrote {args.csv_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
