"""
Chat history summarization service for optimizing LLM context windows.
Provides intelligent summarization of conversation history while preserving recent context.
"""
import json
import asyncio
from typing import List, Dict, Any, Optional
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from models import ChatMessage, DashboardChatMessage, ReportChatMessage
from services.llm_provider import get_llm_lite
from services.cache import redis_manager
from utils.token_utils import (
    estimate_message_tokens,
    split_messages_by_token_budget,
)


SUMMARIZATION_SYSTEM_PROMPT = """You are a conversation summarizer for a BI assistant.
Condense the following chat history into a brief summary that preserves:
- Key entities: metrics, dimensions, and business concepts discussed
- Filters and conditions applied to data
- Important insights or findings discovered
- User's goals and analytical intent

Keep it under 150 words. Be concise but preserve critical context.
Do not include greetings or meta-commentary.
Focus on what data the user explored and what they learned."""


async def _generate_summary_with_llm(messages: List[Dict[str, str]]) -> str:
    """
    Use LLM to generate a concise summary of conversation messages.
    
    Args:
        messages: List of message dicts to summarize
        
    Returns:
        Summary text
    """
    if not messages:
        return ""
    
    # Format messages for summarization
    conversation_text = []
    for msg in messages:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        conversation_text.append(f"{role}: {content}")
    
    user_prompt = f"""Summarize this conversation:

{chr(10).join(conversation_text)}

Focus on what data the user explored and what they learned."""
    
    try:
        llm = get_llm_lite()
        response = await llm.ainvoke([
            {"role": "system", "content": SUMMARIZATION_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt}
        ])
        
        if response and hasattr(response, 'content'):
            return response.content.strip()
        return ""
    except Exception as e:
        print(f"[ERROR] Failed to generate conversation summary: {e}")
        # Fallback: create a simple summary
        return f"Previous conversation covered {len(messages)} messages discussing data analysis."


async def _get_messages_from_db(
    session_id: int,
    session_type: str,
    db: AsyncSession
) -> List[Dict[str, str]]:
    """
    Fetch all messages for a session from the database.
    
    Args:
        session_id: Session/report ID
        session_type: Type of session ("chat", "dashboard", "report")
        db: Database session
        
    Returns:
        List of messages in chronological order
    """
    messages = []
    
    try:
        if session_type == "chat":
            result = await db.execute(
                select(ChatMessage)
                .where(ChatMessage.session_id == session_id)
                .order_by(ChatMessage.created_at.asc(), ChatMessage.id.asc())
            )
            history_models = result.scalars().all()
            
        elif session_type == "dashboard":
            result = await db.execute(
                select(DashboardChatMessage)
                .where(DashboardChatMessage.session_id == session_id)
                .order_by(DashboardChatMessage.created_at.asc())
            )
            history_models = result.scalars().all()
            
        elif session_type == "report":
            result = await db.execute(
                select(ReportChatMessage)
                .where(ReportChatMessage.report_id == session_id)
                .order_by(ReportChatMessage.created_at.asc())
            )
            history_models = result.scalars().all()
        else:
            return []
        
        # Convert to standard format
        for msg in history_models:
            role = "user" if getattr(msg, "message_type", None) == "user" else "assistant"
            content = str(getattr(msg, "content", "") or "").strip()
            
            if content:
                messages.append({
                    "role": role,
                    "content": content
                })
        
    except Exception as e:
        print(f"[ERROR] Failed to fetch messages from DB: {e}")
    
    return messages


async def _get_cached_summary(cache_key: str) -> Optional[Dict[str, Any]]:
    """
    Retrieve cached summary from Redis.
    
    Args:
        cache_key: Redis cache key
        
    Returns:
        Cached summary dict or None if not found
    """
    if not redis_manager.redis_client:
        return None
    
    try:
        cached_data = await asyncio.wait_for(
            redis_manager.redis_client.get(cache_key),
            timeout=2.0
        )
        
        if cached_data:
            if isinstance(cached_data, bytes):
                cached_data = cached_data.decode('utf-8')
            return json.loads(cached_data)
    except (asyncio.TimeoutError, json.JSONDecodeError, Exception) as e:
        print(f"[DEBUG] Cache retrieval failed for {cache_key}: {e}")
    
    return None


