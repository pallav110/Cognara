"""Optional LangSmith tracing shim for the non-data feedback feature.

When ``langsmith`` is installed AND tracing is enabled (LANGSMITH_TRACING=true +
API key), functions decorated with ``traceable`` appear as spans in the
LangSmith project. When langsmith is missing or tracing is off, ``traceable``
degrades to a no-op decorator so imports and runtime behavior never break.

Supports both ``@traceable`` and ``@traceable(name=..., run_type=...)`` usage.
"""
from __future__ import annotations

try:  # pragma: no cover - thin import shim
    from langsmith import traceable
except Exception:  # noqa: BLE001
    def traceable(*d_args, **d_kwargs):  # type: ignore[misc]
        def _decorator(func):
            return func

        if len(d_args) == 1 and callable(d_args[0]) and not d_kwargs:
            return d_args[0]
        return _decorator


__all__ = ["traceable"]
