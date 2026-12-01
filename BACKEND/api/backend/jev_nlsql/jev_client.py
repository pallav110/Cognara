"""TypeSafe Jev classifier factory."""

from __future__ import annotations

import logging
from typing import Any

from langchain_typesafe import TypeSafeClassifier
from langchain_typesafe.client import (
    TypeSafeAPIConnectionError,
    TypeSafeAPITimeoutError,
    TypeSafeAuthenticationError,
    TypeSafeError,
    TypeSafeInternalServerError,
    TypeSafePermissionDeniedError,
    TypeSafeRateLimitError,
)

from services.runtime_settings import get_jev_api_key

logger = logging.getLogger(__name__)

_client_cache: dict[str, TypeSafeClassifier] = {}

DEFAULT_JEV_MODEL = "jev-latest"
DEFAULT_JEV_TIMEOUT = 60.0


class JevNotConfiguredError(RuntimeError):
    """Raised when the Jev API key is missing from superadmin runtime settings."""


def _require_jev_api_key() -> str:
    api_key = get_jev_api_key()
    if api_key:
        return api_key
    raise JevNotConfiguredError(
        "JEV_API_KEY is not configured in superadmin runtime settings."
    )


def get_jev_classifier(
    *,
    model: str = DEFAULT_JEV_MODEL,
    timeout: float = DEFAULT_JEV_TIMEOUT,
) -> TypeSafeClassifier:
    """Return a cached TypeSafe Jev classifier using the runtime-configured API key."""
    api_key = _require_jev_api_key()
    cache_key = f"{model}:{timeout}:{api_key}"
    client = _client_cache.get(cache_key)
    if client is None:
        logger.info("[JevClient] Creating TypeSafeClassifier model=%s", model)
        client = TypeSafeClassifier(
            api_key=api_key,
            model=model,
            timeout=timeout,
        )
        _client_cache[cache_key] = client
    return client


def clear_jev_classifier_cache() -> None:
    """Test helper to reset cached clients."""
    _client_cache.clear()


def is_jev_service_error(exc: BaseException) -> bool:
    """True when a Jev/TypeSafe call failed in a user-recoverable way."""
    if isinstance(exc, TypeSafeError):
        return True
    return isinstance(exc, JevNotConfiguredError)


def user_message_for_jev_error(exc: BaseException) -> str:
    """Map Jev/TypeSafe failures to a short user-facing message."""
    if isinstance(exc, JevNotConfiguredError):
        return (
            "I couldn't rank the relevant tables because the schema-ranking service "
            "is not configured for this environment. Please contact your administrator."
        )
    if isinstance(exc, TypeSafeRateLimitError):
        return (
            "I couldn't rank the relevant tables because the schema-ranking service "
            "is temporarily busy. Please wait a moment and try again."
        )
    if isinstance(exc, (TypeSafeAPITimeoutError, TypeSafeAPIConnectionError)):
        return (
            "I couldn't reach the schema-ranking service in time. "
            "Please check your connection and try again."
        )
    if isinstance(exc, (TypeSafeAuthenticationError, TypeSafePermissionDeniedError)):
        return (
            "I couldn't rank the relevant tables because the schema-ranking service "
            "is not authorized. Please contact your administrator."
        )
    if isinstance(exc, TypeSafeInternalServerError):
        return (
            "I couldn't rank the relevant tables because the schema-ranking service "
            "is temporarily unavailable. Please try again in a few minutes."
        )
    if isinstance(exc, TypeSafeError):
        return (
            "I couldn't rank the relevant tables right now due to a schema-ranking "
            "service error. Please try again shortly."
        )
    return (
        "I couldn't rank the relevant tables right now. Please try again shortly."
    )


def score_nouls(
    classifier: TypeSafeClassifier,
    *,
    state: dict[str, Any],
    questions: dict[str, Any],
) -> dict[str, float]:
    """Invoke Jev and return question_id -> probability."""
    response = classifier.invoke({"state": state, "questions": questions})
    scores: dict[str, float] = {}
    for question_id in questions:
        if question_id in response.nouls:
            scores[question_id] = float(response.nouls[question_id].noul)
    return scores