async def _cache_summary(cache_key: str, summary_data: Dict[str, Any], ttl: int = 86400):
    """
    Store summary in Redis cache.
    
    Args:
        cache_key: Redis cache key
        summary_data: Summary data to cache
        ttl: Time to live in seconds (default: 24 hours)
    """
    if not redis_manager.redis_client:
        return
    
    try:
        await asyncio.wait_for(
            redis_manager.redis_client.setex(
                cache_key,
                ttl,
                json.dumps(summary_data)
            ),
            timeout=1.0
        )
    except (asyncio.TimeoutError, Exception) as e:
        print(f"[DEBUG] Cache storage failed for {cache_key}: {e}")


async def get_summarized_history(
    session_id: int,
    session_type: str,
    db: AsyncSession,
    max_tokens: int = 2000,
    recent_turns_to_keep: int = 5
) -> List[Dict[str, str]]:
    """
    Get conversation history with intelligent summarization.
    
    This function:
    1. Checks Redis cache for existing summary
    2. If cache miss, fetches all messages from DB
    3. Estimates token count
    4. If over budget, summarizes older messages and keeps recent turns verbatim
    5. Caches the result for future requests
    
    Args:
        session_id: Session/report ID
        session_type: Type of session ("chat", "dashboard", "report")
        db: Database session
        max_tokens: Maximum token budget for conversation history
        recent_turns_to_keep: Number of recent conversational turns to preserve verbatim
        
    Returns:
        List of messages optimized for LLM context window
    """
    # Fetch all messages from DB
    all_messages = await _get_messages_from_db(session_id, session_type, db)
    
    if not all_messages:
        return []
    
    # Build cache key with message count for invalidation
    message_count = len(all_messages)
    cache_key = f"chat_history_summary:{session_type}:{session_id}:{message_count}"
    
    # Try to get from cache
    cached_summary = await _get_cached_summary(cache_key)
    if cached_summary:
        print(f"[DEBUG] Cache HIT for {cache_key}")
        return cached_summary.get("messages", all_messages)
    
    print(f"[DEBUG] Cache MISS for {cache_key}")
    
    # Estimate tokens
    total_tokens = estimate_message_tokens(all_messages)
    
    # If under budget, return all messages
    if total_tokens <= max_tokens:
        cache_data = {
            "messages": all_messages,
            "total_tokens": total_tokens,
            "generated_at": datetime.utcnow().isoformat(),
            "summarized": False
        }
        await _cache_summary(cache_key, cache_data)
        return all_messages
    
    # Over budget: split into messages to summarize and messages to keep
    messages_to_summarize, messages_to_keep = split_messages_by_token_budget(
        all_messages,
        max_tokens,
        recent_turns_to_keep
    )
    
    # If nothing to summarize, just return what we can keep
    if not messages_to_summarize:
        cache_data = {
            "messages": messages_to_keep,
            "total_tokens": estimate_message_tokens(messages_to_keep),
            "generated_at": datetime.utcnow().isoformat(),
            "summarized": False
        }
        await _cache_summary(cache_key, cache_data)
        return messages_to_keep
    
    # Generate summary of older messages
    summary_text = await _generate_summary_with_llm(messages_to_summarize)
    
    # Combine summary + recent messages
    result_messages = []
    
    if summary_text:
        result_messages.append({
            "role": "system",
            "content": f"Previous conversation summary: {summary_text}"
        })
    
    result_messages.extend(messages_to_keep)
    
    # Cache the result
    cache_data = {
        "messages": result_messages,
        "total_tokens": estimate_message_tokens(result_messages),
        "generated_at": datetime.utcnow().isoformat(),
        "summarized": True,
        "original_message_count": len(all_messages),
        "summarized_message_count": len(messages_to_summarize)
    }
    await _cache_summary(cache_key, cache_data)
    
    print(f"[DEBUG] Summarized {len(messages_to_summarize)} messages, kept {len(messages_to_keep)} recent turns")
    
    return result_messages
