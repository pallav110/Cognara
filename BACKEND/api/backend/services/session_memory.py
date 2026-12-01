"""
Session memory service for nlsql.agent_core.

Provides Redis-backed session storage with MySQL fallback for session digests.
Manages TurnArtifact persistence, compaction, and retrieval for conversational context.
"""

import json
import logging
import re
import asyncio
from datetime import datetime
from typing import Optional, List, Dict, Any
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc

from services.cache import redis_manager, get_from_cache, set_in_cache
from nlsql.agent_core.schemas import (
    TurnArtifact, StructuredTurnRef, SessionDigest, 
    FollowUpType, KBUsed, ChartSpec, Clarification
)
from models import ChatMessage

logger = logging.getLogger(__name__)

# Session memory TTL: 24 hours sliding
SESSION_MEMORY_TTL = 24 * 60 * 60  # 86400 seconds

# Compaction threshold: compact when we have 5+ turns in older_structured
COMPACTION_THRESHOLD = 5

# Maximum size for older_structured window
MAX_OLDER_STRUCTURED = 15

# Maximum size for recent_turns window  
MAX_RECENT_TURNS = 3

# Keep a deeper pool of reusable SQL-backed data turns for follow-up modification.
MAX_REUSABLE_TURNS = 12


def _normalize_kb_used_metrics(metrics: Any) -> List[str]:
    """Accept both the current list[str] shape and legacy list[dict] rows."""
    if not metrics:
        return []
    normalized: List[str] = []
    if isinstance(metrics, list):
        for item in metrics:
            if isinstance(item, str):
                value = item.strip()
                if value:
                    normalized.append(value)
            elif isinstance(item, dict):
                value = str(item.get("metric_name") or item.get("name") or "").strip()
                if value:
                    normalized.append(value)
    return normalized


