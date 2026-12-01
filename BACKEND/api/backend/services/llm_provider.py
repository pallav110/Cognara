"""
Shared runtime-configured LLM factories.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Tuple

from langchain_anthropic import ChatAnthropic
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI

from services.runtime_settings import (
    get_anthropic_api_key,
    get_gemini_api_key,
    get_openai_api_key,
)

logger = logging.getLogger(__name__)

_client_cache: Dict[Tuple[str, ...], Any] = {}


def _require_api_key(key_name: str, value: str | None) -> str:
    if value:
        return value
    raise RuntimeError(f"{key_name} is not configured in superadmin runtime settings.")


def get_gemini_llm():
    api_key = _require_api_key("GEMINI_API_KEY", get_gemini_api_key())
    key_preview = f"{api_key[:8]}..." if api_key else "MISSING"
    cache_key = ("gemini", "gemini-3-flash-preview", api_key)
    client = _client_cache.get(cache_key)
    if client is None:
        logger.info("[LLMProvider] NEW ChatGoogleGenerativeAI: model=gemini-3-flash-preview  api_key=%s  cache_size=%d", key_preview, len(_client_cache))
        client = ChatGoogleGenerativeAI(
            model="gemini-3-flash-preview",
            api_key=api_key,
            streaming=True,
        )
        _client_cache[cache_key] = client
        logger.info("[LLMProvider] ChatGoogleGenerativeAI client ready  cache_size=%d", len(_client_cache))
    else:
        logger.info("[LLMProvider] CACHE HIT: ChatGoogleGenerativeAI model=gemini-3-flash-preview  api_key=%s", key_preview)
    return client


def get_openai_llm():
    api_key = _require_api_key("OPENAI_API_KEY", get_openai_api_key())
    key_preview = f"{api_key[:8]}..." if api_key else "MISSING"
    # gpt-5.6-terra: OpenAI's balanced intelligence/cost tier. Default reasoning is
    # medium; Chat Completions + function tools (agents, structured output,
    # SQL toolkit) requires reasoning_effort="none" — matching gpt-5.4's previous
    # effective default on this stack. Responses API would be needed for
    # reasoning+tools together.
    # See: https://developers.openai.com/api/docs/models/gpt-5.6-terra
    cache_key = ("openai", "gpt-5.6-terra", api_key)
    client = _client_cache.get(cache_key)
    if client is None:
        logger.info("[LLMProvider] NEW ChatOpenAI: model=gpt-5.6-terra  api_key=%s  cache_size=%d", key_preview, len(_client_cache))
        client = ChatOpenAI(
            model="gpt-5.6-terra",
            api_key=api_key,
            streaming=True,
            max_retries=2,
            timeout=60,
            temperature=0,
            reasoning_effort="none",
        )
        _client_cache[cache_key] = client
        logger.info("[LLMProvider] ChatOpenAI client ready: model=gpt-5.6-terra  cache_size=%d", len(_client_cache))
    else:
        logger.info("[LLMProvider] CACHE HIT: ChatOpenAI model=gpt-5.6-terra  api_key=%s", key_preview)
    return client


def get_openai_lite_llm():
    api_key = _require_api_key("OPENAI_API_KEY", get_openai_api_key())
    key_preview = f"{api_key[:8]}..." if api_key else "MISSING"
    # gpt-5.6-luna: OpenAI's cost/latency tier (nano-like). Default reasoning is
    # medium; Chat Completions + function tools (structured output) requires
    # reasoning_effort="none" — matching gpt-5.4-mini's previous effective default.
    # See: https://developers.openai.com/api/docs/models/gpt-5.6-luna
    cache_key = ("openai", "gpt-5.6-luna", api_key)
    client = _client_cache.get(cache_key)
    if client is None:
        logger.info("[LLMProvider] NEW ChatOpenAI: model=gpt-5.6-luna  api_key=%s  cache_size=%d", key_preview, len(_client_cache))
        client = ChatOpenAI(
            model="gpt-5.6-luna",
            api_key=api_key,
            streaming=True,
            max_retries=2,
            timeout=60,
            temperature=0,
            reasoning_effort="none",
        )
        _client_cache[cache_key] = client
        logger.info("[LLMProvider] ChatOpenAI client ready: model=gpt-5.6-luna  cache_size=%d", len(_client_cache))
    else:
        logger.info("[LLMProvider] CACHE HIT: ChatOpenAI model=gpt-5.6-luna  api_key=%s", key_preview)
    return client


def get_claude_llm():
    api_key = _require_api_key("ANTHROPIC_API_KEY", get_anthropic_api_key())
    key_preview = f"{api_key[:8]}..." if api_key else "MISSING"
    cache_key = ("anthropic", "claude-sonnet-4", api_key)
    client = _client_cache.get(cache_key)
    if client is None:
        logger.info("[LLMProvider] NEW ChatAnthropic: model=claude-sonnet-4  api_key=%s  cache_size=%d", key_preview, len(_client_cache))
        client = ChatAnthropic(
            model_name="claude-sonnet-4",
            api_key=api_key,
            streaming=True,
        )
        _client_cache[cache_key] = client
        logger.info("[LLMProvider] ChatAnthropic client ready: model=claude-sonnet-4  cache_size=%d", len(_client_cache))
    else:
        logger.info("[LLMProvider] CACHE HIT: ChatAnthropic model=claude-sonnet-4  api_key=%s", key_preview)
    return client


def get_llm():
    return get_openai_llm()


def get_llm_lite():
    return get_openai_lite_llm()


def get_llm_reasoning(*, effort: str = "high"):
    """TRACE-only. GPT-5.6 Terra + function tools + native reasoning via Responses API.

    Do not use for production SQL toolkit agents. Do not share get_llm() cache.
    """
    api_key = _require_api_key("OPENAI_API_KEY", get_openai_api_key())
    key_preview = f"{api_key[:8]}..." if api_key else "MISSING"
    cache_key = ("openai", "gpt-5.6-terra", "responses", effort, api_key)
    client = _client_cache.get(cache_key)
    if client is None:
        logger.info(
            "[LLMProvider] NEW ChatOpenAI (Responses/TRACE): model=gpt-5.6-terra effort=%s api_key=%s",
            effort,
            key_preview,
        )
        client = ChatOpenAI(
            model="gpt-5.6-terra",
            api_key=api_key,
            streaming=True,
            max_retries=2,
            timeout=120,
            temperature=1,
            use_responses_api=True,
            reasoning={"effort": effort, "summary": "auto"},
        )
        _client_cache[cache_key] = client
        logger.info("[LLMProvider] ChatOpenAI TRACE client ready effort=%s", effort)
    else:
        logger.info(
            "[LLMProvider] CACHE HIT: ChatOpenAI TRACE model=gpt-5.6-terra effort=%s api_key=%s",
            effort,
            key_preview,
        )
    return client


def get_llm_3_1_lite():
    return get_openai_lite_llm()
