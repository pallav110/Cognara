"""Plan approval agent node — presents pending_plan for user review and activates it on approval.

Two actions:
  - approve: copies pending_plan → dynamic_plan (the structural activation guard)
  - edit+comment: routes back to plan_generator with the user's comment

At max revisions, emits a warning SSE event and auto-approves rather than silently proceeding.
The pending_plan → dynamic_plan write ONLY happens here, and only on approval.
"""
import asyncio
import logging

from langchain_core.callbacks.manager import adispatch_custom_event
from langgraph.types import Command, interrupt

from nlsql.agent_core.state import SQLAgentState

_log = logging.getLogger("nlsql.agent_core.nodes.plan_approval_agent")

MAX_REVISIONS = 3


async def plan_approval_agent_node(state: SQLAgentState) -> dict | Command:
    """Present the plan for approval; activate pending_plan → dynamic_plan on approve."""
    revision_count = state.get("plan_revision_count", 0)
    pending_plan = state.get("pending_plan") or []
    plan_markdown = state.get("business_plan_markdown") or ""
    plan_changes_summary = state.get("plan_changes_summary") or []
    _log.info("[plan_approval] plan_markdown_len=%d pending_plan_steps=%d", len(plan_markdown), len(pending_plan))

    # ── Max revisions: warn then auto-approve ────────────────────────────────
    if revision_count >= MAX_REVISIONS:
        _log.info(
            f"[plan_approval] Max revisions reached ({revision_count}) — auto-approving"
        )
        await adispatch_custom_event("plan_max_revisions_reached", {
            "message": (
                f"Maximum {MAX_REVISIONS} revisions reached. "
                "Proceeding with the current plan."
            ),
            "plan_markdown": plan_markdown,
        })
        await asyncio.sleep(0)
        return {
            "plan_approved": True,
            "plan_feedback": "",
            "dynamic_plan": pending_plan,
            "current_step_index": 0,
        }

    # ── Dispatch plan to SSE so client can render it ─────────────────────────
    await adispatch_custom_event("plan_ready_for_approval", {
        "plan_markdown": plan_markdown,
        "plan_changes_summary": plan_changes_summary,
        "revision_count": revision_count,
        "max_revisions": MAX_REVISIONS,
    })
    await asyncio.sleep(0)

    # interrupt() pauses the graph — stream ends, checkpoint saved
    # Resume: POST /nl-sql/stream with resume_value={"action": "approve"} or {"action": "edit", "comment": "..."}
    resume_payload = interrupt({
        "type": "plan_approval",
        "plan_markdown": plan_markdown,
        "plan_changes_summary": plan_changes_summary,
        "revision_count": revision_count,
        "max_revisions": MAX_REVISIONS,
    })

    action = "approve"
    comment = ""
    if isinstance(resume_payload, dict):
        action = resume_payload.get("action", "approve")
        comment = resume_payload.get("comment", "")

    _log.info(f"[plan_approval] Resumed with action={action!r}")

    if action == "approve":
        # Structural guard: ONLY write point to dynamic_plan
        _log.info(f"[plan_approval] Plan approved — activating {len(pending_plan)} steps")
        return {
            "plan_approved": True,
            "plan_feedback": "",
            "dynamic_plan": pending_plan,
            "current_step_index": 0,
        }

    # Edit+Comment path — route back to plan_generator with the comment
    _log.info(
        f"[plan_approval] Edit requested (revision {revision_count + 1}): {comment[:120]}"
    )
    return Command(
        update={
            "plan_approved": False,
            "plan_feedback": comment,
            "plan_revision_count": revision_count + 1,
            "plan_changes_summary": [],  # cleared; plan_generator fills on next pass
        },
        goto="plan_generator",
    )