class SessionMemoryService:
    """Service for managing session-scoped agent memory."""
    
    def __init__(self):
        self.redis_key_prefix = "nlsql:session"
    
    def _build_redis_key(self, user_id: int, connection_id: int, session_id: str) -> str:
        """Build Redis key for session digest."""
        return f"{self.redis_key_prefix}:{user_id}:{connection_id}:{session_id}"
    
    async def get_digest(
        self, 
        user_id: int, 
        connection_id: int, 
        session_id: str,
        db: Optional[AsyncSession] = None
    ) -> SessionDigest:
        """
        Get session digest from Redis, with MySQL fallback on cache miss.
        
        Args:
            user_id: User ID
            connection_id: Database connection ID
            session_id: Session identifier
            db: Database session for fallback (optional)
            
        Returns:
            SessionDigest with current session state
        """
        redis_key = self._build_redis_key(user_id, connection_id, session_id)
        
        # Try Redis first
        cached_data = await get_from_cache(redis_key)
        if cached_data:
            try:
                digest = SessionDigest(**cached_data)
                # If Redis has a non-empty digest, trust it
                if digest.recent_turns or digest.reusable_turns or digest.older_structured:
                    return digest
                # Redis has an empty digest — fall through to MySQL rebuild
                # (covers the case where append_turn failed but MySQL persist succeeded)
                logger.info(
                    "Redis digest is empty for %s — attempting MySQL rebuild", redis_key
                )
            except Exception as e:
                logger.warning(f"Failed to parse cached digest for {redis_key}: {e}")
        
        # Fallback to MySQL rebuild
        if db:
            logger.info(f"Rebuilding session digest from MySQL for {redis_key}")
            digest = await self._rebuild_from_mysql(db, session_id)
            # Cache the rebuilt digest
            await set_in_cache(redis_key, digest.dict(), SESSION_MEMORY_TTL)
            return digest
        
        # No database session available, return empty digest
        logger.warning(f"No database session available for digest rebuild {redis_key}")
        return SessionDigest()
    
    async def append_turn(
        self, 
        artifact: TurnArtifact,
        user_id: int,
        connection_id: int, 
        session_id: str
    ) -> None:
        """
        Append a new turn artifact to the session digest.
        
        Args:
            artifact: Turn artifact to append
            user_id: User ID
            connection_id: Database connection ID
            session_id: Session identifier
        """
        redis_key = self._build_redis_key(user_id, connection_id, session_id)
        logger.info(
            "[append_turn] turn_index=%d outcome=%s has_sql=%s key=%s",
            artifact.turn_index, artifact.outcome, bool(artifact.generated_sql), redis_key,
        )
        
        # Get current digest
        current_data = await get_from_cache(redis_key)
        if current_data:
            try:
                digest = SessionDigest(**current_data)
            except Exception as e:
                logger.warning(f"Failed to parse current digest, creating new: {e}")
                digest = SessionDigest()
        else:
            digest = SessionDigest()
        
        # Add new artifact to recent_turns
        digest.recent_turns.insert(0, artifact)

        if self._is_reusable_turn(artifact):
            digest.reusable_turns = [
                existing for existing in digest.reusable_turns
                if existing.turn_index != artifact.turn_index
            ]
            digest.reusable_turns.insert(0, artifact)
            digest.reusable_turns = digest.reusable_turns[:MAX_REUSABLE_TURNS]
        
        # Maintain recent_turns window size
        if len(digest.recent_turns) > MAX_RECENT_TURNS:
            # Move excess turns to older_structured
            excess_turns = digest.recent_turns[MAX_RECENT_TURNS:]
            for turn in excess_turns:
                ref = self._turn_to_structured_ref(turn)
                digest.older_structured.insert(0, ref)
            digest.recent_turns = digest.recent_turns[:MAX_RECENT_TURNS]
        
        # Maintain older_structured window size
        if len(digest.older_structured) > MAX_OLDER_STRUCTURED:
            digest.older_structured = digest.older_structured[:MAX_OLDER_STRUCTURED]
        
        # Save updated digest
        await set_in_cache(redis_key, digest.dict(), SESSION_MEMORY_TTL)
        logger.debug(f"Appended turn {artifact.turn_index} to session {redis_key}")
    
    async def compact_if_needed(
        self,
        user_id: int,
        connection_id: int,
        session_id: str,
        threshold: int = COMPACTION_THRESHOLD
    ) -> None:
        """
        Compact older structured turns into prose summary if threshold is met.
        Runs asynchronously after response is sent.
        
        Args:
            user_id: User ID
            connection_id: Database connection ID
            session_id: Session identifier
            threshold: Number of turns needed to trigger compaction
        """
        redis_key = self._build_redis_key(user_id, connection_id, session_id)
        
        try:
            current_data = await get_from_cache(redis_key)
            if not current_data:
                return
            
            digest = SessionDigest(**current_data)
            
            # Check if compaction is needed
            if len(digest.older_structured) < threshold:
                return
            
            # Get turns to compact (beyond threshold)
            turns_to_compact = digest.older_structured[threshold:]
            if not turns_to_compact:
                return
            
            # Build compaction prompt
            turns_text = "\n".join([
                f"Turn {ref.turn_index}: {ref.metric} on {', '.join(ref.tables)} -> {ref.outcome}"
                for ref in turns_to_compact
            ])
            
            compaction_prompt = f"""
            Summarize these earlier conversation turns into a concise prose summary.
            Focus on the key insights, metrics explored, and patterns discovered.
            Keep it under 500 characters. Be factual and brief.
            
            Turns to summarize:
            {turns_text}
            """
            
            # Get LLM summary
            from services.llm_provider import get_llm_lite
            llm = get_llm_lite()
            
            try:
                response = await llm.ainvoke(compaction_prompt)
                summary = response.content.strip()
                
                # Update digest
                digest.older_summary = summary
                digest.last_compacted_turn_index = turns_to_compact[-1].turn_index
                digest.older_structured = digest.older_structured[:threshold]
                
                # Save updated digest
                await set_in_cache(redis_key, digest.dict(), SESSION_MEMORY_TTL)
                logger.info(f"Compacted {len(turns_to_compact)} turns for session {redis_key}")
                
            except Exception as e:
                logger.error(f"LLM compaction failed for {redis_key}: {e}")
                
        except Exception as e:
            logger.error(f"Compaction process failed for {redis_key}: {e}")
    
    async def clear_session(
        self,
        user_id: int,
        connection_id: int,
        session_id: str
    ) -> None:
        """
        Clear session memory from Redis.
        
        Args:
            user_id: User ID
            connection_id: Database connection ID
            session_id: Session identifier
        """
        redis_key = self._build_redis_key(user_id, connection_id, session_id)
        
        try:
            if redis_manager.redis_client:
                await redis_manager.redis_client.delete(redis_key)
                logger.info(f"Cleared session memory for {redis_key}")
        except Exception as e:
            logger.error(f"Failed to clear session memory {redis_key}: {e}")
    
    async def _rebuild_from_mysql(self, db: AsyncSession, session_id: str) -> SessionDigest:
        """
        Rebuild session digest from MySQL ChatMessage.thought_process records.
        
        Args:
            db: Database session
            session_id: Session identifier
            
        Returns:
            Reconstructed SessionDigest
        """
        try:
            # Query ALL messages in the session (user + assistant) so we can
            # pair user queries with their assistant responses.
            all_msg_query = select(ChatMessage).where(
                ChatMessage.session_id == int(session_id),
            ).order_by(desc(ChatMessage.created_at)).limit(40)
            
            result = await db.execute(all_msg_query)
            all_messages = result.scalars().all()
            
            # Separate assistant messages and build a user-query lookup.
            # Messages are newest-first; pair each assistant msg with the
            # immediately preceding user message (next item in list since sorted desc).
            logger.debug(
                "[_rebuild_from_mysql] session=%s total messages=%d",
                session_id, len(all_messages),
            )
            assistant_messages = []
            user_query_for_assistant: Dict[int, str] = {}  # assistant msg id → user query text
            
            for i, msg in enumerate(all_messages):
                if msg.message_type == "assistant":
                    assistant_messages.append(msg)
                    # Look for the user message that directly precedes this assistant message
                    # (the next item in the desc-sorted list should be the user message)
                    for j in range(i + 1, len(all_messages)):
                        if all_messages[j].message_type == "user":
                            user_query_for_assistant[msg.id] = all_messages[j].content or ""
                            break
            
            digest = SessionDigest()
            total_messages = len(assistant_messages)
            
            # Messages are newest-first. Assign turn_index so that newest = highest
            # index (matching the normal append_turn flow where newer turns increment).
            # Position 0 (newest) → turn_index = total_messages
            # Position 1           → turn_index = total_messages - 1
            # etc.
            processed_count = 0
            for position, message in enumerate(assistant_messages):
                try:
                    thought_data = json.loads(message.thought_process) if message.thought_process else {}
                    
                    # Inject user_query from the paired user message if not already in thought_data
                    if not thought_data.get("user_query"):
                        thought_data["user_query"] = user_query_for_assistant.get(message.id, "")
                    
                    turn_index = total_messages - position
                    artifact = self._extract_artifact_from_message(message, thought_data, turn_index)
                    if artifact:
                        if processed_count < MAX_RECENT_TURNS:
                            digest.recent_turns.append(artifact)
                        else:
                            ref = self._turn_to_structured_ref(artifact)
                            digest.older_structured.append(ref)

                        if self._is_reusable_turn(artifact) and len(digest.reusable_turns) < MAX_REUSABLE_TURNS:
                            digest.reusable_turns.append(artifact)
                        
                        processed_count += 1
                        
                except Exception as e:
                    logger.warning(f"Failed to process message {message.id}: {e}")
                    continue
            
            # recent_turns is already newest-first (highest turn_index first)
            # older_structured is also newest-first within its window
            
            # Trim to max sizes
            digest.older_structured = digest.older_structured[:MAX_OLDER_STRUCTURED]
            
            logger.info(f"Rebuilt digest with {len(digest.recent_turns)} recent, {len(digest.older_structured)} older turns")
            return digest
            
        except Exception as e:
            logger.error(f"Failed to rebuild digest from MySQL: {e}")
            return SessionDigest()
    
    def _extract_artifact_from_message(
        self, 
        message: ChatMessage, 
        thought_data: Dict[str, Any],
        turn_index: int
    ) -> Optional[TurnArtifact]:
        """Extract TurnArtifact from ChatMessage and thought_process data.
        
        Handles both new-format messages (with full artifact data in thought_process)
        and legacy messages (with only {"sql": "..."} or empty thought_process).
        Legacy messages are reconstructed with minimal but valid artifact data so
        that session digest operations (meta-responder routing, follow-up detection)
        still work correctly.
        """
        try:
            # Extract basic fields
            structured_intent = thought_data.get("structured_intent", {})
            kb_used_data = thought_data.get("kb_used", {})
            chart_spec_data = thought_data.get("chart_spec", {})
            clarifications_data = thought_data.get("clarifications", [])
            
            # Build objects
            if isinstance(kb_used_data, dict):
                kb_used_data = dict(kb_used_data)
                kb_used_data["metrics"] = _normalize_kb_used_metrics(kb_used_data.get("metrics"))
            kb_used = KBUsed(**kb_used_data) if kb_used_data else KBUsed()
            chart_spec = ChartSpec(**chart_spec_data) if chart_spec_data else None
            clarifications = [Clarification(**c) for c in clarifications_data] if clarifications_data else []
            
            # Extract follow_up_type with fallback
            follow_up_type = thought_data.get("follow_up_type", "new")
            if follow_up_type not in ["new", "refine", "extend", "repeat"]:
                follow_up_type = "new"
            
            # Extract outcome — for legacy messages without explicit outcome,
            # infer from content: if the message has SQL or non-empty content, it's a success.
            outcome = thought_data.get("outcome", "")
            if not outcome or outcome not in ["success", "failed", "clarified", "meta"]:
                # Legacy inference: presence of SQL or meaningful content = success
                has_sql = bool(thought_data.get("generated_sql") or thought_data.get("sql"))
                has_content = bool(message.content and len(message.content.strip()) > 10)
                outcome = "success" if (has_sql or has_content) else "failed"
            
            # For generated_sql, also check legacy "sql" key (persist_assistant_turn stores it there)
            generated_sql = thought_data.get("generated_sql") or thought_data.get("sql") or None
            
            # For user_query, fall back to the preceding user message content if not in thought_data.
            # This is handled by the caller via _get_preceding_user_query if needed.
            user_query = thought_data.get("user_query", "")
            
            # For final_response_summary, fall back to message.content (truncated)
            final_response_summary = thought_data.get("final_response_summary")
            if not final_response_summary and message.content:
                final_response_summary = message.content[:200]
            
            artifact = TurnArtifact(
                turn_index=turn_index,
                timestamp=message.created_at,
                user_query=user_query,
                structured_intent=structured_intent,
                grounded_tables=thought_data.get("grounded_tables", []),
                kb_used=kb_used,
                generated_sql=generated_sql,
                sql_dialect=thought_data.get("sql_dialect"),
                sql_skeleton=thought_data.get("sql_skeleton"),
                chart_spec=chart_spec,
                final_response_summary=final_response_summary,
                why_this_metric=thought_data.get("why_this_metric"),
                why_these_tables=thought_data.get("why_these_tables"),
                why_this_chart=thought_data.get("why_this_chart"),
                user_visible_reasoning_summary=thought_data.get("user_visible_reasoning_summary"),
                clarifications=clarifications,
                outcome=outcome,
                follow_up_type=follow_up_type
            )
            
            return artifact
            
        except Exception as e:
            logger.warning(f"Failed to extract artifact from message {message.id}: {e}")
            return None
    
    def _turn_to_structured_ref(self, turn: TurnArtifact) -> StructuredTurnRef:
        """Convert TurnArtifact to compact StructuredTurnRef."""
        return StructuredTurnRef(
            turn_index=turn.turn_index,
            metric=turn.structured_intent.get("metric", ""),
            key_entities=turn.structured_intent.get("key_entities", []),
            tables=turn.grounded_tables,
            sql_skeleton=turn.sql_skeleton or "",
            follow_up_type=turn.follow_up_type,
            outcome=turn.outcome
        )

    def _is_reusable_turn(self, turn: TurnArtifact) -> bool:
        return bool(
            turn
            and turn.outcome in ("success", "clarified")
            and turn.generated_sql
        )
    
    def extract_sql_skeleton(self, sql: str) -> str:
        """
        Extract SQL skeleton by removing literals and parameters.
        Keeps clauses and identifiers, removes string literals and numbers.
        
        Args:
            sql: SQL query string
            
        Returns:
            SQL skeleton with placeholders for literals
        """
        if not sql:
            return ""
        
        try:
            # Remove string literals (single quotes only).
            # Double quotes are identifiers in PostgreSQL — preserve them.
            sql = re.sub(r"'[^']*'", "'LITERAL'", sql)
            
            # Remove numeric literals
            sql = re.sub(r'\b\d+\.?\d*\b', 'NUMBER', sql)
            
            # Remove boolean literals
            sql = re.sub(r'\bTRUE\b|FALSE\b', 'BOOLEAN', sql, flags=re.IGNORECASE)
            
            # Remove date/time literals
            sql = re.sub(r"\d{4}-\d{2}-\d{2}", 'DATE', sql)
            sql = re.sub(r"\d{2}:\d{2}:\d{2}", 'TIME', sql)
            
            # Normalize whitespace
            sql = re.sub(r'\s+', ' ', sql).strip()
            
            return sql
            
        except Exception as e:
            logger.warning(f"Failed to extract SQL skeleton: {e}")
            return sql


