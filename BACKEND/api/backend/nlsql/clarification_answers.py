"""Normalize clarification answers from API, LangGraph, and frontend envelopes."""
from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any


def unwrap_clarification_answer(value: Any) -> str:
    current = value
    for _ in range(4):
        if isinstance(current, str):
            text = current.strip()
            if not text:
                return ""
            if text[:1] in {"{", "["}:
                try:
                    current = json.loads(text)
                    continue
                except json.JSONDecodeError:
                    return text
            return text
        if isinstance(current, Mapping):
            answers = current.get("answers")
            if isinstance(answers, Sequence) and not isinstance(answers, (str, bytes)):
                current = next((item for item in answers if item not in (None, "")), "")
                continue
            current = (
                current.get("answer")
                or current.get("id")
                or current.get("label")
                or current.get("value")
                or ""
            )
            continue
        if isinstance(current, Sequence) and not isinstance(current, (str, bytes)):
            current = next((item for item in current if item not in (None, "")), "")
            continue
        return str(current or "").strip()
    return str(current or "").strip()


__all__ = ["unwrap_clarification_answer"]
