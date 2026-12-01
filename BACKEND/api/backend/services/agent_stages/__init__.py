"""
Agent stage handler registry.

Maps pipeline_key → stage_key → async handler function.

Each handler has the signature:
    async def handler(run: AgentRun, step: AgentStep) -> dict

The returned dict becomes the step's result_json and is also passed as
``upstream_result`` in the next stage's input_json.
"""
from __future__ import annotations

from typing import Awaitable, Callable, Dict

from models import AgentRun, AgentStep

StageHandler = Callable[[AgentRun, AgentStep], Awaitable[dict]]

from services.agent_stages.nl_sql_pipeline import (
    handle_execute,
    handle_memory,
    handle_notify,
    handle_plan,
    handle_validate,
)

PIPELINE_STAGE_HANDLERS: Dict[str, Dict[str, StageHandler]] = {
    "nl_sql": {
        "plan": handle_plan,
        "execute": handle_execute,
        "validate": handle_validate,
        "memory": handle_memory,
        "notify": handle_notify,
    },
}