def render_digest_block(digest: SessionDigest) -> str:
    """
    Render session digest into a prompt block.
    
    Args:
        digest: Session digest to render
        
    Returns:
        Formatted string for prompt injection
    """
    if not digest.recent_turns and not digest.older_structured and not digest.older_summary:
        return "=== PRIOR TURN CONTEXT (this session) ===\nNo prior turns in this session.\n"
    
    lines = ["=== PRIOR TURN CONTEXT (this session) ===\n"]
    
    # Add older summary if available
    if digest.older_summary:
        lines.append("SUMMARY OF EARLIER TURNS:")
        lines.append(digest.older_summary)
        lines.append("")
    
    # Add structured history
    if digest.older_structured:
        lines.append("STRUCTURED HISTORY (older turns, JSON):")
        refs_json = json.dumps([
            {
                "turn": ref.turn_index,
                "metric": ref.metric,
                "tables": ref.tables,
                "sql_skeleton": ref.sql_skeleton,
                "follow_up_type": ref.follow_up_type,
                "outcome": ref.outcome
            }
            for ref in digest.older_structured
        ], indent=2)
        lines.append(refs_json)
        lines.append("")
    
    # Add recent verbatim turns
    if digest.recent_turns:
        lines.append("RECENT TURNS (verbatim):")
        for i, turn in enumerate(digest.recent_turns):
            lines.append(f"[T-{i+1}] Q: {turn.user_query}")
            lines.append(f"       | Intent: {turn.structured_intent.get('metric', 'unknown')} / {', '.join(turn.structured_intent.get('key_entities', []))}")
            lines.append(f"       | Tables: {', '.join(turn.grounded_tables)}")
            if turn.generated_sql:
                lines.append(f"       | SQL: {turn.generated_sql}")
            lines.append(f"       | Outcome: {turn.outcome}")
            if turn.user_visible_reasoning_summary:
                lines.append(f"       | Summary: {turn.user_visible_reasoning_summary[:180]}")
            if turn.clarifications:
                clarif_text = "; ".join([f"Q: {c.question} A: {c.answer}" for c in turn.clarifications])
                lines.append(f"       | Clarifications: {clarif_text}")
            lines.append("")
    
    return "\n".join(lines)


# Global service instance
session_memory_service = SessionMemoryService()
