"""
Token estimation utilities for managing LLM context windows.
Provides rough token counting to optimize conversation history.
"""
from typing import List, Dict, Any


def estimate_tokens(text: str) -> int:
    """
    Estimate token count for a text string.
    Uses a simple heuristic: ~4 characters per token for English text.
    
    Args:
        text: Input text string
        
    Returns:
        Estimated token count
    """
    if not text:
        return 0
    return max(1, len(text) // 4)


def estimate_message_tokens(messages: List[Dict[str, Any]]) -> int:
    """
    Estimate total token count for a list of messages.
    
    Args:
        messages: List of message dicts with 'role' and 'content' keys
        
    Returns:
        Estimated total token count including message formatting overhead
    """
    if not messages:
        return 0
    
    total_tokens = 0
    for msg in messages:
        # Count role tokens (e.g., "user", "assistant", "system")
        role = msg.get("role", "")
        total_tokens += estimate_tokens(role)
        
        # Count content tokens
        content = msg.get("content", "")
        total_tokens += estimate_tokens(str(content))
        
        # Add overhead for message formatting (~4 tokens per message)
        total_tokens += 4
    
    return total_tokens


def truncate_to_token_limit(text: str, max_tokens: int) -> str:
    """
    Truncate text to fit within a token limit.
    Attempts to truncate at sentence boundaries when possible.
    
    Args:
        text: Input text to truncate
        max_tokens: Maximum token count allowed
        
    Returns:
        Truncated text that fits within token limit
    """
    if not text:
        return ""
    
    estimated = estimate_tokens(text)
    if estimated <= max_tokens:
        return text
    
    # Calculate approximate character limit
    char_limit = max_tokens * 4
    
    # Try to find a sentence boundary near the limit
    truncated = text[:char_limit]
    
    # Look for last sentence ending (., !, ?)
    for delimiter in ['. ', '! ', '? ']:
        last_sentence = truncated.rfind(delimiter)
        if last_sentence > char_limit * 0.7:  # At least 70% of target
            return truncated[:last_sentence + 1].strip()
    
    # Fallback: truncate at word boundary
    last_space = truncated.rfind(' ')
    if last_space > 0:
        return truncated[:last_space].strip() + "..."
    
    return truncated.strip() + "..."


def split_messages_by_token_budget(
    messages: List[Dict[str, Any]],
    max_tokens: int,
    recent_turns_to_keep: int = 5
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Split messages into 'to_summarize' and 'to_keep_verbatim' based on token budget.
    
    Args:
        messages: List of all messages in chronological order
        max_tokens: Maximum token budget for total history
        recent_turns_to_keep: Number of recent conversational turns to preserve verbatim
        
    Returns:
        Tuple of (messages_to_summarize, messages_to_keep_verbatim)
    """
    if not messages:
        return [], []
    
    total_tokens = estimate_message_tokens(messages)
    
    # If under budget, keep everything
    if total_tokens <= max_tokens:
        return [], messages
    
    # Keep last N turns (user + assistant pairs count as 1 turn)
    # Work backwards to preserve recent context
    messages_to_keep = []
    turns_kept = 0
    
    for i in range(len(messages) - 1, -1, -1):
        messages_to_keep.insert(0, messages[i])
        
        # Count a turn when we see a user message
        if messages[i].get("role") == "user":
            turns_kept += 1
            
        if turns_kept >= recent_turns_to_keep:
            break
    
    # Calculate tokens for kept messages
    kept_tokens = estimate_message_tokens(messages_to_keep)
    
    # If kept messages alone exceed budget, we have a problem
    # In this case, just return what we can fit
    if kept_tokens >= max_tokens:
        # Truncate kept messages to fit
        truncated_kept = []
        running_tokens = 0
        for msg in reversed(messages_to_keep):
            msg_tokens = estimate_message_tokens([msg])
            if running_tokens + msg_tokens <= max_tokens:
                truncated_kept.insert(0, msg)
                running_tokens += msg_tokens
            else:
                break
        return [], truncated_kept
    
    # Split: older messages to summarize, recent messages to keep
    split_index = len(messages) - len(messages_to_keep)
    messages_to_summarize = messages[:split_index] if split_index > 0 else []
    
    return messages_to_summarize, messages_to_keep
