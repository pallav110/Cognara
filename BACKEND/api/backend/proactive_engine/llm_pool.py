"""Lite-LLM clients for engine-owned calls (router fallback, planner, composer).

``ENGINE_OPENAI_API_KEYS`` (comma-separated) spreads engine calls across
dedicated keys so parallel branches do not share one rate limit with the
NL-SQL graph. Without it, the runtime-settings OpenAI key is used.
"""
from __future__ import annotations

import itertools
import threading
from typing import Any, Dict, Tuple

from proactive_engine.config import get_engine_settings

_lock = threading.Lock()
_cycle: Dict[Tuple[str, ...], Any] = {}
_clients: Dict[Tuple[str, str], Any] = {}


def _next_key(keys: list[str]) -> str:
    signature = tuple(keys)
    with _lock:
        cycle = _cycle.get(signature)
        if cycle is None:
            cycle = itertools.cycle(keys)
            _cycle.clear()
            _cycle[signature] = cycle
        return next(cycle)


def get_engine_lite_llm(*, streaming: bool = False):
    settings = get_engine_settings()
    keys = settings.openai_api_keys
    if not keys:
        from services.llm_provider import get_openai_lite_llm

        return get_openai_lite_llm()

    from langchain_openai import ChatOpenAI

    api_key = _next_key(keys)
    cache_key = (settings.lite_model, api_key + (":s" if streaming else ""))
    client = _clients.get(cache_key)
    if client is None:
        client = ChatOpenAI(
            model=settings.lite_model,
            api_key=api_key,
            streaming=streaming,
            max_retries=2,
            timeout=settings.llm_timeout_s,
            temperature=0,
            reasoning_effort="none",
        )
        _clients[cache_key] = client
    return client
