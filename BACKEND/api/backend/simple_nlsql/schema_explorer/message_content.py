"""Extract user-visible text from reasoning-model message content blocks."""

from __future__ import annotations

from typing import Any


def extract_user_visible_text(content: Any) -> str:
    """Return text from provider ``type: text`` blocks only (structural, not heuristic)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                if block.strip():
                    parts.append(block.strip())
                continue
            if not isinstance(block, dict):
                continue
            if block.get("encrypted_content") is not None:
                continue
            if block.get("type") != "text":
                continue
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        return "\n\n".join(parts).strip()
    return ""


def clarification_text(value: Any) -> str | None:
    """Normalize clarification payloads set by ask_clarification (string or block list)."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, list):
        text = extract_user_visible_text(value)
        return text or None
    return None
