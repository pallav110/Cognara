import asyncio
from knowledge_base.governance.answer_normalizer import normalize_user_answer_if_needed
from knowledge_base.governance.schema_catalog import SchemaCatalog
from knowledge_base.hitl.schemas import ClarificationAnswer
from knowledge_base.governance.utils import safe_json_loads
from sqlalchemy import text
from config.database import db_manager


async def main():
    await db_manager.initialize_connection()
    async with db_manager.SessionLocal() as db:
        row = (
            await db.execute(
                text(
                    """
            SELECT schema_snapshot_json FROM kb_pipeline_runs
            WHERE run_id='run_92209d85a208449f' LIMIT 1
        """
                )
            )
        ).scalar()
        catalog = SchemaCatalog.from_snapshot(safe_json_loads(row, default={}) or {})
        opts = [{"option_id": "needs_business_review", "value": {"action": "needs_review"}}]

        ans = ClarificationAnswer(
            question_id="q_94a212b4e5a59f8ef46ae33a",
            action="provide",
            structured_value={"corrected_formula_sql": "Number of review records."},
        )
        r1 = await normalize_user_answer_if_needed(
            ans,
            domain="metric",
            catalog=catalog,
            question_text='Which business terms should mean the same thing as "Review Count"?',
            options=opts,
            current_value="COUNT(reviews.review_id)",
            target_table="reviews",
            finding_code="metric_synonyms_unresolved",
        )
        print("=== ENGLISH DEF ===")
        print("error:", r1.error)
        print("applied:", r1.applied, "summary:", r1.summary)
        print("action:", r1.answer.action)
        print("sv:", r1.answer.structured_value)
        print("chosen:", r1.answer.chosen_option_id)

        ans2 = ClarificationAnswer(question_id="q2", action="other", other_text="idk")
        r2 = await normalize_user_answer_if_needed(
            ans2,
            domain="metric",
            catalog=catalog,
            question_text='Which business terms for Review Count?',
            options=opts,
            finding_code="metric_synonyms_unresolved",
        )
        print("=== IDK ===")
        print("error:", r2.error)
        print("action:", r2.answer.action, "chosen:", r2.answer.chosen_option_id, "summary:", r2.summary)

        ans3 = ClarificationAnswer(
            question_id="q3",
            action="provide",
            structured_value={"corrected_formula_sql": "you decide"},
        )
        r3 = await normalize_user_answer_if_needed(
            ans3,
            domain="metric",
            catalog=catalog,
            options=opts,
            finding_code="metric_synonyms_unresolved",
        )
        print("=== YOU DECIDE ===")
        print("error:", r3.error)
        print("action:", r3.answer.action, "chosen:", r3.answer.chosen_option_id, "summary:", r3.summary)

        ok = (
            r1.error is None
            and r1.applied
            and (
                (r1.answer.structured_value or {}).get("synonyms")
                or r1.answer.action == "select"
            )
            and r2.error is None
            and r2.answer.action == "select"
            and r3.error is None
            and r3.answer.action == "select"
        )
        print("LIVE_NORMALIZE_OK" if ok else "LIVE_NORMALIZE_FAIL")


if __name__ == "__main__":
    asyncio.run(main())
