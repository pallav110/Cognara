"""Bridge: translate NLSQLRequest → AgentQueryRequest and delegate to the legacy agent.

Called by nlsql.agent_core/router.py when is_kb_healthy() returns False.
Lazy imports are used to avoid circular dependencies at module load time.
"""
import logging
from fastapi import Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from models import User
from nlsql.agent_core.schemas import NLSQLRequest

_log = logging.getLogger("nlsql.agent_core.legacy_bridge")


async def run_legacy_agent(
    body: NLSQLRequest,
    request: Request,
    db: AsyncSession,
    current_user: User,
    connection_id: int,
) -> StreamingResponse:
    """Delegate to the legacy AI engine, translating the NLSQLRequest fields."""
    from routers.ai_engine import execute_agent_query_stream
    from schemas import AgentQueryRequest, ConversationMessage

    conv_history = [
        ConversationMessage(role=m.get("role", "user"), content=m.get("content", ""))
        for m in (body.chat_history or [])
        if m.get("content")
    ] or None

    legacy_req = AgentQueryRequest(
        question=body.query.strip(),
        conversation_history=conv_history,
    )

    _log.warning(
        f"[legacy_bridge] KB unavailable — routing to legacy agent "
        f"(connection_id={connection_id}, user={current_user.id})"
    )

    return await execute_agent_query_stream(
        req_body=legacy_req,
        request=request,
        connection_id=connection_id,
        db=db,
        current_user=current_user,
        is_retry=False,
        sql_only=False,
    )
